"""Single-link reservation races and interrupted scrapes; all RPCs are mocked."""
import base64
from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import database as db
from app.cd2_client import CD2Client
from app.notifier import Notifier
from app.scraper import MadouScraper
from app.transfer_intent import reserve_single_transfer
from tests.source_fixtures import archive_html, detail_html


LINK = 'magnet:?xt=urn:btih:' + 'AB' * 20
OTHER = 'magnet:?xt=urn:btih:' + 'CD' * 20
DEST = '/115/library/test1'


class TransferIntentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'request_delay': '0', 'base_url': 'https://example.test',
                            'cd2_dest_folder': '/115/library/{code}', 'cd2_staging_folder': ''})
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(name,tag_url,is_subscribed,subscription_start_date) VALUES('测试艺人','https://example.test/video/tag/test/',1,'all')")
        self.add_video('test1')

    def tearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def add_video(self, code, link=LINK):
        with db.get_db() as conn:
            conn.execute("""INSERT INTO videos(code,title,detail_url,actor_name,magnet,publish_time,source,mdc_status)
                VALUES(?, '测试影片', ?, '测试艺人', ?, '2026-10-01', 'source','none')""",
                (code, 'https://example.test/video/' + code + '/', link))
        return self.snapshot(code)

    def snapshot(self, code='test1'):
        with db.get_db() as conn:
            return dict(conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone())

    def tasks(self):
        with db.get_db() as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM download_tasks ORDER BY id')]

    def concurrent_reservations(self, snapshots):
        barrier = threading.Barrier(len(snapshots))
        def reserve(video):
            barrier.wait(timeout=5)
            return reserve_single_transfer(video, '/115/library/' + video['code'])
        with ThreadPoolExecutor(max_workers=len(snapshots)) as pool:
            return list(pool.map(reserve, snapshots))

    def test_same_film_concurrent_requests_commit_one_intent(self):
        results = self.concurrent_reservations([self.snapshot()] * 2)
        self.assertEqual(sum(r['reserved'] for r in results), 1)
        self.assertEqual(len(self.tasks()), 1)
        protected = next(r['protection_result'] for r in results if not r['reserved'])
        self.assertEqual(protected['transfer_outcome'], 'local_protected')
        self.assertFalse(protected['shared_resource'])
        self.assertEqual(self.snapshot()['download_status'], 'pending')

    def test_cross_film_normalized_identity_reserves_only_once(self):
        encoded = base64.b32encode(bytes.fromhex('AB' * 20)).decode()
        second = self.add_video('test2', 'magnet:?xt=urn:btih:' + encoded + '&dn=other')
        results = self.concurrent_reservations([self.snapshot(), second])
        self.assertEqual(sum(r['reserved'] for r in results), 1)
        self.assertEqual(len(self.tasks()), 1)
        protected = next(r['protection_result'] for r in results if not r['reserved'])
        self.assertTrue(protected['shared_resource'])
        self.assertEqual(protected['transfer_outcome'], 'shared_resource_review')

    def test_stale_raw_link_and_staging_generation_are_rejected(self):
        for update in ("magnet=magnet || '&dn=new'", "resource_staging_folder='/115/staging/new-generation'"):
            with self.subTest(update=update):
                before = self.snapshot()
                with db.get_db() as conn:
                    conn.execute('UPDATE videos SET ' + update + " WHERE code='test1'")
                with self.assertRaisesRegex(ValueError, '资源已经变化'):
                    reserve_single_transfer(before, DEST)
                self.assertEqual(self.tasks(), [])

    def test_all_accepted_and_pending_task_states_protect_identity(self):
        for state in ('pending', 'queued', 'running', 'success', 'superseded'):
            with self.subTest(state=state):
                with db.get_db() as conn:
                    conn.execute('DELETE FROM download_tasks')
                    conn.execute("INSERT INTO download_tasks(video_code,magnet,status,external_task_id,dest_folder) VALUES('owner',?,?, 'remote-1','/115/library/owner')", (LINK, state))
                protected = reserve_single_transfer(self.snapshot(), DEST)['protection_result']
                self.assertEqual(protected['status'], state)
                self.assertEqual(protected['external_task_id'], 'remote-1')
                self.assertEqual(protected['dest_folder'], '/115/library/owner')
                self.assertEqual(len(self.tasks()), 1)

    def test_changed_metadata_cannot_reserve_stale_directory_payload(self):
        before = self.snapshot()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET actor_name='新归属' WHERE code='test1'")
        with self.assertRaisesRegex(ValueError, '元数据已经变化'):
            reserve_single_transfer(before, DEST)
        self.assertEqual(self.tasks(), [])

    def test_failed_and_released_history_do_not_block_new_intent(self):
        with db.get_db() as conn:
            for state in ('failed', 'released'):
                conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('test1',?,?)", (LINK, state))
        self.assertTrue(reserve_single_transfer(self.snapshot(), DEST)['reserved'])
        self.assertEqual([r['status'] for r in self.tasks()], ['failed', 'released', 'pending'])

    def supplement_batch(self):
        video = self.snapshot()
        with db.get_db() as conn:
            link_id = conn.execute("INSERT INTO video_source_links(video_id,identity,magnet,position,first_seen_at,last_seen_at) VALUES(?,?,?,1,'now','now')",
                                  (video['id'], CD2Client.magnet_identity(LINK), LINK)).lastrowid
            batch = conn.execute("INSERT INTO supplement_batches(video_id,root,dest_folder,base_identity,created_at,updated_at) VALUES(?,'/115/supplement','/115/library/test1','base','now','now')", (video['id'],)).lastrowid
        return batch, link_id

    def test_supplement_resource_protection_is_shared(self):
        batch, link_id = self.supplement_batch()
        with db.get_db() as conn:
            conn.execute("INSERT INTO supplement_members(batch_id,link_id,identity,magnet,staging_folder,status,created_at,updated_at) VALUES(?,?,?,?,'/115/supplement/1','uncertain','now','now')",
                         (batch, link_id, CD2Client.magnet_identity(LINK), LINK))
        protected = reserve_single_transfer(self.snapshot(), DEST)['protection_result']
        self.assertEqual(protected['transfer_outcome'], 'supplement_resource_review')
        self.assertEqual(protected['status'], 'uncertain')
        self.assertEqual(self.tasks(), [])

    def test_active_publication_blocks_without_inspecting_own_push_job(self):
        db.enqueue_background_job('push_video', {'code': 'test1'})
        allowed = reserve_single_transfer(self.snapshot(), DEST)
        self.assertTrue(allowed['reserved'])
        with db.get_db() as conn:
            conn.execute('DELETE FROM download_tasks')
        batch, _link = self.supplement_batch()
        with db.get_db() as conn:
            conn.execute("""INSERT INTO supplement_publications
                (id,video_id,batch_id,request_key,revision,kind,layout,state,manifest,created_at,updated_at)
                VALUES('pub',?,?,'request','revision','supplement','single','needs_review','{}','now','now')""",
                (self.snapshot()['id'], batch))
        with self.assertRaisesRegex(ValueError, '补充发布'):
            reserve_single_transfer(self.snapshot(), DEST)
        self.assertEqual(self.tasks(), [])

    def scrape(self):
        tag = 'https://example.test/video/tag/test/'
        url = 'https://example.test/video/test1/'
        pages = lambda requested: archive_html(tag, url) if '/tag/' in requested else detail_html(url, [('测试艺人', tag)], LINK)
        with patch.object(MadouScraper, '_get', side_effect=pages):
            return MadouScraper().fetch_actor_videos('测试艺人', max_pages=1, auto_push=True)

    def test_scraper_commits_pending_before_rpc_and_updates_same_row(self):
        observed = []
        def rpc(**_kwargs):
            observed.extend(self.tasks())
            return {'success': True, 'status': 'success', 'dest_folder': DEST,
                    'staging_folder': '/115/staging/test1', 'task_id': 'remote-1'}
        with patch.object(CD2Client, 'add_offline_task', side_effect=rpc) as submit, \
                patch.object(Notifier, 'send_download_accepted') as notify:
            result = self.scrape()
        self.assertEqual(result['pushed_count'], 1)
        self.assertEqual([row['status'] for row in observed], ['pending'])
        task = self.tasks()[0]
        self.assertEqual(task['id'], observed[0]['id'])
        self.assertEqual((task['status'], task['external_task_id']), ('success', 'remote-1'))
        self.assertEqual((self.snapshot()['download_status'], self.snapshot()['mdc_status']), ('success', 'pending'))
        submit.assert_called_once()
        notify.assert_called_once()

    def test_process_interruption_after_remote_acceptance_keeps_intent_and_prevents_replay(self):
        class ProcessExit(BaseException):
            pass
        def accepted_then_exit(**_kwargs):
            self.assertEqual(self.tasks()[0]['status'], 'pending')
            raise ProcessExit()
        with patch.object(CD2Client, 'add_offline_task', side_effect=accepted_then_exit) as submit:
            with self.assertRaises(ProcessExit):
                self.scrape()
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(self.tasks()[0]['status'], 'pending')
        db.recover_stale_background_jobs()
        with patch.object(CD2Client, 'add_offline_task') as again:
            self.assertEqual(self.scrape()['pushed_count'], 0)
        again.assert_not_called()
        self.assertEqual(len(self.tasks()), 1)

    def test_rpc_exception_retains_protection_and_does_not_retry(self):
        with patch.object(CD2Client, 'add_offline_task', side_effect=RuntimeError('transport')) as submit:
            with self.assertRaises(RuntimeError):
                self.scrape()
        self.assertEqual(submit.call_count, 1)
        task = self.tasks()[0]
        self.assertEqual(task['status'], 'pending')
        self.assertIn('结果未确认', task['error_message'])
        with patch.object(CD2Client, 'add_offline_task') as again:
            self.scrape()
        again.assert_not_called()

    def test_manual_rpc_exception_retains_intent_and_prevents_replay(self):
        from app.api import push_video_download
        with patch.object(CD2Client, 'add_offline_task', side_effect=RuntimeError('transport')) as submit:
            with self.assertRaises(RuntimeError):
                push_video_download('test1')
        submit.assert_called_once()
        self.assertEqual(self.tasks()[0]['status'], 'pending')
        self.assertIn('结果未确认', self.tasks()[0]['error_message'])
        with patch.object(CD2Client, 'add_offline_task') as again:
            protected = push_video_download('test1')
        self.assertEqual(protected.status_code, 409)
        self.assertEqual(len(self.tasks()), 1)
        again.assert_not_called()

    def test_scraper_rejects_generation_change_before_reservation_without_rpc(self):
        def changed(video, dest):
            with db.get_db() as conn:
                conn.execute("UPDATE videos SET magnet=? WHERE code='test1'", (OTHER,))
            return reserve_single_transfer(video, dest)
        with patch('app.scraper.reserve_single_transfer', side_effect=changed), \
                patch.object(CD2Client, 'add_offline_task') as submit:
            self.assertEqual(self.scrape()['pushed_count'], 0)
        submit.assert_not_called()
        self.assertEqual(self.tasks(), [])

    def test_scraper_rejected_result_updates_reservation_without_success_notification(self):
        with patch.object(CD2Client, 'add_offline_task', return_value={
                'success': False, 'status': 'failed', 'submission_rejected': True, 'error': 'rejected'}), \
                patch.object(Notifier, 'send_download_accepted') as notify:
            self.assertEqual(self.scrape()['pushed_count'], 0)
        self.assertEqual(len(self.tasks()), 1)
        self.assertEqual((self.tasks()[0]['status'], self.tasks()[0]['error_message']), ('failed', 'rejected'))
        self.assertEqual(self.snapshot()['download_status'], 'pending')
        notify.assert_not_called()

    def test_scraper_existing_final_keeps_previous_mdc_state(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET mdc_status='success' WHERE code='test1'")
        with patch.object(CD2Client, 'add_offline_task', return_value={
                'success': True, 'status': 'success', 'already_present': True}), \
                patch.object(Notifier, 'send_download_accepted'):
            self.assertEqual(self.scrape()['pushed_count'], 1)
        self.assertEqual(self.snapshot()['mdc_status'], 'success')

