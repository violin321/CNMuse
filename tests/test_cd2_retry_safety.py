"""Exercise real submission callers with an uncertain CD2 response, without network IO."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app import database as db
from app.api import push_video_download, retry_task
from app.cd2_client import CD2Client
from app.notifier import Notifier
from app.scraper import MadouScraper
from app.source_resources import submit_resources, sync_source_links
from tests.source_fixtures import archive_html, detail_html


LINK = 'magnet:?xt=urn:btih:' + 'AB' * 20
SECOND = 'magnet:?xt=urn:btih:' + 'CD' * 20


class RpcError(Exception):
    def __init__(self, code='DEADLINE_EXCEEDED', details='response lost after request was accepted'):
        self.code_name = code
        self.detail_text = details
        super().__init__(details)

    def code(self):
        return SimpleNamespace(name=self.code_name)

    def details(self):
        return self.detail_text


class CD2RetrySafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'cd2_dest_folder': '/115/library/{code}', 'cd2_staging_folder': '',
                            'base_url': 'https://example.test', 'request_delay': '0',
                            'scheduler_enabled': 'true', 'mdcng_enabled': 'true', 'mdcng_auto_trigger': 'true'})
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(name,tag_url,is_subscribed,subscription_start_date) VALUES('test','https://example.test/video/tag/test/',1,'all')")
            self.video_id = conn.execute("""INSERT INTO videos(code,title,detail_url,actor_name,magnet,publish_time,source)
                VALUES('test1','test','https://example.test/video/test1/','test',?,'2026-10-01','source')""", (LINK,)).lastrowid
        self.remote = Mock()
        self.success = SimpleNamespace(success=True, resultFilePaths=[], errorMessage='')
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(CD2Client, '_get_grpc_client', return_value=self.remote))
        self.stack.enter_context(patch.object(CD2Client, 'ensure_folder_exists'))
        self.stack.enter_context(patch.object(CD2Client, 'inject_movie_nfo'))
        self.notify = self.stack.enter_context(patch.object(Notifier, 'send_download_accepted'))
        # The old implementation sleeps before replaying a mutation. Keep the
        # failing regression fast while still counting the actual RPC calls.
        self.stack.enter_context(patch('time.sleep'))

    def tearDown(self):
        self.stack.close()
        db.DB_PATH = self.old_db
        self.tmp.cleanup()

    def task(self):
        with db.get_db() as conn:
            return dict(conn.execute('SELECT * FROM download_tasks ORDER BY id LIMIT 1').fetchone())

    def video_status(self):
        with db.get_db() as conn:
            return conn.execute("SELECT download_status FROM videos WHERE code='test1'").fetchone()[0]

    def test_manual_submission_does_not_replay_an_accepted_request_after_transport_error(self):
        for status in ('UNAVAILABLE', 'DEADLINE_EXCEEDED', 'CANCELLED', 'RESOURCE_EXHAUSTED', 'INTERNAL', 'UNKNOWN'):
            with self.subTest(status=status):
                with db.get_db() as conn:
                    conn.execute('DELETE FROM download_tasks')
                    conn.execute("UPDATE videos SET download_status='pending',mdc_status='none'")
                self.remote.AddOfflineFiles.reset_mock()
                self.remote.AddOfflineFiles.side_effect = [RpcError(status, 'SendRequest timed out'), self.success]
                result = push_video_download('test1')
                self.assertEqual(self.remote.AddOfflineFiles.call_count, 1)
                self.assertFalse(result['success'])
                self.assertTrue(result['submission_unknown'])
                self.assertEqual(result['status'], 'pending')
                self.assertFalse(result.get('submission_rejected', False))
                self.assertEqual(self.task()['status'], 'pending')
                self.assertEqual(self.video_status(), 'pending')
                self.assertIn('结果未确认', self.task()['error_message'])
                protected = push_video_download('test1')
                self.assertEqual(protected.status_code, 409)
                with self.assertRaises(HTTPException) as raised:
                    retry_task(self.task()['id'])
                self.assertEqual(raised.exception.status_code, 409)
                self.assertEqual(self.remote.AddOfflineFiles.call_count, 1)
        self.notify.assert_not_called()

    def test_scraper_parent_retry_keeps_the_uncertain_rpc_intent(self):
        tag = 'https://example.test/video/tag/test/'
        url = 'https://example.test/video/test1/'
        pages = lambda requested: archive_html(tag, url) if '/tag/' in requested else detail_html(url, [('test', tag)], LINK)
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET download_status='failed'")
        self.remote.AddOfflineFiles.side_effect = [RpcError(), self.success]
        with patch.object(MadouScraper, '_get', side_effect=pages):
            first = MadouScraper().fetch_actor_videos('test', max_pages=1, auto_push=True)
            self.assertEqual(first['pushed_count'], 0)
            self.assertEqual(self.task()['status'], 'pending')
            self.assertEqual(self.video_status(), 'pending')
            again = MadouScraper().fetch_actor_videos('test', max_pages=1, auto_push=True)
        self.assertEqual(again['pushed_count'], 0)
        self.remote.AddOfflineFiles.assert_called_once()
        self.notify.assert_not_called()

    def test_retry_of_known_failed_task_preserves_unknown_as_pending(self):
        with db.get_db() as conn:
            task_id = conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder) VALUES('test1',?,'failed','/115/library/test1')", (LINK,)).lastrowid
            conn.execute("UPDATE videos SET download_status='failed'")
        self.remote.AddOfflineFiles.side_effect = RpcError()
        result = retry_task(task_id)
        self.assertTrue(result['submission_unknown'])
        self.assertEqual(self.task()['status'], 'pending')
        self.assertEqual(self.video_status(), 'pending')
        self.remote.AddOfflineFiles.assert_called_once()

    def test_multi_link_retry_only_retries_known_failures(self):
        db.update_settings({'cd2_staging_folder': '/115/staging/{code}'})
        with db.get_db() as conn:
            sync_source_links(conn, self.video_id, [LINK, SECOND])
        self.remote.AddOfflineFiles.side_effect = [RpcError(), self.success]
        result = submit_resources('test1')
        self.assertEqual(self.remote.AddOfflineFiles.call_count, 2)
        self.assertEqual(result['pending_count'], 1)
        with db.get_db() as conn:
            states = [r[0] for r in conn.execute('SELECT status FROM download_tasks ORDER BY id')]
        self.assertEqual(states, ['pending', 'success'])
        again = submit_resources('test1', retry_failed=True)
        self.assertEqual(again['submitted_count'], 0)
        self.assertEqual(self.remote.AddOfflineFiles.call_count, 2)

    def test_uncertain_failure_response_preserves_protection(self):
        for message in ('', 'Unknown error', 'upstream request timed out', 'internal error'):
            with self.subTest(message=message):
                self.remote.AddOfflineFiles.return_value = SimpleNamespace(success=False, errorMessage=message)
                result = CD2Client().add_offline_task(LINK, code='test1')
                self.assertEqual(result['status'], 'pending')
                self.assertTrue(result['submission_unknown'])
                self.assertFalse(result.get('submission_rejected', False))
                self.assertNotIn('稍后再试', result['error'])

    def test_explicit_rejection_is_retryable_without_replaying_the_call(self):
        self.remote.AddOfflineFiles.return_value = SimpleNamespace(success=False, errorMessage='10004 错误的链接')
        result = CD2Client().add_offline_task(LINK, code='test1')
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(result['submission_rejected'])
        self.remote.AddOfflineFiles.assert_called_once()

    def test_remote_existing_task_without_verified_files_keeps_local_protection(self):
        self.remote.AddOfflineFiles.return_value = SimpleNamespace(success=False, errorMessage='10008 任务已存在')
        with patch.object(CD2Client, 'has_video_file', return_value=(False, None, 0)):
            result = push_video_download('test1')
        self.assertFalse(result['success'])
        self.assertEqual(result['status'], 'pending')
        self.assertEqual(self.task()['status'], 'pending')
        self.assertIn('任务已存在', self.task()['error_message'])
        self.assertEqual(push_video_download('test1').status_code, 409)
        self.remote.AddOfflineFiles.assert_called_once()

    def test_authentication_rejection_is_not_an_unknown_acceptance(self):
        self.remote.AddOfflineFiles.side_effect = RpcError('UNAUTHENTICATED', 'expired credential')
        result = CD2Client().add_offline_task(LINK, code='test1')
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(result['submission_rejected'])
        self.remote.AddOfflineFiles.assert_called_once()

    def test_preparation_failure_is_explicitly_not_submitted(self):
        db.update_settings({'cd2_staging_folder': '/115/staging/{code}'})
        with patch.object(CD2Client, 'ensure_folder_exists', side_effect=RpcError()):
            result = CD2Client().add_offline_task(LINK, code='test1')
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(result['submission_rejected'])
        self.remote.AddOfflineFiles.assert_not_called()

    def test_manual_retry_unexpected_exception_keeps_the_reservation(self):
        with db.get_db() as conn:
            task_id = conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder) VALUES('test1',?,'failed','/115/library/test1')", (LINK,)).lastrowid
            conn.execute("UPDATE videos SET download_status='failed'")
        with patch.object(CD2Client, 'add_offline_task', side_effect=RuntimeError('lost result')) as submit:
            with self.assertRaises(RuntimeError):
                retry_task(task_id)
            self.assertEqual(self.task()['status'], 'pending')
            self.assertEqual(self.video_status(), 'pending')
            with self.assertRaises(HTTPException) as raised:
                retry_task(task_id)
            self.assertEqual(raised.exception.status_code, 409)
            submit.assert_called_once()

    def test_unknown_submission_preserves_previously_accepted_main_video(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET download_status='success',mdc_status='success'")
        self.remote.AddOfflineFiles.side_effect = RpcError()
        result = push_video_download('test1')
        self.assertTrue(result['submission_unknown'])
        self.assertEqual(self.video_status(), 'success')
        self.assertEqual(self.task()['status'], 'pending')
        self.notify.assert_not_called()


if __name__ == '__main__':
    unittest.main()
