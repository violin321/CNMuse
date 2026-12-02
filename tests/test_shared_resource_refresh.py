"""Explicit leftover scans must preserve publication and saved decisions."""
import os
import json
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import database as db
from app.api import get_shared_resource, refresh_collection_leftovers
from app.cd2_client import CD2Client


MAGNET = 'magnet:?xt=urn:btih:' + 'A' * 40
OTHER = 'magnet:?xt=urn:btih:' + 'B' * 40


class SharedResourceRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'refresh.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,
                download_status,mdc_status,in_emby)
                VALUES('source','source','https://example.test/source',?,'success','ready_for_mdc',1)""", (MAGNET,))
            conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,
                download_status,mdc_status,in_emby)
                VALUES('target','target','https://example.test/target',?,'failed','none',0)""", (MAGNET,))
            self.task_id = conn.execute("""INSERT INTO download_tasks
                (video_code,magnet,status,staging_folder,dest_folder)
                VALUES('source',?,'success','/115/staging/source','/115/library/source')""", (MAGNET,)).lastrowid
        self.live = {'success':True, 'status':'ready', 'candidate_count':1,
                     'duplicate_candidates':0, 'candidates':[
                         {'path':'leftover.mp4', 'name':'leftover.mp4', 'size':200_000_000}]}

    def tearDown(self):
        db.DB_PATH = self.original
        self.tmp.cleanup()

    def rows(self, table):
        with db.get_db() as conn:
            return [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]

    def test_empty_scan_is_completed_for_already_imported_source_without_main_mutations(self):
        before = {table:self.rows(table) for table in ('videos','download_tasks','background_jobs')}
        live = {**self.live, 'candidate_count':0, 'candidates':[]}
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=live) as scan:
            result = refresh_collection_leftovers('source')
        scan.assert_called_once_with('/115/staging/source')
        self.assertTrue(result['scan_completed'])
        self.assertEqual(result['scanned_candidate_count'], 0)
        self.assertEqual(result['scanned_candidate_paths'], [])
        self.assertEqual(result['pending_count'], 0)
        self.assertEqual(before, {table:self.rows(table) for table in before})

    def test_explicit_scan_makes_new_candidate_visible_to_shared_target(self):
        self.assertEqual(get_shared_resource('target')['candidates'], [])
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            result = refresh_collection_leftovers('source')
        self.assertTrue(result['scan_completed'])
        self.assertEqual(result['scanned_candidate_count'], 1)
        self.assertEqual(result['scanned_candidate_paths'], ['leftover.mp4'])
        shared = get_shared_resource('target')
        self.assertEqual(len(shared['candidates']), 1)
        self.assertTrue(shared['candidates'][0]['eligible'])

    def test_physical_candidates_do_not_reset_processed_decisions(self):
        with db.get_db() as conn:
            db.sync_collection_candidates(conn, 'source', self.live['candidates'])
            conn.execute("UPDATE collection_candidates SET state='published_main',assigned_code='source' WHERE video_code='source'")
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            result = refresh_collection_leftovers('source')
        self.assertTrue(result['scan_completed'])
        self.assertEqual(result['scanned_candidate_count'], 1)
        self.assertEqual(result['pending_count'], 0)
        with db.get_db() as conn:
            row = conn.execute('SELECT state,assigned_code FROM collection_candidates').fetchone()
        self.assertEqual(tuple(row), ('published_main', 'source'))

    def test_missing_staging_is_unavailable_and_does_not_scan(self):
        with db.get_db() as conn:
            conn.execute('UPDATE download_tasks SET staging_folder=NULL WHERE id=?', (self.task_id,))
        with patch.object(CD2Client, 'inspect_main_video_candidates') as scan:
            result = refresh_collection_leftovers('source')
        scan.assert_not_called()
        self.assertFalse(result['scan_completed'])
        self.assertIsNone(result['scanned_candidate_count'])
        self.assertIsNone(result['scanned_candidate_paths'])
        self.assertTrue(result['warning'])

    def test_scan_failure_preserves_saved_candidates_and_reports_unavailable(self):
        with db.get_db() as conn:
            db.sync_collection_candidates(conn, 'source', self.live['candidates'])
        before = self.rows('collection_candidates')
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value={
                'success':False, 'status':'waiting', 'message':'暂存目录尚不存在或离线下载尚未落盘'}):
            result = refresh_collection_leftovers('source')
        self.assertFalse(result['scan_completed'])
        self.assertIsNone(result['scanned_candidate_count'])
        self.assertIsNone(result['scanned_candidate_paths'])
        self.assertEqual(result['pending_count'], 1)
        self.assertTrue(result['warning'])
        self.assertEqual(before, self.rows('collection_candidates'))

    def test_scan_failure_without_message_still_reports_unavailable(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value={'success':False}):
            result = refresh_collection_leftovers('source')
        self.assertFalse(result['scan_completed'])
        self.assertIsNone(result['scanned_candidate_count'])
        self.assertIsNone(result['scanned_candidate_paths'])
        self.assertTrue(result['warning'])

    def test_worker_and_bridge_locks_reject_before_scan(self):
        from app.jobs import _PROCESS_LOCK
        from app.scheduler import _bridge_lock
        for lock in (_PROCESS_LOCK, _bridge_lock):
            with self.subTest(lock=repr(lock)):
                lock.acquire()
                try:
                    with patch.object(CD2Client, 'inspect_main_video_candidates') as scan:
                        with self.assertRaises(HTTPException) as blocked:
                            refresh_collection_leftovers('source')
                    self.assertEqual(blocked.exception.status_code, 409)
                    scan.assert_not_called()
                finally:
                    lock.release()

    def test_source_publish_gate_rejects_before_scan(self):
        with db.get_db() as conn:
            conn.execute("""INSERT INTO mdc_publish_gate(id,owner_code) VALUES(1,'source')
                ON CONFLICT(id) DO UPDATE SET owner_code='source'""")
        with patch.object(CD2Client, 'inspect_main_video_candidates') as scan:
            with self.assertRaises(HTTPException) as blocked:
                refresh_collection_leftovers('source')
        self.assertEqual(blocked.exception.status_code, 409)
        scan.assert_not_called()

    def test_source_publish_queue_rejects_before_scan(self):
        with db.get_db() as conn:
            db.enqueue_background_job('publish_assigned_collection_main',
                {'source_code':'source', 'target_code':'target'}, conn=conn)
        with patch.object(CD2Client, 'inspect_main_video_candidates') as scan:
            with self.assertRaises(HTTPException) as blocked:
                refresh_collection_leftovers('source')
        self.assertEqual(blocked.exception.status_code, 409)
        scan.assert_not_called()

    def test_source_identity_change_during_scan_rejects_without_storing_manifest(self):
        def changed(_folder):
            with db.get_db() as conn:
                conn.execute("UPDATE videos SET magnet=? WHERE code='source'", (OTHER,))
            return self.live
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=changed):
            with self.assertRaises(HTTPException) as blocked:
                refresh_collection_leftovers('source')
        self.assertEqual(blocked.exception.status_code, 409)
        self.assertEqual(self.rows('collection_candidates'), [])

    def set_same_title(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET title=' 同一标题 ',actor_name=' 同一演员 ',media_type='movie' WHERE code='source'")
            conn.execute("UPDATE videos SET title='同一标题',actor_name='同一演员',media_type='movie' WHERE code='target'")

    def test_same_title_hint_reports_only_factual_imported_current_record(self):
        self.set_same_title()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET must not scan')):
            result = get_shared_resource('target')
        self.assertEqual(result['same_title_in_library'], ['source'])
        self.assertTrue(next(row for row in result['related_videos'] if row['code']=='source')['in_emby'])
        self.assertEqual(result['candidates'], [])

    def test_same_title_hint_requires_nonblank_exact_title_actor_and_movie(self):
        for field, value in [('title','另一标题'), ('actor_name','另一演员'),
                             ('actor_name',''), ('title',''), ('media_type','collection')]:
            with self.subTest(field=field, value=value):
                self.set_same_title()
                with db.get_db() as conn:
                    conn.execute(f'UPDATE videos SET {field}=? WHERE code=?', (value, 'source'))
                self.assertEqual(get_shared_resource('target')['same_title_in_library'], [])

    def test_same_title_hint_excludes_not_imported_source_and_current_record(self):
        self.set_same_title()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET in_emby=0 WHERE code='source'")
            conn.execute("UPDATE videos SET in_emby=1 WHERE code='target'")
        self.assertEqual(get_shared_resource('target')['same_title_in_library'], [])

    def test_same_title_hint_excludes_retained_old_generation(self):
        self.set_same_title()
        self.retain_source()
        result = get_shared_resource('target')
        self.assertTrue(any(row.get('resource_id') for row in result['related_videos']))
        self.assertEqual(result['same_title_in_library'], [])

    def retain_source(self):
        with db.get_db() as conn:
            video = dict(conn.execute("SELECT * FROM videos WHERE code='source'").fetchone())
            task = dict(conn.execute('SELECT * FROM download_tasks WHERE id=?', (self.task_id,)).fetchone())
            conn.execute("UPDATE videos SET magnet=? WHERE code='source'", (OTHER,))
            conn.execute("UPDATE download_tasks SET status='superseded' WHERE id=?", (self.task_id,))
            return conn.execute("""INSERT INTO video_resource_replacements
                (video_code,old_magnet,new_magnet,expected_revision,old_snapshot,new_staging_folder,created_at)
                VALUES('source',?,?,'test-revision',?,'/115/staging/new-source','2026-10-20')""",
                (MAGNET, OTHER, json.dumps({'video':video, 'tasks':[task]}))).lastrowid

    def test_retained_source_queued_publication_rejects_before_scan(self):
        resource_id = self.retain_source()
        with db.get_db() as conn:
            db.enqueue_background_job('publish_assigned_collection_main',
                {'source_code':'source', 'resource_id':resource_id, 'target_code':'target'}, conn=conn)
        with patch.object(CD2Client, 'inspect_main_video_candidates') as scan:
            with self.assertRaises(HTTPException) as blocked:
                refresh_collection_leftovers('source', resource_id)
        self.assertEqual(blocked.exception.status_code, 409)
        scan.assert_not_called()

    def test_scan_paths_distinguish_missing_cached_candidates_without_erasing_them(self):
        with db.get_db() as conn:
            db.sync_collection_candidates(conn, 'source', [*self.live['candidates'],
                {'path':'missing.mp4', 'name':'missing.mp4', 'size':300_000_000}])
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            result = refresh_collection_leftovers('source')
        self.assertTrue(result['scan_completed'])
        self.assertEqual(result['scanned_candidate_count'], 1)
        self.assertEqual(result['scanned_candidate_paths'], ['leftover.mp4'])
        self.assertEqual(result['pending_count'], 2)
        self.assertEqual([item['candidate_path'] for item in result['candidates']], ['leftover.mp4', 'missing.mp4'])

    def test_retained_scan_is_independent_of_corrected_current_queued_resource(self):
        resource_id = self.retain_source()
        with db.get_db() as conn:
            conn.execute("""INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder)
                VALUES('source',?,'pending','/115/staging/new-source','/115/library/source')""", (OTHER,))
            db.enqueue_background_job('push_video', {'code':'source'}, conn=conn)
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live) as scan:
            result = refresh_collection_leftovers('source', resource_id)
        scan.assert_called_once_with('/115/staging/source')
        self.assertTrue(result['scan_completed'])
        self.assertEqual(result['scanned_candidate_paths'], ['leftover.mp4'])
        self.assertEqual(result['resource_id'], resource_id)

    def test_scan_paths_are_canonical_and_unique_without_changing_physical_count(self):
        duplicate = {**self.live, 'candidates':self.live['candidates'] * 2, 'candidate_count':2}
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=duplicate):
            result = refresh_collection_leftovers('source')
        self.assertEqual(result['scanned_candidate_count'], 2)
        self.assertEqual(result['scanned_candidate_paths'], ['leftover.mp4'])


if __name__ == '__main__':
    unittest.main()
