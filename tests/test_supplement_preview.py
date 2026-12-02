"""Supplement preview uses its isolated resource, including for published films."""
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app import source_review as review
from app import supplemental_resources as supplements
from app.api import app
from app.cd2_client import CD2Client
from app.security import SESSION_COOKIE_NAME, create_control_session
from app.source_resources import sync_source_links


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040X}'


class SupplementPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({
            'base_url': 'https://example.test',
            'cd2_staging_folder': '/115/staging/{code}',
            'cd2_dest_folder': '/115/library/{code}',
            'scheduler_enabled': 'true', 'mdcng_enabled': 'true',
            'mdcng_auto_trigger': 'true',
        })
        with db.get_db() as conn:
            video_id = conn.execute(
                """INSERT INTO videos(code,title,detail_url,magnet,source,in_emby,mdc_status)
                   VALUES('test1','Neutral title','https://example.test/video/test1/',?,'source',1,'success')""",
                (magnet(1),),
            ).lastrowid
            sync_source_links(conn, video_id, [magnet(1)])
            conn.execute(
                """INSERT INTO download_tasks(video_code,magnet,status,staging_folder)
                   VALUES('test1',?,'success','/115/original/test1')""", (magnet(1),),
            )
            review.record_observation(conn, 'test1', [magnet(1), magnet(2)])
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}):
            supplements.submit('test1')
        self.snapshot = supplements.snapshot('test1')
        self.member = self.snapshot['resources'][0]
        self.endpoint = f"/api/videos/test1/source-resources/supplements/{self.member['id']}/preview"
        self.environment = patch.dict(os.environ, {
            'CNMUSE_USERNAME': 'preview-test', 'CNMUSE_PASSWORD': 'test-only-password',
        })
        self.environment.start()
        # Deliberately do not enter app lifespan: this fixture has no workers.
        self.client = TestClient(app)
        self.client.cookies.set(SESSION_COOKIE_NAME, create_control_session())

    def tearDown(self):
        self.client.close()
        self.environment.stop()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    @staticmethod
    def landed():
        return {'success': True, 'status': 'ready', 'candidates': [
            {'path': 'disc/new.mp4', 'name': 'new.mp4', 'size': 200_000_000},
        ]}

    def business_rows(self):
        with db.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('videos', 'download_tasks', 'collection_candidates',
                                  'supplement_batches', 'supplement_members')}

    def test_landed_supplement_previews_without_reopening_published_main_review(self):
        before = self.business_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed()) as inspect, \
             patch.object(CD2Client, 'get_file_preview_url', return_value='https://cd2.example.test/signed') as preview:
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': self.snapshot['revision'],
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 307, response.text)
        self.assertEqual(response.headers['location'], 'https://cd2.example.test/signed')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(response.headers['referrer-policy'], 'no-referrer')
        inspect.assert_called_once_with(self.member['staging_folder'], preserve_physical=True)
        preview.assert_called_once_with(self.member['staging_folder'] + '/disc/new.mp4')
        self.assertEqual(self.business_rows(), before)
        old_main = self.client.get('/api/videos/test1/collection-review')
        self.assertEqual(old_main.status_code, 409)

    def test_authentication_and_current_revision_are_required(self):
        self.client.cookies.clear()
        self.assertEqual(self.client.get(self.endpoint, params={
            'path': 'disc/new.mp4', 'revision': self.snapshot['revision'],
        }).status_code, 401)
        self.client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
        self.assertEqual(self.client.get(self.endpoint, params={'path': 'disc/new.mp4'}).status_code, 422)
        with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect, \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': '0' * 64,
            })
        self.assertEqual(response.status_code, 409)
        inspect.assert_not_called()
        preview.assert_not_called()

    def test_path_traversal_and_absolute_paths_never_reach_cd2(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect, \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            for path in ('../new.mp4', 'disc/../new.mp4', '/disc/new.mp4',
                         'disc\\new.mp4', 'disc//new.mp4', 'disc/./new.mp4', 'disc/\x00.mp4'):
                with self.subTest(path=path):
                    response = self.client.get(self.endpoint, params={
                        'path': path, 'revision': self.snapshot['revision'],
                    })
                    self.assertEqual(response.status_code, 422, response.text)
        inspect.assert_not_called()
        preview.assert_not_called()

    def test_other_film_or_non_current_batch_member_cannot_preview(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos(code,title,detail_url,magnet) VALUES('other','Other','https://example.test/video/other/',?)", (magnet(4),))
        with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect, \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            wrong_code = self.endpoint.replace('/test1/', '/other/')
            response = self.client.get(wrong_code, params={
                'path': 'disc/new.mp4', 'revision': self.snapshot['revision'],
            })
            self.assertEqual(response.status_code, 409)
            with db.get_db() as conn:
                conn.execute("UPDATE supplement_batches SET state='reviewed'")
                conn.execute(
                    """INSERT INTO supplement_batches(video_id,root,dest_folder,base_identity,created_at,updated_at)
                       SELECT video_id,root||'-new',dest_folder,base_identity,created_at,updated_at FROM supplement_batches""",
                )
            current = supplements.snapshot('test1')
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': current['revision'],
            })
            self.assertEqual(response.status_code, 409)
        inspect.assert_not_called()
        preview.assert_not_called()

    def test_unaccepted_or_rejected_member_is_not_inspected(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect, \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            for status in ('pending', 'rejected'):
                with self.subTest(status=status):
                    with db.get_db() as conn:
                        conn.execute('UPDATE supplement_members SET status=?', (status,))
                    response = self.client.get(self.endpoint, params={
                        'path': 'disc/new.mp4', 'revision': supplements.snapshot('test1')['revision'],
                    })
                    self.assertEqual(response.status_code, 409)
        inspect.assert_not_called()
        preview.assert_not_called()

    def test_waiting_empty_or_missing_candidate_is_not_previewed(self):
        for landing in ({'success': False, 'status': 'waiting'},
                        {'success': True, 'candidates': []},
                        {'success': True, 'candidates': [{'path': 'other.mp4'}]}):
            with self.subTest(landing=landing), \
                 patch.object(CD2Client, 'inspect_main_video_candidates', return_value=landing), \
                 patch.object(CD2Client, 'get_file_preview_url') as preview:
                response = self.client.get(self.endpoint, params={
                    'path': 'disc/new.mp4', 'revision': self.snapshot['revision'],
                })
                self.assertEqual(response.status_code, 409)
                preview.assert_not_called()

    def test_finished_batch_and_uncertain_member_remain_readable(self):
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_batches SET state='reviewed'")
            conn.execute("UPDATE supplement_members SET status='uncertain',decision='deferred'")
        current = supplements.snapshot('test1')
        before = self.business_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed()), \
             patch.object(CD2Client, 'get_file_preview_url', return_value='https://cd2.example.test/signed'):
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': current['revision'],
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 307, response.text)
        self.assertEqual(self.business_rows(), before)

    def test_historical_batch_listing_keeps_ownership_and_authentication_boundaries(self):
        original_batch = self.snapshot['batch']['id']
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_batches SET state='reviewed' WHERE id=?", (original_batch,))
            video_id = conn.execute("SELECT id FROM videos WHERE code='test1'").fetchone()[0]
            latest = conn.execute("""INSERT INTO supplement_batches
                (video_id,root,dest_folder,state,base_identity,created_at,updated_at)
                VALUES(?,'/115/new','/115/library/test1','review','new','now','now')""", (video_id,)).lastrowid
            other_video = conn.execute("""INSERT INTO videos(code,title,detail_url)
                VALUES('test2','Other','https://example.test/video/test2/')""").lastrowid
            foreign = conn.execute("""INSERT INTO supplement_batches
                (video_id,root,dest_folder,base_identity,created_at,updated_at)
                VALUES(?,'/115/other','/115/library/test2','other','now','now')""", (other_video,)).lastrowid
        endpoint = '/api/videos/test1/source-resources/supplements'
        before = self.business_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed()):
            self.assertEqual(self.client.get(endpoint).json()['batch']['id'], latest)
            historical = self.client.get(endpoint, params={'batch_id': original_batch})
            self.assertEqual(historical.status_code, 200, historical.text)
            self.assertEqual(historical.json()['batch']['id'], original_batch)
            self.assertEqual(historical.json()['resources'][0]['id'], self.member['id'])
            self.assertEqual(self.client.get(endpoint, params={'batch_id': foreign}).status_code, 409)
            self.assertEqual(self.client.get(endpoint, params={'batch_id': 0}).status_code, 422)
            self.client.cookies.clear()
            self.assertEqual(self.client.get(endpoint, params={'batch_id': original_batch}).status_code, 401)
        self.assertEqual(self.business_rows(), before)

    def test_changed_member_during_inspection_is_not_previewed(self):
        def changed(*args, **kwargs):
            with db.get_db() as conn:
                conn.execute("UPDATE supplement_members SET note='Concurrent review'")
            return self.landed()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=changed), \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': self.snapshot['revision'],
            })
        self.assertEqual(response.status_code, 409)
        preview.assert_not_called()

    def test_storage_root_is_validated_before_inspection(self):
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_members SET staging_folder='/115/original/test1'")
        with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect, \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': supplements.snapshot('test1')['revision'],
            })
        self.assertEqual(response.status_code, 409)
        inspect.assert_not_called()
        preview.assert_not_called()

    def test_matching_relative_names_stay_bound_to_the_requested_member(self):
        with db.get_db() as conn:
            review.record_observation(conn, 'test1', [magnet(1), magnet(2), magnet(3)])
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}):
            supplements.submit('test1')
        current = supplements.snapshot('test1')
        sibling = current['resources'][1]
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed()) as inspect, \
             patch.object(CD2Client, 'get_file_preview_url', return_value='https://cd2.example.test/signed') as preview:
            endpoint = f"/api/videos/test1/source-resources/supplements/{sibling['id']}/preview"
            response = self.client.get(endpoint, params={
                'path': 'disc/new.mp4', 'revision': current['revision'],
            }, follow_redirects=False)
        self.assertEqual(response.status_code, 307)
        inspect.assert_called_once_with(sibling['staging_folder'], preserve_physical=True)
        preview.assert_called_once_with(sibling['staging_folder'] + '/disc/new.mp4')
        self.assertNotEqual(self.member['staging_folder'], sibling['staging_folder'])

    def test_remote_failures_do_not_expose_remote_details(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=RuntimeError('private diagnostic')):
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': self.snapshot['revision'],
            })
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('private diagnostic', response.text)
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed()), \
             patch.object(CD2Client, 'get_file_preview_url', side_effect=RuntimeError('private signed token')):
            response = self.client.get(self.endpoint, params={
                'path': 'disc/new.mp4', 'revision': self.snapshot['revision'],
            })
        self.assertEqual(response.status_code, 502)
        self.assertNotIn('private signed token', response.text)


if __name__ == '__main__':
    unittest.main()
