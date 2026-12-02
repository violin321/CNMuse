"""Isolated tests: never connect to a real CD2, MDC-NG, or Emby service."""
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from app.api import app

from app import database as db
from app.cd2_client import CD2Client
from app.mdc_bridge import MDCBridge
from app.mdc_publish_gate import (
    get_publish_gate_state,
    mark_publish_started,
    release_publish_slot,
    try_acquire_publish_slot,
)
from app.jobs import execute_background_job, process_one_background_job


class FakeCD2Filesystem:
    def __init__(self, root):
        self.root = root
        self.folder = root + '/torrent-folder'
        self.entries = {
            root: [self.item('torrent-folder', 0, 0), self.item('movie.nfo', 1, 600)],
            self.folder: [self.item('advert.txt', 1, 500)],
        }
        self.MoveFile = Mock(side_effect=self.move)
        self.RenameFile = Mock(side_effect=self.rename)
        self.DeleteFile = Mock(side_effect=AssertionError('Preparation must never delete'))
        self.AddOfflineFiles = Mock(return_value=SimpleNamespace(success=True, resultFilePaths=[], errorMessage=''))

    @staticmethod
    def item(name, file_type, size, file_hash=None):
        return SimpleNamespace(
            name=name, fileType=file_type, size=size,
            fileHashes={2: file_hash} if file_hash else {},
        )

    def GetSubFiles(self, request):
        if request.path not in self.entries:
            raise FileNotFoundError(request.path)
        return [SimpleNamespace(subFiles=list(self.entries[request.path]))]

    def move(self, request):
        source = request.theFilePaths[0]
        parent, name = source.rsplit('/', 1)
        item = next(i for i in self.entries[parent] if i.name == name)
        self.entries[parent].remove(item)
        self.entries.setdefault(request.destPath, []).append(item)
        if item.fileType == 0:
            destination = request.destPath.rstrip('/') + '/' + name
            subtree = {
                path: entries for path, entries in list(self.entries.items())
                if path == source or path.startswith(source + '/')
            }
            for path in subtree:
                del self.entries[path]
            for path, entries in subtree.items():
                self.entries[destination + path[len(source):]] = entries

    def rename(self, request):
        parent, name = request.theFilePath.rsplit('/', 1)
        item = next(i for i in self.entries[parent] if i.name == name)
        item.name = request.newName
        if item.fileType == 0:
            source = request.theFilePath
            destination = parent.rstrip('/') + '/' + request.newName
            subtree = {
                path: entries for path, entries in list(self.entries.items())
                if path == source or path.startswith(source + '/')
            }
            for path in subtree:
                del self.entries[path]
            for path, entries in subtree.items():
                self.entries[destination + path[len(source):]] = entries


class MDCPreparationTests(unittest.TestCase):
    def setUp(self):
        # API settings writes must never start real timers in an offline fixture.
        scheduler_patch = patch("app.api.start_scheduler")
        scheduler_patch.start()
        self.addCleanup(scheduler_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'test.db')
        db.init_db()
        MDCBridge._last_checked_id = 0
        MDCBridge._last_gate_notice = None
        self.root = '/115open/媒体库/madouni/艺人/[tx9999] 测试片'
        self.fake = FakeCD2Filesystem(self.root)

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    @staticmethod
    def login(client):
        page = client.get('/login')
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        response = client.post('/login', data={
            'username': 'tester', 'password': 'long-private-test-password',
            'csrf_token': csrf, 'next': '/',
        }, follow_redirects=False)
        assert response.status_code == 303

    def client(self):
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake):
            return CD2Client().prepare_main_video_for_mdc(self.root, 'tx9999', '测试片')

    def add_video(self, code, status='pending'):
        with db.get_db() as conn:
            conn.execute('INSERT INTO videos (code,title,detail_url,download_status,mdc_status) VALUES (?,?,?,?,?)',
                         (code, '测试片', f'https://example.test/{code}', 'success', status))

    def test_existing_download_task_table_migrates_without_erasing_rows(self):
        legacy_db = os.path.join(self.temp.name, 'legacy.db')
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.execute('CREATE TABLE download_tasks (id INTEGER PRIMARY KEY, video_code TEXT, magnet TEXT)')
            conn.execute("INSERT INTO download_tasks VALUES (1,'txold','magnet:?old')")
            conn.commit()
        db.DB_PATH = legacy_db
        db.init_db()
        with db.get_db() as conn:
            cols = [r[1] for r in conn.execute('PRAGMA table_info(download_tasks)')]
            self.assertIn('staging_folder', cols)
            self.assertEqual(tuple(conn.execute('SELECT video_code,staging_folder FROM download_tasks WHERE id=1').fetchone()),
                             ('txold', None))
        db.DB_PATH = os.path.join(self.temp.name, 'test.db')

    def test_staging_path_validation_and_settings_rejection(self):
        final = '/115open/媒体库/madouni/{actor}/[{code}] {title}'
        good = '/115open/CNMuse-Staging/{actor}/[{code}] {title}'
        CD2Client.validate_staging_template(good, final)
        for path in ['/115open/媒体库/madouni/staging/{code}',
                     '/other/CNMuse-Staging/{code}', '/115open/CNMuse-Staging/../{code}',
                     '/115open/CNMuse-Staging/{actor}']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                CD2Client.validate_staging_template(path, final)
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'tester', 'CNMUSE_PASSWORD': 'long-private-test-password'}):
            client = TestClient(app)
            self.login(client)
            response = client.post('/api/settings',
                json={'settings': {'cd2_dest_folder': final,
                                   'cd2_staging_folder': '/115open/媒体库/madouni/staging/{code}'}})
            client.close()
        self.assertEqual(response.status_code, 422)
        self.assertEqual(db.get_setting('cd2_staging_folder'), '')
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'tester', 'CNMUSE_PASSWORD': 'long-private-test-password'}):
            client = TestClient(app)
            self.login(client)
            response = client.post('/api/settings',
                json={'settings': {'cd2_dest_folder': final, 'cd2_staging_folder': good,
                                   'scheduler_enabled': 'false'}})
            client.close()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['settings']['cd2_staging_folder'], good)
        self.assertEqual(db.get_setting('scheduler_enabled'), 'false')

    def test_staged_submit_waits_for_scheduler_and_never_preinjects_nfo(self):
        final = '/115open/媒体库/madouni/{actor}/[{code}] {title}'
        stage = '/115open/CNMuse-Staging/{actor}/[{code}] {title}'
        db.update_settings({'cd2_dest_folder': final, 'cd2_staging_folder': stage,
                            'mdcng_enabled': 'true', 'scheduler_enabled': 'false'})
        client = CD2Client()
        with patch.object(client, '_get_grpc_client', return_value=self.fake) as grpc:
            response = client.add_offline_task('magnet:?xt=urn:btih:sample', actor='艺人', code='tx9999', title='测试片')
        self.assertFalse(response['success'])
        grpc.assert_not_called()
        db.set_setting('scheduler_enabled', 'true')
        stage_dir = '/115open/CNMuse-Staging/艺人/[tx9999] 测试片'
        with patch.object(client, '_get_grpc_client', return_value=self.fake), \
             patch.object(client, 'ensure_folder_exists') as ensure, \
             patch.object(client, 'inject_movie_nfo') as nfo:
            response = client.add_offline_task('magnet:?xt=urn:btih:sample', actor='艺人', code='tx9999', title='测试片')
        self.assertTrue(response['success'])
        self.assertEqual(response['dest_folder'], self.root)
        self.assertEqual(response['staging_folder'], stage_dir)
        self.assertEqual(self.fake.AddOfflineFiles.call_args.args[0].toFolder, stage_dir)
        ensure.assert_called_once_with(self.fake, stage_dir)
        nfo.assert_not_called()
        self.fake.DeleteFile.assert_not_called()


    def test_base32_btih_is_converted_to_minimal_hex_magnet(self):
        raw = "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH&dn=sample&tr=https%3A%2F%2Ftracker.test"
        normalized, changed = CD2Client.normalize_magnet_for_cd2(raw)
        self.assertTrue(changed)
        self.assertEqual(normalized, "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567")
        self.assertNotIn("&dn=", normalized)
        self.assertNotIn("&tr=", normalized)
        self.assertIn("&dn=sample", raw)

    def test_hex_btih_is_uppercased_and_stripped_to_xt(self):
        raw = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=sample"
        normalized, changed = CD2Client.normalize_magnet_for_cd2(raw)
        self.assertTrue(changed)
        self.assertEqual(normalized, "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567")

    def test_nonstandard_magnet_is_left_unchanged(self):
        raw = "magnet:?xt=urn:btih:sample"
        self.assertEqual(CD2Client.normalize_magnet_for_cd2(raw), (raw, False))

    def test_add_offline_task_submits_normalized_magnet_only(self):
        raw = "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH&dn=original-name"
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'), \
             patch.object(CD2Client, 'inject_movie_nfo'):
            result = CD2Client().add_offline_task(raw, actor='艺人', code='xjx-0593', title='测试片')
        self.assertTrue(result['success'], result)
        request = self.fake.AddOfflineFiles.call_args.args[0]
        self.assertEqual(request.urls, "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567")
        self.assertEqual(raw, "magnet:?xt=urn:btih:AERUKZ4JVPG66AJDIVTYTK6N54ASGRLH&dn=original-name")

    def test_115_invalid_link_error_is_actionable_and_redacted(self):
        class FakeCode:
            name = "INTERNAL"

        class FakeRpcError(Exception):
            def code(self):
                return FakeCode()

            def details(self):
                return "115open(10158028) code: 10004 message: 错误的链接 magnet:?xt=urn:btih:SECRET"

        message = CD2Client._rpc_user_message(FakeRpcError())
        self.assertIn("10004", message)
        self.assertIn("规范化 BTIH", message)
        self.assertNotIn("SECRET", message)
        self.assertNotIn("magnet:?", message)

    def test_rpc_error_reports_status_and_details_instead_of_private_class_name(self):
        class FakeCode:
            name = "UNKNOWN"

        class FakeRpcError(Exception):
            def code(self):
                return FakeCode()

            def details(self):
                return 'offline destination is not supported'

        fake = FakeCD2Filesystem(self.root)
        fake.AddOfflineFiles.side_effect = FakeRpcError()
        with patch.object(CD2Client, '_get_grpc_client', return_value=fake), \
             patch.object(CD2Client, 'ensure_folder_exists'), \
             patch.object(CD2Client, 'inject_movie_nfo'):
            result = CD2Client().add_offline_task('magnet:?xt=urn:btih:sample',
                actor='艺人', code='tx9999', title='测试片')
        self.assertFalse(result['success'])
        self.assertEqual(result['status'], 'pending')
        self.assertTrue(result['submission_unknown'])
        self.assertIn('结果未确认', result['error'])
        self.assertIn('offline destination is not supported', result['error'])
        self.assertNotIn('_InactiveRpcError', result['error'])



    def test_offline_permission_error_has_actionable_message(self):
        class FakeCode:
            name = "PERMISSION_DENIED"

        class FakeRpcError(Exception):
            def code(self):
                return FakeCode()

            def details(self):
                return 'add offline download permission required'

        message = CD2Client._rpc_user_message(FakeRpcError())
        self.assertIn('添加离线下载', message)
        self.assertIn('Token', message)

    def test_transient_internal_rpc_error_does_not_replay_submission(self):
        class FakeCode:
            name = "INTERNAL"

        class FakeRpcError(Exception):
            def code(self):
                return FakeCode()

            def details(self):
                return 'reqwest::Error SendRequest hyper::Error(IncompleteMessage)'

        fake = FakeCD2Filesystem(self.root)
        success = SimpleNamespace(success=True, resultFilePaths=[], errorMessage='')
        fake.AddOfflineFiles.side_effect = [FakeRpcError(), FakeRpcError(), success]
        with patch.object(CD2Client, '_get_grpc_client', return_value=fake), \
             patch.object(CD2Client, 'ensure_folder_exists'), \
             patch.object(CD2Client, 'inject_movie_nfo'):
            result = CD2Client().add_offline_task('magnet:?xt=urn:btih:sample',
                actor='艺人', code='tx9999', title='测试片')
        self.assertFalse(result['success'], result)
        self.assertEqual(result['status'], 'pending')
        self.assertTrue(result['submission_unknown'])
        self.assertEqual(fake.AddOfflineFiles.call_count, 1)

    def test_publish_only_normalized_main_video_and_reconciles_interruption(self):
        db.set_setting('cd2_dest_folder', '/115open/媒体库/madouni/{actor}/[{code}] {title}')
        stage_dir = '/115open/CNMuse-Staging/艺人/[tx9999] 测试片'
        self.fake.entries[self.root] = []  # staging mode never precreates movie.nfo in the watched folder
        self.fake.entries[stage_dir] = [self.fake.item('download', 0, 0)]
        self.fake.entries[stage_dir + '/download'] = [
            self.fake.item('2048-original.mp4', 1, 200_000_000),
            self.fake.item('advert.txt', 1, 500),
        ]
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            client = CD2Client()
            result = client.publish_staged_video(stage_dir, self.root, 'tx9999', '测试片')
            self.assertTrue(result['success'], result)
            self.assertEqual(result['main_video'], '[tx9999] 测试片.mp4')
            self.assertEqual(client.publish_staged_video(stage_dir, self.root, 'tx9999', '测试片')['status'], 'ready')
        self.assertEqual(self.fake.MoveFile.call_count, 2)  # nested -> staging; staging -> watched target
        self.fake.RenameFile.assert_called_once()
        self.fake.DeleteFile.assert_not_called()
        self.assertIn('advert.txt', [i.name for i in self.fake.entries[stage_dir + '/download']])
        self.assertEqual([i.name for i in self.fake.entries[self.root] if i.fileType != 0], ['[tx9999] 测试片.mp4'])

    def _queue_code_only_repair(self, *, expected_size=456_817_987):
        self.add_video('tx88', 'failed')
        with db.get_db() as conn:
            conn.execute('INSERT INTO download_tasks (video_code,magnet,dest_folder,status) VALUES (?,?,?,?)',
                         ('tx88', 'magnet:?xt=urn:btih:sample', self.root, 'success'))
        old = '[tx88] 原文件.mp4'
        self.fake.entries[self.root] = [self.fake.item(old, 1, 456_817_987), self.fake.item('movie.nfo', 1, 600)]
        queued = db.enqueue_background_job('repair_mdc_code_only',
            {'code': 'tx88', 'expected_name': old, 'expected_size': expected_size},
            dedupe_key='repair_mdc_code_only:tx88')
        return queued, old

    def test_queued_single_repair_waits_for_gate_then_renames_only_one_video(self):
        queued, old = self._queue_code_only_repair()
        self.assertTrue(db.has_queued_manual_publication())
        with patch('app.mdc_publish_gate.try_acquire_publish_slot', return_value={
            'acquired': False, 'reason': 'active', 'owner_code': 'txother', 'remaining_seconds': 30,
        }), patch.object(CD2Client, '_get_grpc_client', return_value=self.fake):
            deferred = process_one_background_job()
        self.assertTrue(deferred['deferred'])
        self.fake.RenameFile.assert_not_called()
        with db.get_db() as conn:
            job = conn.execute('SELECT status,attempts FROM background_jobs WHERE id=?', (queued['id'],)).fetchone()
        self.assertEqual(tuple(job), ('queued', 0))
        with db.get_db() as conn:
            conn.execute('UPDATE background_jobs SET available_at=NULL WHERE id=?', (queued['id'],))
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake):
            done = process_one_background_job()
        self.assertTrue(done['success'], done)
        self.fake.RenameFile.assert_called_once()
        self.fake.DeleteFile.assert_not_called()
        self.assertEqual([i.name for i in self.fake.entries[self.root]], ['TX-88.mp4', 'movie.nfo'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx88'").fetchone()[0], 'ready_for_mdc')
        self.assertEqual(get_publish_gate_state()['owner_code'], 'tx88')

    def test_single_repair_does_not_overwrite_early_mdc_failure(self):
        self._queue_code_only_repair()
        original = CD2Client.prepare_main_video_for_mdc
        def publish_then_fail_callback(client, *args, **kwargs):
            with db.get_db() as conn:
                # The reservation is visible before a watcher can react.
                self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx88'").fetchone()[0],
                                 'ready_for_mdc')
            result = original(client, *args, **kwargs)
            with db.get_db() as conn:
                conn.execute("UPDATE videos SET mdc_status='failed' WHERE code='tx88'")
            release_publish_slot('tx88')
            return result
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'prepare_main_video_for_mdc', publish_then_fail_callback):
            done = process_one_background_job()
        self.assertTrue(done['success'], done)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx88'").fetchone()[0], 'failed')
        self.fake.RenameFile.assert_called_once()

    def test_queued_single_repair_aborts_on_candidate_change_without_writing(self):
        self._queue_code_only_repair(expected_size=123_000_000)
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake):
            result = process_one_background_job()
        self.assertFalse(result['success'])
        self.fake.RenameFile.assert_not_called()
        self.assertIsNone(get_publish_gate_state()['owner_code'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx88'").fetchone()[0], 'failed')

    def test_single_repair_rechecks_candidates_after_lock(self):
        self._queue_code_only_repair()
        original = CD2Client.inspect_main_video_candidates
        def inspect_and_change(client, folder):
            result = original(client, folder)
            self.fake.entries[self.root].append(self.fake.item('another.mp4', 1, 230_000_000))
            return result
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'inspect_main_video_candidates', inspect_and_change):
            result = process_one_background_job()
        self.assertFalse(result['success'])
        self.fake.RenameFile.assert_not_called()
        self.assertIsNone(get_publish_gate_state()['owner_code'])

    def test_opt_in_code_only_name_publishes_and_reconciles_without_duplicate(self):
        db.set_setting('mdcng_code_only_filename', 'true')
        db.set_setting('cd2_dest_folder', '/115open/媒体库/madouni/{actor}/[{code}] {title}')
        stage_dir = '/115open/CNMuse-Staging/艺人/[tx9999] 测试片'
        self.fake.entries[self.root] = []
        self.fake.entries[stage_dir] = [self.fake.item('source.mp4', 1, 200_000_000)]
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            client = CD2Client()
            first = client.publish_staged_video(stage_dir, self.root, 'tx9999', '测试片')
            second = client.publish_staged_video(stage_dir, self.root, 'tx9999', '测试片')
        self.assertTrue(first['success'], first)
        self.assertEqual(first['main_video'], 'TX-9999.mp4')
        self.assertTrue(second['success'], second)
        self.assertEqual(self.fake.RenameFile.call_count, 1)
        self.assertEqual(self.fake.MoveFile.call_count, 1)
        self.fake.DeleteFile.assert_not_called()

    def test_opt_in_rejects_short_number_without_mutating_file(self):
        db.set_setting('mdcng_code_only_filename', 'true')
        self.fake.entries[self.fake.folder].append(self.fake.item('source.mp4', 1, 200_000_000))
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake):
            result = CD2Client().prepare_main_video_for_mdc(self.root, 'tx1', '测试片')
        self.assertEqual(result['status'], 'ambiguous')
        self.fake.RenameFile.assert_not_called()
        self.fake.MoveFile.assert_not_called()
        self.fake.DeleteFile.assert_not_called()

    def test_staged_task_publishes_one_file_and_marks_ready_not_scraped(self):
        final = '/115open/媒体库/madouni/{actor}/[{code}] {title}'
        stage = '/115open/CNMuse-Staging/{actor}/[{code}] {title}'
        stage_dir = '/115open/CNMuse-Staging/艺人/[tx9999] 测试片'
        db.update_settings({'cd2_dest_folder': final, 'cd2_staging_folder': stage,
                            'scheduler_enabled': 'true', 'mdcng_enabled': 'true'})
        self.fake.entries[self.root] = []
        self.fake.entries[stage_dir] = [self.fake.item('download', 0, 0)]
        self.fake.entries[stage_dir + '/download'] = [
            self.fake.item('source.mp4', 1, 200_000_000),
            self.fake.item('ad.txt', 1, 100),
        ]
        self.add_video('tx9999', 'none')
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            response = CD2Client().add_offline_task('magnet:?xt=urn:btih:sample',
                actor='艺人', code='tx9999', title='测试片')
            self.assertTrue(response['success'])
            with db.get_db() as conn:
                conn.execute('INSERT INTO download_tasks (video_code,magnet,dest_folder,staging_folder,status) VALUES (?,?,?,?,?)',
                             ('tx9999', 'magnet:?xt=urn:btih:sample', response['dest_folder'],
                              response['staging_folder'], 'success'))
                db.record_cd2_submission(conn, 'tx9999')
            MDCBridge().scan_and_auto_bridge()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0],
                             'ready_for_mdc')
        self.assertIn('[tx9999] 测试片.mp4', [i.name for i in self.fake.entries[self.root]])
        self.assertIn('ad.txt', [i.name for i in self.fake.entries[stage_dir + '/download']])
        self.fake.DeleteFile.assert_not_called()

    def test_waits_for_main_video_then_only_moves_and_renames_once(self):
        self.assertEqual(self.client()['status'], 'waiting')
        self.fake.entries[self.fake.folder].append(self.fake.item('2048.vip-原始名.mp4', 1, 2_824_366_111))
        result = self.client()
        self.assertTrue(result['success'])
        self.assertEqual(result['main_video'], '[tx9999] 测试片.mp4')
        self.fake.MoveFile.assert_called_once()
        self.fake.RenameFile.assert_called_once()
        self.fake.DeleteFile.assert_not_called()
        self.assertIn('advert.txt', [i.name for i in self.fake.entries[self.fake.folder]])
        self.assertTrue(self.client()['success'])
        self.fake.MoveFile.assert_called_once()
        self.fake.RenameFile.assert_called_once()

    def test_large_junk_directory_does_not_hide_single_main_video(self):
        self.fake.entries[self.fake.folder].append(self.fake.item('main.mp4', 1, 680_000_000))
        junk = self.fake.folder + '/ads'
        self.fake.entries[self.fake.folder].append(self.fake.item('ads', 0, 0))
        self.fake.entries[junk] = [
            self.fake.item(f'frame-{i}.jpg', 1, 10_000) for i in range(2_100)
        ]
        result = self.client()
        self.assertTrue(result['success'], result)
        self.assertEqual(result['main_video'], '[tx9999] 测试片.mp4')
        self.fake.DeleteFile.assert_not_called()

    def test_main_video_four_levels_down_is_found(self):
        parent = self.fake.folder
        for index in range(3):
            child = parent + f'/nested-{index}'
            self.fake.entries[parent].append(self.fake.item(f'nested-{index}', 0, 0))
            self.fake.entries[child] = []
            parent = child
        self.fake.entries[parent].append(self.fake.item('deep-main.mp4', 1, 2_548_000_000))
        result = self.client()
        self.assertTrue(result['success'], result)
        self.assertEqual(result['main_video'], '[tx9999] 测试片.mp4')
        self.fake.DeleteFile.assert_not_called()

    def test_video_wrapped_by_same_named_directory_renames_before_move(self):
        self.fake.entries[self.root] = [self.fake.item('source.mp4', 0, 0)]
        wrapper = self.root + '/source.mp4'
        self.fake.entries[wrapper] = [self.fake.item('source.mp4', 1, 680_000_000)]
        result = self.client()
        self.assertTrue(result['success'], result)
        self.assertEqual(result['main_video'], '[tx9999] 测试片.mp4')
        self.assertEqual(self.fake.RenameFile.call_count, 1)
        self.assertEqual(self.fake.MoveFile.call_count, 1)
        self.assertEqual(
            self.fake.MoveFile.call_args.args[0].theFilePaths[0],
            wrapper + '/[tx9999] 测试片.mp4',
        )
        self.assertIn('source.mp4', [i.name for i in self.fake.entries[self.root]])
        self.fake.DeleteFile.assert_not_called()

    def test_multiple_large_videos_or_collision_never_mutates(self):
        self.fake.entries[self.fake.folder].extend([
            self.fake.item('part1.mp4', 1, 200_000_000),
            self.fake.item('part2.mp4', 1, 200_000_000),
        ])
        result = self.client()
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(result['reason'], 'multiple_main_videos')
        self.assertEqual(result['candidate_count'], 2)
        self.fake.entries[self.fake.folder].pop()
        self.fake.entries[self.root].append(self.fake.item('[tx9999] 测试片.mp4', 1, 1))
        self.assertEqual(self.client()['status'], 'ambiguous')
        self.fake.MoveFile.assert_not_called()
        self.fake.RenameFile.assert_not_called()
        self.fake.DeleteFile.assert_not_called()

    def test_hash_identical_duplicate_copies_are_one_logical_candidate(self):
        self.fake.entries[self.fake.folder].extend([
            self.fake.item('main.mp4', 1, 200_000_000, 'SAME-SHA1'),
            self.fake.item('main(1).mp4', 1, 200_000_000, 'SAME-SHA1'),
        ])
        result = self.client()
        self.assertTrue(result['success'])
        self.assertEqual(result['duplicate_candidates'], 1)
        self.assertEqual(result['main_video'], '[tx9999] 测试片.mp4')
        self.assertIn('main(1).mp4', [item.name for item in self.fake.entries[self.fake.folder]])
        self.fake.DeleteFile.assert_not_called()

    def test_duplicate_pair_plus_distinct_video_is_two_logical_candidates(self):
        self.fake.entries[self.fake.folder].extend([
            self.fake.item('main.mp4', 1, 200_000_000, 'SAME-SHA1'),
            self.fake.item('main(1).mp4', 1, 200_000_000, 'SAME-SHA1'),
            self.fake.item('bonus.mp4', 1, 220_000_000, 'OTHER-SHA1'),
        ])
        result = self.client()
        self.assertFalse(result['success'])
        self.assertEqual(result['reason'], 'multiple_main_videos')
        self.assertEqual(result['candidate_count'], 2)
        self.assertEqual(result['duplicate_candidates'], 1)
        self.fake.MoveFile.assert_not_called()
        self.fake.RenameFile.assert_not_called()

    def test_manual_candidate_selection_publishes_only_selected_video(self):
        db.set_setting('cd2_dest_folder', '/115open/媒体库/madouni/{actor}/[{code}] {title}')
        stage_dir = '/115open/CNMuse-Staging/艺人/[tx9999] 测试片'
        self.fake.entries[self.root] = []
        self.fake.entries[stage_dir] = [
            self.fake.item('part-a.mp4', 1, 200_000_000, 'PART-A'),
            self.fake.item('part-b.mkv', 1, 300_000_000, 'PART-B'),
        ]
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            result = CD2Client().publish_staged_video(
                stage_dir, self.root, 'tx9999', '测试片', selected_path='part-b.mkv'
            )
        self.assertTrue(result['success'], result)
        self.assertEqual(result['main_video'], '[tx9999] 测试片.mkv')
        self.assertEqual(
            [item.name for item in self.fake.entries[stage_dir] if item.fileType != 0],
            ['part-a.mp4'],
        )
        self.assertEqual(
            [item.name for item in self.fake.entries[self.root] if item.fileType != 0],
            ['[tx9999] 测试片.mkv'],
        )
        self.fake.DeleteFile.assert_not_called()

    def test_confirmed_parts_are_prepared_outside_watch_then_published_as_one_folder(self):
        db.set_setting('cd2_dest_folder', '/115open/媒体库/madouni/{actor}/[{code}] {title}')
        stage_dir = '/115open/CNMuse-Staging/艺人/[tx9999] 测试片'
        stage_parent = '/115open/CNMuse-Staging/艺人'
        stage_name = '[tx9999] 测试片'
        temp_name = stage_name + '.cnmuse-parts'
        temp_dir = stage_parent + '/' + temp_name
        target_parent = '/115open/媒体库/madouni/艺人'
        target_dir = target_parent + '/' + stage_name
        self.fake.entries = {
            stage_parent: [self.fake.item(stage_name, 0, 0), self.fake.item(temp_name, 0, 0)],
            stage_dir: [
                self.fake.item('part-b.mkv', 1, 300_000_000, 'PART-B'),
                self.fake.item('part-a.mp4', 1, 200_000_000, 'PART-A'),
                self.fake.item('advert.txt', 1, 500),
            ],
            temp_dir: [],
            target_parent: [],
        }
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            result = CD2Client().publish_staged_parts(
                stage_dir,
                target_dir,
                'tx9999',
                '测试片',
                ['part-b.mkv', 'part-a.mp4'],
                part_suffix_template='-cd{part}',
            )
        self.assertTrue(result['success'], result)
        self.assertEqual(result['part_count'], 2)
        self.assertEqual(
            sorted(item.name for item in self.fake.entries[target_dir] if item.fileType != 0),
            ['TX9999-cd1.mkv', 'TX9999-cd2.mp4'],
        )
        self.assertEqual(
            [item.name for item in self.fake.entries[stage_dir] if item.fileType != 0],
            ['advert.txt'],
        )
        self.fake.DeleteFile.assert_not_called()

    def test_candidate_selection_rejects_traversal_and_changed_candidate(self):
        self.fake.entries[self.fake.folder].extend([
            self.fake.item('part-a.mp4', 1, 200_000_000, 'PART-A'),
            self.fake.item('part-b.mkv', 1, 300_000_000, 'PART-B'),
        ])
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake):
            client = CD2Client()
            traversal = client.prepare_main_video_for_mdc(
                self.root, 'tx9999', '测试片', selected_path='../part-a.mp4'
            )
            changed = client.prepare_main_video_for_mdc(
                self.root, 'tx9999', '测试片', selected_path='missing.mp4'
            )
        self.assertEqual(traversal['reason'], 'invalid_candidate')
        self.assertEqual(changed['reason'], 'candidate_changed')
        self.fake.MoveFile.assert_not_called()
        self.fake.RenameFile.assert_not_called()

    def test_one_letter_madouqu_code_is_not_rewritten_to_another_title(self):
        self.fake.entries[self.fake.folder].append(
            self.fake.item('source.mp4', 1, 300_000_000, 'M70-HASH')
        )
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake):
            result = CD2Client().prepare_main_video_for_mdc(
                self.root, 'm70', '欲望老师勾引学生内射肉棒面前秒变母狗'
            )
        self.assertTrue(result['success'], result)
        self.assertEqual(
            result['main_video'],
            '[m70] 欲望老师勾引学生内射肉棒面前秒变母狗.mp4',
        )

    def _collection_archive_fixture(self):
        db.set_setting('cd2_dest_folder', '/115open/媒体库/madouni/{actor}/[{code}] {title}')
        source = self.fake.folder
        self.fake.entries[source] = [
            self.fake.item('part1.mp4', 1, 200_000_000, 'PART-1'),
            self.fake.item('part2.mp4', 1, 220_000_000, 'PART-2'),
            self.fake.item('advert.txt', 1, 500),
        ]
        target_parent = '/115open/媒体库/ni/合集/艺人'
        target = target_parent + '/[tx9999] 测试片'
        self.fake.entries[target_parent] = []
        return source, target_parent, target

    def test_archive_existing_collection_moves_whole_directory_and_reads_back(self):
        source, _target_parent, target = self._collection_archive_fixture()
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            result = CD2Client().archive_existing_collection(source, target)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['candidate_count'], 2)
        self.assertIn(target, self.fake.entries)
        self.assertIn('advert.txt', [item.name for item in self.fake.entries[target]])
        self.fake.DeleteFile.assert_not_called()
        self.fake.AddOfflineFiles.assert_not_called()

    def test_archive_existing_collection_never_overwrites_existing_target(self):
        source, _target_parent, target = self._collection_archive_fixture()
        self.fake.entries[target] = [
            self.fake.item('existing1.mp4', 1, 200_000_000, 'EXISTING-1'),
            self.fake.item('existing2.mp4', 1, 220_000_000, 'EXISTING-2'),
        ]
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            result = CD2Client().archive_existing_collection(source, target)
        self.assertFalse(result['success'])
        self.assertEqual(result['status'], 'ambiguous')
        self.assertIn('目标已存在', result['message'])
        self.fake.MoveFile.assert_not_called()
        self.fake.RenameFile.assert_not_called()

    def test_archive_existing_collection_recovers_after_move_before_rename(self):
        source, _target_parent, target = self._collection_archive_fixture()
        self.fake.RenameFile.side_effect = RuntimeError('temporary rename failure')
        with patch.object(CD2Client, '_get_grpc_client', return_value=self.fake), \
             patch.object(CD2Client, 'ensure_folder_exists'):
            first = CD2Client().archive_existing_collection(source, target)
            self.assertEqual(first['status'], 'retry')
            self.fake.RenameFile.side_effect = self.fake.rename
            second = CD2Client().archive_existing_collection(source, target)
        self.assertTrue(second['success'], second)
        self.assertEqual(self.fake.MoveFile.call_count, 1)
        self.assertEqual(self.fake.RenameFile.call_count, 2)
        self.assertIn(target, self.fake.entries)

    def test_bridge_marks_multiple_videos_for_collection_review_and_releases_gate(self):
        self.add_video('txmulti', 'pending')
        ambiguous = {
            'success': False, 'status': 'ambiguous', 'reason': 'multiple_main_videos',
            'candidate_count': 3, 'duplicate_candidates': 1,
        }
        with patch.object(CD2Client, 'prepare_main_video_for_mdc', return_value=ambiguous), \
             patch('app.notifier.Notifier.send_collection_review', return_value={'success': True}) as notify:
            MDCBridge().scan_and_auto_bridge()
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT media_type, collection_count, mdc_status FROM videos WHERE code='txmulti'"
            ).fetchone()
        self.assertEqual(tuple(row), ('movie', 3, 'collection_review'))
        self.assertIsNone(get_publish_gate_state()['owner_code'])
        notify.assert_called_once()

    def test_resumes_after_move_if_rename_failed(self):
        self.fake.entries[self.fake.folder].append(self.fake.item('source.mp4', 1, 200_000_000))
        self.fake.RenameFile.side_effect = RuntimeError('temporary failure')
        self.assertEqual(self.client()['status'], 'retry')
        self.fake.RenameFile.side_effect = self.fake.rename
        self.assertTrue(self.client()['success'])
        self.fake.MoveFile.assert_called_once()
        self.fake.DeleteFile.assert_not_called()

    def test_bridge_rotates_when_more_than_five_pending_tasks(self):
        for i in range(7):
            self.add_video(f'tx{i:04d}', 'pending')
        with patch.object(CD2Client, 'prepare_main_video_for_mdc',
                          return_value={'success': False, 'status': 'waiting'}) as prepare:
            MDCBridge().scan_and_auto_bridge()
            MDCBridge().scan_and_auto_bridge()
        seen = {call.args[1] for call in prepare.call_args_list}
        self.assertEqual(seen, {f'tx{i:04d}' for i in range(7)})

    def test_bridge_yields_to_queued_manual_publication(self):
        self.add_video('tx0001', 'pending')
        db.enqueue_background_job('resolve_collection_parts', {'code': 'txmulti'},
                                  dedupe_key='resolve_collection_parts:txmulti')
        with patch.object(CD2Client, 'prepare_main_video_for_mdc') as prepare:
            MDCBridge().scan_and_auto_bridge()
        prepare.assert_not_called()
        self.assertIsNone(get_publish_gate_state()['owner_code'])

    def test_bridge_publishes_exactly_one_until_matching_webhook_releases_gate(self):
        self.add_video('tx0001', 'pending')
        self.add_video('tx0002', 'pending')
        ready = {'success': True, 'status': 'ready', 'main_video': 'main.mp4', 'size': 200_000_000}
        with patch.object(CD2Client, 'prepare_main_video_for_mdc', return_value=ready) as prepare:
            MDCBridge().scan_and_auto_bridge()
            MDCBridge().scan_and_auto_bridge()
            self.assertEqual(prepare.call_count, 1)
            owner = get_publish_gate_state()['owner_code']
            self.assertIn(owner, {'tx0001', 'tx0002'})
            with db.get_db() as conn:
                statuses = dict(conn.execute('SELECT code,mdc_status FROM videos ORDER BY code'))
            self.assertEqual(list(statuses.values()).count('ready_for_mdc'), 1)
            self.assertEqual(list(statuses.values()).count('pending'), 1)

            waiting = next(code for code, status in statuses.items() if status == 'pending')
            with db.get_db() as conn:
                conn.execute("UPDATE videos SET mdc_status='success' WHERE code=?", (owner,))
                conn.execute(
                    "UPDATE mdc_publish_gate SET last_published_at=? WHERE id=1",
                    ((datetime.now() - timedelta(seconds=61)).isoformat(),),
                )
                conn.commit()
            self.assertTrue(release_publish_slot(owner))
            MDCBridge().scan_and_auto_bridge()
            self.assertEqual(prepare.call_count, 2)
            self.assertEqual(get_publish_gate_state()['owner_code'], waiting)

    def test_publish_gate_enforces_cooldown_after_callback_release(self):
        self.add_video('tx0001', 'pending')
        self.add_video('tx0002', 'pending')
        self.assertTrue(try_acquire_publish_slot('tx0001')['acquired'])
        self.assertTrue(mark_publish_started('tx0001'))
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET mdc_status='success' WHERE code='tx0001'")
            conn.commit()
        self.assertTrue(release_publish_slot('tx0001'))
        blocked = try_acquire_publish_slot('tx0002')
        self.assertFalse(blocked['acquired'])
        self.assertEqual(blocked['reason'], 'cooldown')
        with db.get_db() as conn:
            conn.execute(
                "UPDATE mdc_publish_gate SET last_published_at=? WHERE id=1",
                ((datetime.now() - timedelta(seconds=61)).isoformat(),),
            )
            conn.commit()
        self.assertTrue(try_acquire_publish_slot('tx0002')['acquired'])

    def test_blocked_gate_does_not_skip_the_rotating_candidate_batch(self):
        self.add_video('tx0001', 'pending')
        self.add_video('tx0002', 'pending')
        self.add_video('tx0003', 'ready_for_mdc')
        self.assertTrue(try_acquire_publish_slot('tx0003')['acquired'])
        mark_publish_started('tx0003')
        with patch.object(CD2Client, 'prepare_main_video_for_mdc') as prepare:
            MDCBridge().scan_and_auto_bridge()
            MDCBridge().scan_and_auto_bridge()
            prepare.assert_not_called()
        self.assertEqual(MDCBridge._last_checked_id, 0)

    def test_candidate_rotation_keeps_wraparound_order(self):
        for code in ('tx0001', 'tx0002', 'tx0003'):
            self.add_video(code, 'pending')
        with db.get_db() as conn:
            MDCBridge._last_checked_id = conn.execute("SELECT id FROM videos WHERE code='tx0002'").fetchone()[0]
        with patch.object(CD2Client, 'prepare_main_video_for_mdc', return_value={
            'success': False, 'status': 'waiting'
        }) as prepare:
            MDCBridge().scan_and_auto_bridge()
        self.assertEqual([call.args[1] for call in prepare.call_args_list], ['tx0003','tx0001','tx0002'])

    def test_bridge_only_handles_new_pending_and_waits_for_readback(self):
        self.add_video('txold', 'none')
        self.add_video('tx9999', 'pending')
        with patch.object(CD2Client, 'prepare_main_video_for_mdc', return_value={'success': False, 'status': 'waiting'}) as prepare:
            MDCBridge().scan_and_auto_bridge()
        prepare.assert_called_once()
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0], 'pending')
        with patch.object(CD2Client, 'prepare_main_video_for_mdc', return_value={
            'success': True, 'status': 'ready', 'main_video': '[tx9999] 测试片.mp4'
        }) as prepare:
            MDCBridge().scan_and_auto_bridge()
            MDCBridge().scan_and_auto_bridge()
        prepare.assert_called_once()
        with db.get_db() as conn:
            statuses = dict(conn.execute('SELECT code,mdc_status FROM videos'))
        self.assertEqual(statuses, {'txold': 'none', 'tx9999': 'ready_for_mdc'})

    def test_single_push_sets_pending_only_on_cd2_acceptance(self):
        self.add_video('tx9999', 'none')
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet='magnet:?xt=urn:btih:sample' WHERE code='tx9999'")
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'tester', 'CNMUSE_PASSWORD': 'long-private-test-password'}):
            client = TestClient(app)
            self.login(client)
            with patch.object(CD2Client, 'add_offline_task', return_value={
                'success': False, 'status': 'failed', 'error': 'CD2 rejected', 'dest_folder': self.root
            }):
                self.assertFalse(client.post('/api/videos/tx9999/push-download', json={}).json()['success'])
            with db.get_db() as conn:
                self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='tx9999'").fetchone()[0], 'none')
                # Simulate a stale state left by a previous completed attempt.
                conn.execute("UPDATE videos SET mdc_status='ready_for_mdc' WHERE code='tx9999'")
                conn.commit()
            with patch.object(CD2Client, 'add_offline_task', return_value={
                'success': True, 'status': 'success', 'dest_folder': self.root,
                'staging_folder': '/115open/媒体库/ni/tmp/CNMuse-Staging/艺人/[tx9999] 测试片'
            }):
                self.assertTrue(client.post('/api/videos/tx9999/push-download', json={}).json()['success'])
            client.close()
        with db.get_db() as conn:
            self.assertEqual(tuple(conn.execute("SELECT download_status,mdc_status FROM videos WHERE code='tx9999'").fetchone()),
                             ('success', 'pending'))


    def test_manual_organize_publishes_latest_staging_task(self):
        self.add_video('txstage', 'ready_for_mdc')
        staging = '/115open/媒体库/ni/tmp/CNMuse-Staging/艺人/[txstage] 测试片'
        target = '/115open/媒体库/ni/madouni/艺人/[txstage] 测试片'
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET actor_name='艺人' WHERE code='txstage'")
            video_id = conn.execute("SELECT id FROM videos WHERE code='txstage'").fetchone()[0]
            conn.execute(
                """INSERT INTO download_tasks
                   (video_id,video_code,video_title,actor_name,magnet,dest_folder,staging_folder,downloader,status)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (video_id, 'txstage', '测试片', '艺人', 'magnet:?stage', target, staging, 'cd2', 'success'),
            )
            conn.commit()
        ready = {
            'success': True, 'status': 'ready', 'main_video': '[txstage] 测试片.mp4',
            'size': 200_000_000, 'dest_folder': target,
        }
        with patch.object(CD2Client, 'publish_staged_video', return_value=ready) as publish,              patch.object(CD2Client, 'clean_and_organize_folder') as clean:
            result = execute_background_job('organize_video', {'code': 'txstage'})
        self.assertEqual(result, ready)
        publish.assert_called_once_with(staging, target, 'txstage', '测试片')
        clean.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT mdc_status FROM videos WHERE code='txstage'").fetchone()[0],
                'ready_for_mdc',
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='emby_refresh'").fetchone()[0],
                0,
            )

    def test_accepted_task_is_pending_without_overwriting_scrape_success(self):
        self.add_video('tx9999', 'none')
        self.add_video('txdone', 'success')
        with db.get_db() as conn:
            db.record_cd2_submission(conn, 'tx9999')
            db.record_cd2_submission(conn, 'txdone')
        with db.get_db() as conn:
            self.assertEqual(dict(conn.execute('SELECT code,mdc_status FROM videos')),
                             {'tx9999': 'pending', 'txdone': 'success'})
            db.record_cd2_submission(conn, 'txdone', reset_mdc=True)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='txdone'").fetchone()[0],
                             'pending')


if __name__ == '__main__':
    unittest.main()
