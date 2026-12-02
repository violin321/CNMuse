"""Candidate GET endpoints read saved manifests; only POST refresh probes CD2."""
import os
import tempfile
import unittest
from unittest.mock import patch

from app import api
from app import database as db
from app.cd2_client import CD2Client


class CollectionReviewReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'review.db')
        db.init_db()
        db.update_settings({'cd2_collection_folder': '/115/collections/{code}'})
        with db.get_db() as conn:
            self.video_id = conn.execute("""INSERT INTO videos
                (code,title,detail_url,magnet,download_status,mdc_status)
                VALUES('review1','测试','https://example.test/review1','magnet:?xt=urn:btih:one','success','collection_review')""").lastrowid
            self.task_id = conn.execute("""INSERT INTO download_tasks
                (video_id,video_code,magnet,status,staging_folder,dest_folder)
                VALUES(?,'review1','magnet:?xt=urn:btih:one','success','/115/staging/review1','/115/library/review1')""", (self.video_id,)).lastrowid
            db.sync_collection_candidates(conn, 'review1', [{'path':'saved.mp4','name':'saved.mp4','size':20}])
        self.live = {'success':True,'status':'ready','candidate_count':1,'duplicate_candidates':2,
                     'candidates':[{'path':'new.mp4','name':'new.mp4','size':30}]}

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def saved_rows(self):
        with db.get_db() as conn:
            return [tuple(row) for row in conn.execute('SELECT * FROM collection_candidates ORDER BY id')]

    def test_get_review_reads_saved_candidates_without_scan_or_write(self):
        before = self.saved_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live) as scan:
            data = api.get_collection_review('review1')
        scan.assert_not_called()
        self.assertEqual(before, self.saved_rows())
        self.assertEqual([item['path'] for item in data['candidates']], ['saved.mp4'])
        self.assertTrue(data['needs_refresh'])
        self.assertFalse(data['resources_ready'])

    def test_get_leftovers_reads_saved_candidates_without_scan_or_write(self):
        before = self.saved_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live) as scan:
            data = api.get_collection_leftovers('review1')
        scan.assert_not_called()
        self.assertEqual(before, self.saved_rows())
        self.assertEqual([item['candidate_path'] for item in data['candidates']], ['saved.mp4'])

    def test_post_refresh_saves_exact_review_snapshot_and_get_reuses_it(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live) as scan:
            refreshed = api.refresh_collection_review('review1')
        scan.assert_called_once_with('/115/staging/review1')
        self.assertFalse(refreshed['needs_refresh'])
        self.assertEqual(refreshed['duplicate_candidates'], 2)
        before = self.saved_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET scanned')):
            saved = api.get_collection_review('review1')
        self.assertEqual(before, self.saved_rows())
        self.assertEqual(saved, refreshed)
        self.assertEqual([item['path'] for item in saved['candidates']], ['new.mp4'])

    def test_get_marks_snapshot_stale_when_task_or_source_revision_changes(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            api.refresh_collection_review('review1')
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/new-generation' WHERE id=?", (self.task_id,))
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET scanned')):
            data = api.get_collection_review('review1')
        self.assertTrue(data['needs_refresh'])
        self.assertFalse(data['resources_ready'])
        self.assertEqual(data['candidates'], [])

    def test_get_marks_snapshot_stale_when_primary_pointer_changes(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            api.refresh_collection_review('review1')
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet='magnet:?xt=urn:btih:new' WHERE code='review1'")
        data = api.get_collection_review('review1')
        self.assertTrue(data['needs_refresh'])
        self.assertEqual(data['candidates'], [])

    def test_get_snapshot_reflects_later_saved_decisions_without_rescanning(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            api.refresh_collection_review('review1')
        with db.get_db() as conn:
            conn.execute("UPDATE collection_candidates SET state='assigned_pending',assigned_code='target' WHERE candidate_path='new.mp4'")
        before = self.saved_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET scanned')):
            data = api.get_collection_review('review1')
        self.assertEqual(data['candidates'][0]['review_state'], 'assigned_pending')
        self.assertEqual(before, self.saved_rows())

    def test_refresh_rejects_generation_change_during_remote_scan(self):
        def changed(_folder):
            with db.get_db() as conn:
                conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/changed' WHERE id=?", (self.task_id,))
            return self.live
        before = self.saved_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=changed):
            with self.assertRaises(api.HTTPException) as blocked:
                api.refresh_collection_review('review1')
        self.assertEqual(blocked.exception.status_code, 409)
        self.assertEqual(before, self.saved_rows())

    def test_post_refresh_leftovers_probes_then_keeps_saved_assignment(self):
        with db.get_db() as conn:
            conn.execute("UPDATE collection_candidates SET state='assigned_pending',assigned_code='target' WHERE video_code='review1'")
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live) as scan:
            data = api.refresh_collection_leftovers('review1')
        scan.assert_called_once_with('/115/staging/review1')
        self.assertEqual(data['pending_count'], 2)
        self.assertEqual(data['candidates'][0]['assigned_code'], 'target')
        self.assertEqual(data['candidates'][1]['candidate_path'], 'new.mp4')


if __name__ == '__main__':
    unittest.main()
