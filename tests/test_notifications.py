"""In-app messages are durable and never depend on a push provider."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from app import database as db, notifications as notices, source_review
from app.notifier import Notifier
from app.cd2_client import CD2Client
from app.emby_client import EmbyClient
from app.source_resources import sync_source_links


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def add_video(self, code='qa1'):
        magnet = 'magnet:?xt=urn:btih:'+'1'*40
        with db.get_db() as conn:
            vid = conn.execute("INSERT INTO videos(code,title,detail_url,magnet) VALUES(?,?,?,?)",
                               (code,'中性测试',f'https://example.test/video/{code}/',magnet)).lastrowid
            sync_source_links(conn, vid, [magnet])
        return magnet

    def test_push_messages_survive_disabled_and_failed_external_delivery(self):
        with patch('app.notifier.requests.post') as external:
            result = Notifier.send_notification('转存已接受', '只是提交成功', event_type='download_push', extra={'code':'qa1'})
            self.assertFalse(result['success']); external.assert_not_called()
        self.assertEqual(notices.snapshot()['unread_count'],1)
        db.update_settings({'webhook_enabled':'true','webhook_type':'generic','webhook_url':'https://example.test/hook'})
        with patch.object(Notifier,'_post_checked',side_effect=ValueError('通知服务拒绝')):
            self.assertFalse(Notifier.send_notification('刮削完成','入库待确认',event_type='mdc_success')['success'])
        rows = notices.snapshot()['items']
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[0]['event_type'],'delivery_failed')
        self.assertEqual(rows[1]['event_type'],'mdc_success')
        self.assertNotIn('emby_imported',[r['event_type'] for r in rows])

    def test_read_watermark_preserves_messages_arriving_after_snapshot(self):
        first = notices.record_event('一','内容',event_type='info')
        snap = notices.snapshot()
        later = notices.record_event('二','内容',event_type='resource_update')
        self.assertEqual(notices.mark_read(through_id=snap['latest_id'])['marked_read'],1)
        db.init_db()  # Restart/migration must preserve read history.
        rows = notices.snapshot(unread_only=True)
        self.assertEqual([r['id'] for r in rows['items']],[later])
        notices.mark_read(ids=[first])
        self.assertEqual(notices.snapshot()['unread_count'],1)
        with self.assertRaises(ValueError): notices.mark_read(ids=[later],through_id=later)

    def test_pagination_filters_and_sensitive_error_text(self):
        for i in range(25):
            notices.record_event(f'消息 {i}', 'https://user:password@example.test/path?token=secret token=hidden',
                                 level='error' if i%2 else 'info')
        data = notices.snapshot(level='error',limit=5,page=2)
        self.assertEqual(data['total'],12); self.assertEqual(len(data['items']),5)
        self.assertTrue(data['has_more']); self.assertEqual(data['unread_count'],25)
        self.assertNotIn('secret',json.dumps(data)); self.assertNotIn('password',data['items'][0]['content'])

    def test_source_change_emits_once_until_evidence_changes(self):
        primary = self.add_video()
        extra = 'magnet:?xt=urn:btih:'+'2'*40
        for _ in range(2):
            with db.get_db() as conn: source_review.record_observation(conn,'qa1',[primary,extra])
        self.assertEqual(notices.snapshot()['total'],1)
        with db.get_db() as conn: source_review.record_observation(conn,'qa1',[extra])
        self.assertEqual(notices.snapshot()['total'],2)
        for _ in range(2):
            with db.get_db() as conn: source_review.record_observation(conn,'qa1',[],state='network_error')
        self.assertEqual(notices.snapshot()['total'],3)

    def test_job_failure_is_recorded_once_per_terminal_transition(self):
        job = db.enqueue_background_job('qa_job',{'code':'qa1'})
        db.claim_background_job()
        db.finish_background_job(job['id'],False,error='已保留原资源')
        db.finish_background_job(job['id'],False,error='重复完成')
        rows = notices.snapshot()['items']
        self.assertEqual(len(rows),1); self.assertEqual(rows[0]['job_id'],job['id'])
        self.assertEqual(rows[0]['level'],'error')
        later = db.enqueue_background_job('qa_job',{'code':'qa1'})
        db.claim_background_job()
        db.finish_background_job(later['id'],True,{'review_required':True})
        self.assertEqual(notices.snapshot()['items'][0]['level'],'warning')

    def test_interrupted_worker_emits_one_error_without_replaying_job(self):
        job = db.enqueue_background_job('qa_interrupted',{'code':'qa1'})
        db.claim_background_job()
        self.assertEqual(db.recover_stale_background_jobs(),1)
        self.assertEqual(db.recover_stale_background_jobs(),0)
        rows = notices.snapshot()['items']
        self.assertEqual(len(rows),1); self.assertEqual(rows[0]['job_id'],job['id'])
        self.assertIn('进程中断', rows[0]['content'])

    def test_successful_source_rechecks_do_not_repeat_evidence_notifications(self):
        for _ in range(2):
            job = db.enqueue_background_job('check_source_page',{'code':'qa1'})
            db.claim_background_job()
            db.finish_background_job(job['id'],True,{'review_required':True})
        self.assertEqual(notices.snapshot()['total'],0)
        job = db.enqueue_background_job('check_source_page',{'code':'qa1'})
        db.claim_background_job(); db.finish_background_job(job['id'],False,error='复查失败')
        self.assertEqual(notices.snapshot()['total'],1)

    def test_source_health_event_levels_remain_meaningful_in_app(self):
        Notifier.send_notification('来源异常','已自动冷却',event_type='warning')
        Notifier.send_notification('来源恢复','已通过真实请求验证',event_type='success')
        self.assertEqual([row['level'] for row in notices.snapshot()['items']],['success','warning'])

    def test_emby_messages_require_new_unique_library_match(self):
        self.add_video('tx9001')
        db.update_settings({'emby_enabled':'true','emby_server_url':'http://example.test','emby_api_key':'test-only'})
        item = {'Id':'item-1','Name':'[tx9001] 中性测试','Path':'/library/[tx9001]/sample.mp4'}
        result = Mock(status_code=200)
        result.json.return_value = {'Items':[item],'TotalRecordCount':1}
        with patch('app.emby_client.requests.get',return_value=result):
            self.assertTrue(EmbyClient().sync_all_library_items()['success'])
            self.assertTrue(EmbyClient().sync_all_library_items()['success'])
        rows = notices.snapshot()['items']
        self.assertEqual(len(rows),1); self.assertEqual(rows[0]['event_type'],'emby_imported')

    def test_upgrade_seeds_only_current_work_once_and_preserves_business_rows(self):
        primary = self.add_video()
        with db.get_db() as conn:
            source_review.record_observation(conn,'qa1',[primary,'magnet:?xt=urn:btih:'+'2'*40])
            before = [tuple(r) for r in conn.execute('SELECT * FROM videos')]
            conn.execute('DROP TABLE app_notifications')
        db.init_db()
        self.assertEqual(notices.snapshot()['total'],1)
        self.assertIn('启用站内通知时',notices.snapshot()['items'][0]['content'])
        notices.mark_read(through_id=notices.snapshot()['latest_id'])
        db.init_db()
        self.assertEqual(notices.snapshot()['unread_count'],0)
        with db.get_db() as conn: self.assertEqual(before,[tuple(r) for r in conn.execute('SELECT * FROM videos')])

    def test_notifications_do_not_block_committed_actions_when_store_fails(self):
        with patch('app.notifications._record',side_effect=RuntimeError('test-only')):
            with patch('app.notifier.requests.post') as external:
                Notifier.send_notification('操作完成','结果保留')
                external.assert_not_called()
            job = db.enqueue_background_job('qa_job',{})
            db.claim_background_job(); db.finish_background_job(job['id'],False,error='测试错误')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT status FROM background_jobs WHERE id=?',(job['id'],)).fetchone()[0],'failed')

    def test_single_delete_is_idempotent_and_does_not_mark_hidden_messages_read(self):
        first = notices.record_event('删除这条', '内容')
        second = notices.record_event('保留这条', '内容')
        self.assertEqual(notices.delete_notifications(scope='single', notification_id=first),
                         {'success': True, 'deleted_count': 1})
        with db.get_db() as conn:
            deleted_at = conn.execute('SELECT deleted_at FROM app_notifications WHERE id=?', (first,)).fetchone()[0]
        self.assertTrue(deleted_at)
        self.assertEqual(notices.delete_notifications(scope='single', notification_id=first)['deleted_count'], 0)
        self.assertEqual(notices.delete_notifications(scope='single', notification_id=second+100)['deleted_count'], 0)
        self.assertEqual(notices.mark_read(ids=[first])['marked_read'], 0)
        self.assertEqual(notices.mark_read(through_id=second)['marked_read'], 1)
        data = notices.snapshot()
        self.assertEqual([row['id'] for row in data['items']], [second])
        self.assertEqual((data['total_count'], data['read_count'], data['unread_count']), (1, 1, 0))
        with db.get_db() as conn:
            row = conn.execute('SELECT read_at,deleted_at FROM app_notifications WHERE id=?', (first,)).fetchone()
        self.assertIsNone(row['read_at'])
        self.assertEqual(row['deleted_at'], deleted_at)

    def test_clear_read_uses_loaded_watermark_and_preserves_unread_and_new_messages(self):
        old_read = notices.record_event('旧已读', '内容')
        old_unread = notices.record_event('旧未读', '内容')
        notices.mark_read(ids=[old_read])
        loaded = notices.snapshot(unread_only=True)
        new_read = notices.record_event('新已读', '内容')
        notices.mark_read(ids=[new_read])
        new_unread = notices.record_event('新未读', '内容')
        self.assertEqual(notices.delete_notifications(scope='read', through_id=loaded['latest_id'])['deleted_count'], 1)
        self.assertEqual(notices.delete_notifications(scope='read', through_id=loaded['latest_id'])['deleted_count'], 0)
        data = notices.snapshot()
        self.assertEqual([row['id'] for row in data['items']], [new_unread, new_read, old_unread])
        self.assertEqual((data['total_count'], data['read_count'], data['unread_count']), (3, 1, 2))

    def test_clear_all_uses_loaded_watermark_and_keeps_monotonic_watermark_after_empty(self):
        first = notices.record_event('旧消息一', '内容')
        last = notices.record_event('旧消息二', '内容')
        notices.mark_read(ids=[first])
        loaded = notices.snapshot()
        later = notices.record_event('并发新消息', '内容')
        self.assertEqual(notices.delete_notifications(scope='all', through_id=loaded['latest_id'])['deleted_count'], 2)
        self.assertEqual(notices.delete_notifications(scope='all', through_id=loaded['latest_id'])['deleted_count'], 0)
        self.assertEqual([row['id'] for row in notices.snapshot()['items']], [later])
        self.assertEqual(notices.delete_notifications(scope='all', through_id=later)['deleted_count'], 1)
        data = notices.snapshot()
        self.assertEqual(data['latest_id'], later)
        self.assertGreater(data['latest_id'], last)
        self.assertEqual((data['items'], data['total'], data['total_count'], data['read_count'], data['unread_count']),
                         ([], 0, 0, 0, 0))
        self.assertEqual(notices.delete_notifications(scope='all', through_id=0)['deleted_count'], 0)
        fresh = notices.record_event('清空后的新消息', '内容')
        self.assertGreater(fresh, later)
        self.assertEqual(notices.snapshot()['latest_id'], fresh)

    def test_deleted_messages_are_excluded_from_filters_pagination_and_global_counts(self):
        keep_unread = notices.record_event('保留未读', '内容', level='error')
        remove_unread = notices.record_event('删除未读', '内容', level='warning')
        keep_read = notices.record_event('保留已读', '内容', level='error')
        remove_read = notices.record_event('删除已读', '内容', level='warning')
        notices.mark_read(ids=[keep_read, remove_read])
        for ident in (remove_unread, remove_read):
            notices.delete_notifications(scope='single', notification_id=ident)
        data = notices.snapshot(level='error', limit=1, page=2)
        self.assertEqual([row['id'] for row in data['items']], [keep_unread])
        self.assertFalse(data['has_more'])
        self.assertEqual((data['total'], data['total_count'], data['read_count'], data['unread_count']), (2, 2, 1, 1))
        data = notices.snapshot(level='error', unread_only=True)
        self.assertEqual([row['id'] for row in data['items']], [keep_unread])
        self.assertEqual((data['total'], data['total_count'], data['read_count']), (1, 2, 1))
        self.assertEqual(data['latest_id'], remove_read)
        self.assertEqual(notices.snapshot(level='warning')['total'], 0)
        self.assertNotIn('dedupe_key', data['items'][0])
        self.assertNotIn('deleted_at', data['items'][0])

    def test_deleted_event_dedupe_survives_restart_without_resurrection(self):
        ident = notices.record_event('重复事件', '内容', dedupe_key='qa:event:evidence1')
        notices.delete_notifications(scope='single', notification_id=ident)
        db.init_db()
        self.assertIsNone(notices.record_event('同一事件', '重复内容', dedupe_key='qa:event:evidence1'))
        self.assertEqual(notices.snapshot()['total_count'], 0)
        with db.get_db() as conn:
            row = conn.execute('SELECT * FROM app_notifications WHERE id=?', (ident,)).fetchone()
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM app_notifications').fetchone()[0], 1)
        self.assertTrue(row['deleted_at'])
        self.assertEqual(row['dedupe_key'], 'qa:event:evidence1')
        fresh = notices.record_event('证据变化', '新内容', dedupe_key='qa:event:evidence2')
        self.assertEqual([row['id'] for row in notices.snapshot()['items']], [fresh])

    def test_upgrade_adds_deletion_column_once_without_reseeding_or_changing_old_rows(self):
        with db.get_db() as conn:
            conn.execute('DROP TABLE app_notifications')
            conn.execute('''CREATE TABLE app_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL, level TEXT NOT NULL,
                title TEXT NOT NULL, content TEXT NOT NULL, video_code TEXT NOT NULL DEFAULT '', job_id INTEGER,
                dedupe_key TEXT UNIQUE, created_at TEXT NOT NULL, read_at TEXT)''')
            notices.record(conn, '旧消息', '原内容', dedupe_key='qa:migration')
            old = dict(conn.execute('SELECT * FROM app_notifications').fetchone())
        db.init_db()
        db.init_db()
        with db.get_db() as conn:
            rows = [dict(row) for row in conn.execute('SELECT * FROM app_notifications')]
            columns = [row[1] for row in conn.execute('PRAGMA table_info(app_notifications)')]
        self.assertEqual(columns.count('deleted_at'), 1)
        self.assertEqual(rows, [dict(old, deleted_at=None)])
        self.assertEqual(notices.snapshot()['total_count'], 1)

    def test_deletion_never_changes_business_or_other_database_tables(self):
        self.add_video()
        job = db.enqueue_background_job('qa_notification_delete', {'code': 'qa1'})
        first = notices.record_event('待处理', '业务保持', code='qa1', job_id=job['id'])
        second = notices.record_event('已读消息', '业务保持')
        third = notices.record_event('其他消息', '业务保持')
        notices.mark_read(ids=[second])
        def business_snapshot():
            with db.get_db() as conn:
                names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='app_notifications'")]
                return {name: [tuple(row) for row in conn.execute('SELECT * FROM "'+name.replace('"', '""')+'"')]
                        for name in names}
        before = business_snapshot()
        notices.delete_notifications(scope='single', notification_id=first)
        notices.delete_notifications(scope='read', through_id=third)
        notices.delete_notifications(scope='all', through_id=third)
        self.assertEqual(business_snapshot(), before)

    def test_delete_api_requires_auth_and_csrf_and_accepts_only_three_strict_shapes(self):
        from app.api import app
        from app.security import create_control_session, SESSION_COOKIE_NAME
        ident = notices.record_event('测试消息', '内容')
        invalid = [
            {}, {'scope': 'unknown', 'through_id': ident}, {'scope': 'single'},
            {'scope': 'single', 'id': 0}, {'scope': 'single', 'id': -1},
            {'scope': 'single', 'id': True}, {'scope': 'single', 'id': str(ident)},
            {'scope': 'single', 'id': float(ident)}, {'scope': 'single', 'id': None},
            {'scope': 'single', 'id': 2**63}, {'scope': 'single', 'id': ident, 'through_id': ident},
            {'scope': 'single', 'id': ident, 'unexpected': True},
        ]
        for scope in ('read', 'all'):
            invalid.extend([
                {'scope': scope}, {'scope': scope, 'through_id': -1},
                {'scope': scope, 'through_id': True}, {'scope': scope, 'through_id': str(ident)},
                {'scope': scope, 'through_id': float(ident)}, {'scope': scope, 'through_id': None},
                {'scope': scope, 'through_id': 2**63}, {'scope': scope, 'through_id': ident, 'id': ident},
                {'scope': scope, 'through_id': ident, 'unexpected': True},
            ])
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'qa', 'CNMUSE_PASSWORD': 'local-notification-test-only'}), \
                patch('app.api.start_scheduler'), TestClient(app) as client:
            path = '/api/notifications/delete'
            headers = {'Origin': 'http://testserver'}
            self.assertEqual(client.post(path, json={'scope': 'single', 'id': ident}, headers=headers).status_code, 401)
            client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
            self.assertEqual(client.post(path, json={'scope': 'single', 'id': ident},
                                         headers={'Origin': 'https://untrusted.test'}).status_code, 403)
            for payload in invalid:
                with self.subTest(payload=payload):
                    self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 422)
            self.assertEqual(notices.snapshot()['total_count'], 1)
            response = client.post(path, json={'scope': 'single', 'id': ident}, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'success': True, 'deleted_count': 1})
            self.assertEqual(client.post(path, json={'scope': 'single', 'id': ident}, headers=headers).json()['deleted_count'], 0)
            self.assertEqual(client.post(path, json={'scope': 'single', 'id': ident+100}, headers=headers).json()['deleted_count'], 0)
            read = notices.record_event('已读消息', '内容')
            notices.mark_read(ids=[read])
            unread = notices.record_event('未读消息', '内容')
            self.assertEqual(client.post(path, json={'scope': 'read', 'through_id': unread}, headers=headers).json()['deleted_count'], 1)
            self.assertEqual(client.post(path, json={'scope': 'all', 'through_id': 0}, headers=headers).json()['deleted_count'], 0)
            self.assertEqual(client.post(path, json={'scope': 'all', 'through_id': unread}, headers=headers).json()['deleted_count'], 1)

    def test_api_requires_auth_and_csrf_and_rejects_unbounded_read(self):
        from app.api import app
        from app.security import create_control_session, SESSION_COOKIE_NAME
        ident = notices.record_event('测试消息','<script>不执行</script>')
        with patch.dict(os.environ,{'CNMUSE_USERNAME':'qa','CNMUSE_PASSWORD':'local-notification-test-only'}),patch('app.api.start_scheduler'),TestClient(app) as client:
            self.assertEqual(client.get('/api/notifications').status_code,401)
            client.cookies.set(SESSION_COOKIE_NAME,create_control_session())
            self.assertEqual(client.get('/api/notifications?limit=101').status_code,422)
            self.assertEqual(client.get('/api/notifications').json()['unread_count'],1)
            self.assertEqual(client.post('/api/notifications/read',json={'ids':[ident]},headers={'Origin':'https://untrusted.test'}).status_code,403)
            self.assertEqual(client.post('/api/notifications/read',json={},headers={'Origin':'http://testserver'}).status_code,422)
            response = client.post('/api/notifications/read',json={'ids':[ident]},headers={'Origin':'http://testserver'})
            self.assertEqual(response.status_code,200)
            self.assertEqual(client.get('/api/notifications').json()['unread_count'],0)
