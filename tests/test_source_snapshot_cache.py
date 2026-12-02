"""Source status GETs must not retain yesterday's transfer eligibility."""
from datetime import datetime, timedelta
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app import source_review
from app.api import app
from app.security import SESSION_COOKIE_NAME, create_control_session


class SourceSnapshotCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'source.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,source)
                VALUES('cache1','Synthetic source','https://example.test/video/cache1/',?,'source')""",
                ('magnet:?xt=urn:btih:' + '1' * 40,))
            source_review.record_observation(conn, 'cache1', ['magnet:?xt=urn:btih:' + '1' * 40],
                                             now=datetime.now() - timedelta(days=4))
        self.environment = patch.dict(os.environ, {
            'CNMUSE_USERNAME': 'source-cache', 'CNMUSE_PASSWORD': 'test-only-password'})
        self.environment.start()
        self.scheduler = patch('app.api.start_scheduler')
        self.scheduler.start()
        self.client = TestClient(app)
        self.client.__enter__()
        self.client.cookies.set(SESSION_COOKIE_NAME, create_control_session())

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.scheduler.stop()
        self.environment.stop()
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def all_rows(self):
        with db.get_db() as conn:
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {table: [tuple(row) for row in conn.execute(
                'SELECT * FROM "' + table.replace('"', '""') + '" ORDER BY rowid')]
                for table in tables}

    def test_both_source_status_readers_are_uncached_and_read_only(self):
        before = self.all_rows()
        for suffix in ('', '/supplements'):
            with self.subTest(suffix=suffix):
                response = self.client.get('/api/videos/cache1/source-resources' + suffix)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get('Cache-Control'), 'no-store')
                self.assertIn('过期', response.json()['source_review']['blocked_reason'])
        self.assertEqual(self.all_rows(), before)

    def test_readers_return_new_evidence_after_explicit_refresh_without_conditional_cache_reuse(self):
        endpoints = ['/api/videos/cache1/source-resources',
                     '/api/videos/cache1/source-resources/supplements']
        stale = [self.client.get(path).json()['source_review']['source_revision'] for path in endpoints]
        with db.get_db() as conn:
            source_review.record_observation(conn, 'cache1', ['magnet:?xt=urn:btih:' + '1' * 40])
        before = self.all_rows()
        for path, old_revision in zip(endpoints, stale):
            with self.subTest(path=path):
                response = self.client.get(path, headers={'If-None-Match': '"old-snapshot"'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get('Cache-Control'), 'no-store')
                context = response.json()['source_review']
                self.assertNotEqual(context['source_revision'], old_revision)
                self.assertEqual(context['blocked_reason'], '')
        self.assertEqual(self.all_rows(), before)

    def test_candidate_review_readers_are_uncached_without_remote_scan_or_database_writes(self):
        with db.get_db() as conn:
            video = conn.execute("SELECT id,magnet FROM videos WHERE code='cache1'").fetchone()
            conn.execute("UPDATE videos SET download_status='success',mdc_status='collection_review' WHERE id=?",
                         (video['id'],))
            conn.execute("""INSERT INTO download_tasks
                (video_id,video_code,magnet,status,staging_folder,dest_folder)
                VALUES(?,'cache1',?,'success','/115/staging/cache1','/115/library/cache1')""",
                (video['id'], video['magnet']))
            db.sync_collection_candidates(conn, 'cache1', [
                {'path': 'saved.mp4', 'name': 'saved.mp4', 'size': 100}])
        before = self.all_rows()
        with patch('app.cd2_client.CD2Client.inspect_main_video_candidates',
                   side_effect=AssertionError('A status GET must not inspect CD2')) as scan:
            for suffix in ('collection-review', 'collection-leftovers', 'shared-resource'):
                with self.subTest(endpoint=suffix):
                    response = self.client.get('/api/videos/cache1/' + suffix)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers.get('Cache-Control'), 'no-store')
                    candidates = response.json()['candidates']
                    self.assertEqual(len(candidates), 1)
                    self.assertEqual(candidates[0].get('path', candidates[0].get('candidate_path')), 'saved.mp4')
                    self.assertEqual(candidates[0].get('review_state', candidates[0].get('state')), 'pending_review')
            scan.assert_not_called()
        self.assertEqual(self.all_rows(), before)


if __name__ == '__main__':
    unittest.main()
