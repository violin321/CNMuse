"""Manual link entry queues its exact resource atomically; RPCs remain in the worker."""
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import database as db
from app.api import VideoMagnetUpdateModel, app, update_video_magnet
from app.cd2_client import CD2Client
from app.jobs import execute_background_job
from app.resource_replacement import ResourceChanged
from app.security import SESSION_COOKIE_NAME, create_control_session
from app.source_resources import sync_source_links


MAGNET = 'magnet:?xt=urn:btih:' + 'A' * 40
OTHER = 'magnet:?xt=urn:btih:' + 'B' * 40
ED2K = 'ed2k://|file|sample.mp4|123456789|' + 'c' * 32 + '|/'


class ManualMagnetAutoTransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'cd2_staging_folder': '/115/staging/{code}',
                            'cd2_dest_folder': '/115/library/{code}',
                            'scheduler_enabled': 'true', 'mdcng_enabled': 'true',
                            'mdcng_auto_trigger': 'true'})
        with db.get_db() as conn:
            self.video_id = conn.execute("""INSERT INTO videos
                (code,title,detail_url,actor_name,download_status,source)
                VALUES('manual-test','Neutral title','https://example.test/video/manual-test/','Test','pending','source')""").lastrowid

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def save(self, value=MAGNET, **kwargs):
        return update_video_magnet('manual-test', VideoMagnetUpdateModel(magnet=value, auto_transfer=True, **kwargs))

    def rows(self, table):
        with db.get_db() as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]

    def test_request_only_saves_and_queues_exact_identity_without_external_calls(self):
        with patch.object(CD2Client, 'add_offline_task') as submit:
            result = self.save('magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=sample')
        submit.assert_not_called()
        self.assertTrue(result['queued'])
        self.assertFalse(result['duplicate'])
        self.assertEqual(result['status'], 'queued')
        self.assertEqual(result['magnet'], MAGNET)
        self.assertEqual(len(self.rows('background_jobs')), 1)
        queued = self.rows('background_jobs')[0]
        self.assertEqual(queued['job_type'], 'push_video')
        self.assertEqual(queued['status'], 'queued')
        self.assertEqual(json.loads(queued['payload']), {'code': 'manual-test', 'expected_magnet': MAGNET})
        self.assertEqual(self.rows('download_tasks'), [])
        video = self.rows('videos')[0]
        self.assertEqual((video['magnet'], video['source'], video['download_status'], video['mdc_status']),
                         (MAGNET, 'manual', 'pending', 'none'))
        self.assertEqual([row['identity'] for row in self.rows('video_source_links')],
                         [CD2Client.magnet_identity(MAGNET)])

    def test_unrelated_publication_does_not_become_manual_transfer_receipt(self):
        db.enqueue_background_job('publish_assigned_collection_main',
                                  {'source_code': 'other-source', 'target_code': 'other-target'},
                                  dedupe_key='publish-other')
        saved = update_video_magnet('manual-test', VideoMagnetUpdateModel(magnet=MAGNET))
        self.assertTrue(saved['success'])
        self.assertNotIn('queued', saved)
        queued = self.save()
        self.assertTrue(queued['queued'])
        self.assertNotEqual(queued['job_id'], self.rows('background_jobs')[0]['id'])

    def test_rapid_duplicate_clicks_create_one_job_and_preserve_ed2k_audit_name(self):
        renamed = ED2K.replace('sample.mp4', 'renamed.mkv')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.save(ED2K), range(2)))
        self.assertEqual(len({item['job_id'] for item in results}), 1)
        self.assertEqual(sorted(item['duplicate'] for item in results), [False, True])
        replay = self.save(renamed)
        self.assertTrue(replay['duplicate'])
        self.assertEqual(replay['magnet'], CD2Client.normalize_download_link(ED2K))
        self.assertEqual(len(self.rows('background_jobs')), 1)

    def test_queue_failure_rolls_back_link_source_and_pending_state(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET download_status='failed'")
            conn.execute("""CREATE TRIGGER reject_manual_queue BEFORE INSERT ON background_jobs
                BEGIN SELECT RAISE(ABORT,'synthetic queue failure'); END""")
        before = self.rows('videos')
        with self.assertRaises(HTTPException) as raised:
            self.save()
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn('未保存', raised.exception.detail)
        self.assertEqual(self.rows('videos'), before)
        self.assertEqual(self.rows('background_jobs'), [])

    def test_different_link_cannot_replace_the_resource_of_an_active_job(self):
        self.save()
        before = self.rows('videos')
        with self.assertRaises(HTTPException) as raised:
            self.save(OTHER)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.rows('videos'), before)
        self.assertEqual(len(self.rows('background_jobs')), 1)

    def test_shared_dedupe_key_of_another_transfer_kind_is_not_acknowledged(self):
        update_video_magnet('manual-test', VideoMagnetUpdateModel(magnet=MAGNET))
        queued = db.enqueue_background_job('push_source_supplements', {'code': 'manual-test'}, dedupe_key='push_video:manual-test')
        before = self.rows('videos')
        with self.assertRaises(HTTPException) as raised:
            self.save()
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.rows('videos'), before)
        self.assertEqual(self.rows('background_jobs')[0]['id'], queued['id'])

    def test_protected_original_and_published_states_are_preserved(self):
        update_video_magnet('manual-test', VideoMagnetUpdateModel(magnet=MAGNET))
        for field, value in (('in_emby', 1), ('download_status', 'success'), ('mdc_status', 'collection_review')):
            with self.subTest(field=field):
                with db.get_db() as conn:
                    conn.execute("UPDATE videos SET in_emby=0,download_status='pending',mdc_status='none'")
                    conn.execute('UPDATE videos SET ' + field + '=?', (value,))
                before = self.rows('videos')
                with self.assertRaises(HTTPException) as raised:
                    self.save()
                self.assertEqual(raised.exception.status_code, 409)
                self.assertEqual(self.rows('videos'), before)
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET in_emby=0,download_status='pending',mdc_status='none'")
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('manual-test',?,'success')", (MAGNET,))
        before = self.rows('download_tasks')
        with self.assertRaises(HTTPException):
            self.save()
        self.assertEqual(self.rows('download_tasks'), before)
        self.assertEqual(self.rows('background_jobs'), [])

    def test_collection_keeps_its_explicit_archive_path_and_save_only_compatibility(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET media_type='collection'")
        before = self.rows('videos')
        with self.assertRaises(HTTPException) as raised:
            self.save()
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn('归档合集', raised.exception.detail)
        self.assertEqual(self.rows('videos'), before)
        result = update_video_magnet('manual-test', VideoMagnetUpdateModel(magnet=MAGNET, auto_transfer=False))
        self.assertTrue(result['success'])
        self.assertNotIn('queued', result)
        self.assertEqual(self.rows('background_jobs'), [])

    def test_auto_transfer_of_same_link_never_submits_other_discovered_source_links(self):
        with db.get_db() as conn:
            conn.execute('UPDATE videos SET magnet=?', (MAGNET,))
            sync_source_links(conn, self.video_id, [MAGNET, OTHER])
        self.assertEqual(self.rows('background_jobs'), [], 'source discovery alone must not enqueue')
        result = self.save()
        payload = json.loads(self.rows('background_jobs')[0]['payload'])
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True, 'status': 'success'}) as submit, \
             patch('app.api.Notifier.send_download_accepted'):
            execute_background_job('push_video', payload)
        submit.assert_called_once()
        self.assertEqual(submit.call_args.kwargs['magnet'], MAGNET)
        self.assertEqual(self.rows('videos')[0]['source'], 'manual')
        self.assertEqual(len(self.rows('download_tasks')), 1)
        self.assertEqual(result['job_id'], self.rows('background_jobs')[0]['id'])

    def test_worker_rejects_stale_queued_resource_before_submission(self):
        self.save()
        payload = json.loads(self.rows('background_jobs')[0]['payload'])
        with db.get_db() as conn:
            conn.execute('UPDATE videos SET magnet=?', (OTHER,))
        with patch.object(CD2Client, 'add_offline_task') as submit, self.assertRaises(ResourceChanged):
            execute_background_job('push_video', payload)
        submit.assert_not_called()
        self.assertEqual(self.rows('download_tasks'), [])

    def test_api_requires_control_authentication_and_same_origin_before_mutation(self):
        endpoint = '/api/videos/manual-test/magnet'
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'manual-test', 'CNMUSE_PASSWORD': 'test-only-password'}):
            client = TestClient(app)
            self.assertEqual(client.patch(endpoint, json={'magnet': MAGNET, 'auto_transfer': True}).status_code, 401)
            client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
            self.assertEqual(client.patch(endpoint, json={'magnet': MAGNET, 'auto_transfer': True},
                                          headers={'Origin': 'https://other.example.test'}).status_code, 403)
            response = client.patch(endpoint, json={'magnet': MAGNET, 'auto_transfer': True}, headers={'Origin': 'http://testserver'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['queued'])
        self.assertEqual(len(self.rows('background_jobs')), 1)


if __name__ == '__main__':
    unittest.main()
