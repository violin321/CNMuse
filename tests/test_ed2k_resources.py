"""ED2K reaches the existing save, staging and duplicate-protection paths."""
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from app import database as db
from app.api import VideoMagnetUpdateModel, update_video_magnet, push_video_download
from app.cd2_client import CD2Client
from app.resource_replacement import replacement_context, replace_resource
from app import source_resources, supplemental_resources, source_review
from bs4 import BeautifulSoup


LINK = 'ed2k://|file|sample.mp4|123456789|' + 'a' * 32 + '|/'
MAGNET = 'magnet:?xt=urn:btih:' + 'B' * 40


class ED2KResourcesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'cd2_staging_folder': '/115/staging/{code}',
                            'cd2_dest_folder': '/115/library/{actor}',
                            'scheduler_enabled': 'true', 'mdcng_enabled': 'true',
                            'mdcng_auto_trigger': 'true'})
        with db.get_db() as conn:
            conn.execute("""INSERT INTO videos(code,title,detail_url,actor_name)
                VALUES('qa-ed2k','Test','https://example.test/qa-ed2k','Test')""")

    def tearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def test_manual_save_does_not_submit_or_queue(self):
        with patch.object(CD2Client, 'add_offline_task') as submit:
            saved = update_video_magnet('qa-ed2k', VideoMagnetUpdateModel(magnet=LINK))
        self.assertTrue(saved['success'])
        self.assertTrue(CD2Client.magnet_identity(saved['magnet']))
        submit.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 0)

    def test_same_content_is_shared_despite_name_case_size_padding_and_options(self):
        alternative = 'ED2K://|file|other%20name.mkv|0123456789|' + 'A' * 32 + '|h=ABC|/'
        self.assertTrue(CD2Client.magnet_identity(LINK))
        self.assertEqual(CD2Client.magnet_identity(LINK), CD2Client.magnet_identity(alternative))
        self.assertNotEqual(CD2Client.magnet_identity(LINK), CD2Client.magnet_identity(LINK.replace('123456789', '123456780')))
        self.assertNotEqual(CD2Client.magnet_identity(LINK), CD2Client.magnet_identity(MAGNET))

    def test_rpc_receives_ed2k_and_the_existing_staging_folder(self):
        remote = Mock()
        remote.AddOfflineFiles.return_value = SimpleNamespace(success=True, resultFilePaths=[])
        with patch.object(CD2Client, '_get_grpc_client', return_value=remote), \
             patch.object(CD2Client, 'ensure_folder_exists'), \
             patch.object(CD2Client, 'inject_movie_nfo') as nfo:
            result = CD2Client().add_offline_task(LINK, actor='Test', code='qa-ed2k', title='Test')
        self.assertTrue(result['success'], result)
        request = remote.AddOfflineFiles.call_args.args[0]
        self.assertTrue(request.urls.lower().startswith('ed2k://|file|'))
        self.assertEqual(request.toFolder, '/115/staging/qa-ed2k')
        self.assertNotIn('urn:btih:', request.urls)
        nfo.assert_not_called()

    def test_shared_ed2k_submission_is_blocked_before_rpc(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=? WHERE code='qa-ed2k'", (LINK,))
            conn.execute("""INSERT INTO download_tasks(video_code,magnet,status)
                VALUES('other',?,'success')""", (LINK.replace('sample.mp4', 'renamed.mkv'),))
        with patch.object(CD2Client, 'add_offline_task') as submit:
            result = push_video_download('qa-ed2k')
        submit.assert_not_called()
        self.assertEqual(result.status_code, 409)
        self.assertTrue(json.loads(result.body)['shared_resource'])

    def test_accepted_ed2k_rename_is_idempotent_and_keeps_original(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=?,download_status='success' WHERE code='qa-ed2k'", (LINK,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('qa-ed2k',?,'success')", (LINK,))
        result = update_video_magnet('qa-ed2k', VideoMagnetUpdateModel(magnet=LINK.replace('sample.mp4', 'renamed.mkv')))
        self.assertEqual(result['magnet'], LINK)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT magnet FROM videos WHERE code='qa-ed2k'").fetchone()[0], LINK)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 1)

    def test_same_video_renamed_ed2k_history_blocks_resubmission(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=? WHERE code='qa-ed2k'", (LINK,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('qa-ed2k',?,'success')", (LINK.replace('sample.mp4', 'renamed.mkv'),))
        with patch.object(CD2Client, 'add_offline_task') as submit:
            result = push_video_download('qa-ed2k')
        submit.assert_not_called()
        self.assertEqual(result.status_code, 409)
        self.assertEqual(json.loads(result.body)['transfer_outcome'], 'local_protected')

    def test_source_discovery_dedupes_ed2k_renames_and_preserves_magnet(self):
        renamed = LINK.replace('sample.mp4', '测试 影片.mkv')
        soup = BeautifulSoup(f'<div class="entry-content"><a href="{LINK}">one</a><a href="{renamed}">two</a><a href="{MAGNET}">three</a></div>', 'html.parser')
        links = source_resources.extract_source_links(soup)
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0]['magnet'], LINK)

    def test_source_resources_submit_ed2k_and_magnet_once_to_separate_folders(self):
        with db.get_db() as conn:
            video_id = conn.execute("SELECT id FROM videos WHERE code='qa-ed2k'").fetchone()[0]
            source_resources.sync_source_links(conn, video_id, [LINK, MAGNET])
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}) as submit:
            result = source_resources.submit_resources('qa-ed2k')
            again = source_resources.submit_resources('qa-ed2k')
        self.assertEqual(result['submitted_count'], 2)
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(again['submitted_count'], 0)
        self.assertTrue(submit.call_args_list[0].kwargs['magnet'].startswith('ed2k://'))
        self.assertEqual(len({call.kwargs['staging_override'] for call in submit.call_args_list}), 2)

    def test_supplement_ed2k_keeps_published_video_and_tasks(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=?,download_status='success',mdc_status='success',in_emby=1 WHERE code='qa-ed2k'", (MAGNET,))
            video_id = conn.execute("SELECT id FROM videos WHERE code='qa-ed2k'").fetchone()[0]
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('qa-ed2k',?,'success')", (MAGNET,))
            source_resources.sync_source_links(conn, video_id, [MAGNET, LINK])
            source_review.record_observation(conn, 'qa-ed2k', [MAGNET, LINK])
            original_video = tuple(conn.execute("SELECT * FROM videos WHERE code='qa-ed2k'").fetchone())
            original_tasks = [tuple(row) for row in conn.execute('SELECT * FROM download_tasks')]
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}) as submit:
            result = supplemental_resources.submit('qa-ed2k')
        self.assertEqual(result['submitted_count'], 1)
        self.assertTrue(submit.call_args.kwargs['magnet'].startswith('ed2k://'))
        with db.get_db() as conn:
            self.assertEqual(original_video, tuple(conn.execute("SELECT * FROM videos WHERE code='qa-ed2k'").fetchone()))
            self.assertEqual(original_tasks, [tuple(row) for row in conn.execute('SELECT * FROM download_tasks')])

    def test_replacement_keeps_history_and_uses_a_new_directory(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=?,download_status='success',mdc_status='collection_review' WHERE code='qa-ed2k'", (MAGNET,))
            conn.execute("""INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder)
                VALUES('qa-ed2k',?,'success','/115/staging/qa-ed2k','/115/library/Test')""", (MAGNET,))
            db.sync_collection_candidates(conn, 'qa-ed2k', [{'path': 'main.mp4', 'size': 123}])
        revision = replacement_context('qa-ed2k')['revision']
        with patch.object(CD2Client, 'add_offline_task') as submit:
            result = replace_resource('qa-ed2k', magnet=LINK, revision=revision, confirmed=True)
        submit.assert_not_called()
        self.assertTrue(result['queued'])
        with db.get_db() as conn:
            video = conn.execute("SELECT * FROM videos WHERE code='qa-ed2k'").fetchone()
            self.assertIn('--resource-', video['resource_staging_folder'])
            self.assertEqual(conn.execute('SELECT status FROM download_tasks').fetchone()[0], 'superseded')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM retained_resource_candidates').fetchone()[0], 1)

    def test_malformed_or_multiple_links_are_rejected_before_remote_access(self):
        bad = [LINK.replace('a' * 32, 'bad'), LINK.replace('123456789', '-1'),
               LINK.replace('123456789', '0'), LINK.replace('file|', 'server|'),
               LINK + '\n' + LINK, LINK + LINK, LINK.replace('sample.mp4', 'bad\x00.mp4')]
        for value in bad:
            with self.subTest(value=value), patch.object(CD2Client, '_get_grpc_client') as remote:
                with self.assertRaises(HTTPException) as raised:
                    update_video_magnet('qa-ed2k', VideoMagnetUpdateModel(magnet=value))
                self.assertEqual(raised.exception.status_code, 422)
                result = CD2Client().add_offline_task(value, actor='Test', code='qa-ed2k')
                self.assertFalse(result['success'])
                remote.assert_not_called()

    def test_unicode_filename_and_spaces_are_saved_as_one_link(self):
        saved = update_video_magnet('qa-ed2k', VideoMagnetUpdateModel(magnet=LINK.replace('sample.mp4', '测试 影片.mp4')))
        self.assertTrue(saved['success'])
        self.assertEqual(CD2Client.magnet_identity(saved['magnet']), CD2Client.magnet_identity(LINK))

    def test_an_accepted_resource_cannot_be_replaced_by_manual_save(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=?,download_status='success' WHERE code='qa-ed2k'", (MAGNET,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('qa-ed2k',?,'success')", (MAGNET,))
        with self.assertRaises(HTTPException) as raised:
            update_video_magnet('qa-ed2k', VideoMagnetUpdateModel(magnet=LINK))
        self.assertEqual(raised.exception.status_code, 409)
