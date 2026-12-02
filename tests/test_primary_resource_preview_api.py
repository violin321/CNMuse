"""Original-resource read routes keep authorization and candidate boundaries."""
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api import app
from app import database as db
from app.security import SESSION_COOKIE_NAME, create_control_session


class PrimaryResourcePreviewAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        original_path = db.DB_PATH
        self.addCleanup(setattr, db, 'DB_PATH', original_path)
        db.DB_PATH = os.path.join(self.temp.name, 'preview.db')
        db.init_db()
        self.environment = patch.dict(os.environ, {
            'CNMUSE_USERNAME': 'primary-preview-test',
            'CNMUSE_PASSWORD': 'temporary-primary-preview-fixture',
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = TestClient(app)
        self.client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
        self.endpoint = '/api/videos/test1/primary-resource'

    def tearDown(self):
        self.client.close()
        self.environment.stop()

    def test_listing_is_private_uncached_and_does_not_accept_a_directory(self):
        payload = {'success': True, 'code': 'test1', 'revision': 'a' * 64,
                   'candidates': [], 'warnings': [], 'message': 'No original file'}
        with patch('app.primary_resource_preview.snapshot', return_value=payload) as snapshot:
            response = self.client.get(self.endpoint, params={'folder': '/unrelated'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), payload)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            snapshot.assert_called_once_with('test1')
            self.client.cookies.clear()
            self.assertEqual(self.client.get(self.endpoint).status_code, 401)
            self.assertEqual(snapshot.call_count, 1)

    def test_playback_binds_only_candidate_id_and_revision(self):
        with patch('app.primary_resource_preview.preview_candidate',
                   return_value='https://preview.example.test/temporary') as preview:
            response = self.client.get(self.endpoint + '/preview', params={
                'candidate_id': 'b' * 64, 'revision': 'c' * 64,
                'path': '../unrelated.mp4', 'folder': '/unrelated',
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers['location'], 'https://preview.example.test/temporary')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(response.headers['referrer-policy'], 'no-referrer')
        preview.assert_called_once_with('test1', 'b' * 64, 'c' * 64)

    def test_missing_or_malformed_selection_never_reaches_playback(self):
        with patch('app.primary_resource_preview.preview_candidate') as preview:
            for params in ({}, {'candidate_id': 'b' * 64},
                           {'candidate_id': '../other', 'revision': 'c' * 64},
                           {'candidate_id': 'b' * 64, 'revision': 'stale'}):
                with self.subTest(params=params):
                    self.assertEqual(self.client.get(self.endpoint + '/preview', params=params).status_code, 422)
        preview.assert_not_called()

    def test_stale_resource_and_transport_failures_are_reported_safely(self):
        params = {'candidate_id': 'b' * 64, 'revision': 'c' * 64}
        with patch('app.primary_resource_preview.preview_candidate',
                   side_effect=ValueError('原资源已变化，请刷新')):
            response = self.client.get(self.endpoint + '/preview', params=params)
        self.assertEqual(response.status_code, 409)
        self.assertIn('刷新', response.json()['detail'])
        with patch('app.primary_resource_preview.preview_candidate',
                   side_effect=RuntimeError('private-transport-diagnostic')):
            response = self.client.get(self.endpoint + '/preview', params=params)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn('private-transport', response.text)


if __name__ == '__main__':
    unittest.main()
