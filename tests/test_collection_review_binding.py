"""Approval and execution must belong to the exact candidates the user saw."""
import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from app import api
from app import database as db
from app.cd2_client import CD2Client
from app.jobs import execute_background_job
from tests import test_collection_review_reads as read_tests


class CollectionReviewBindingTests(unittest.TestCase):
    setUp = read_tests.CollectionReviewReadTests.setUp
    tearDown = read_tests.CollectionReviewReadTests.tearDown

    def refresh(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            return api.refresh_collection_review('review1')

    def test_resolve_rejects_same_task_with_changed_folder_for_every_action(self):
        self.live['candidates'].append({'path':'part2.mp4','name':'part2.mp4','size':31})
        self.live['candidate_count'] = 2
        shown = self.refresh()
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/new-generation' WHERE id=?", (self.task_id,))
        for action in ('single', 'multipart', 'collection'):
            with self.subTest(action=action):
                payload = api.CollectionReviewResolveModel(action=action, candidate_path='new.mp4',
                    candidate_paths=['new.mp4','part2.mp4'], review_revision=shown.get('review_revision','missing'))
                with self.assertRaises(HTTPException) as blocked:
                    api.resolve_collection_review('review1', payload)
                self.assertEqual(blocked.exception.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 0)

    def test_review_revision_is_required(self):
        with self.assertRaises(ValidationError):
            api.CollectionReviewResolveModel(action='single', candidate_path='new.mp4')

    def test_preview_rejects_missing_or_old_revision_before_requesting_media_url(self):
        shown = self.refresh()
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/new-generation' WHERE id=?", (self.task_id,))
        for revision in (None, shown['review_revision']):
            with self.subTest(revision=bool(revision)), patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live) as scan, \
                 patch.object(CD2Client, 'get_file_preview_url', return_value='https://example.test/new-file') as media:
                with self.assertRaises(HTTPException) as blocked:
                    api.preview_collection_candidate('review1', 'new.mp4', review_revision=revision)
                self.assertEqual(blocked.exception.status_code, 409)
                scan.assert_not_called(); media.assert_not_called()

    def test_preview_rechecks_binding_after_remote_existence_check(self):
        shown = self.refresh()
        def changed(_folder):
            with db.get_db() as conn:
                conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/new-generation' WHERE id=?", (self.task_id,))
            return self.live
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=changed), \
             patch.object(CD2Client, 'get_file_preview_url') as media:
            with self.assertRaises(HTTPException) as blocked:
                api.preview_collection_candidate('review1', 'new.mp4', review_revision=shown['review_revision'])
        self.assertEqual(blocked.exception.status_code, 409)
        media.assert_not_called()

    def test_preview_uses_only_the_visible_snapshot_candidate_and_directory(self):
        shown = self.refresh()
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live) as scan, \
             patch.object(CD2Client, 'get_file_preview_url', return_value='https://example.test/current-file') as media:
            response = api.preview_collection_candidate('review1', 'new.mp4', review_revision=shown['review_revision'])
        self.assertEqual(response.status_code, 307)
        scan.assert_called_once_with('/115/staging/review1')
        media.assert_called_once_with('/115/staging/review1/new.mp4')

    def test_another_refresh_invalidates_the_previous_visible_snapshot(self):
        shown = self.refresh()
        self.live['candidates'][0]['size'] = 70
        refreshed = self.refresh()
        self.assertNotEqual(shown.get('review_revision'), refreshed.get('review_revision'))
        with self.assertRaises(HTTPException) as blocked:
            api.resolve_collection_review('review1', api.CollectionReviewResolveModel(
                action='single', candidate_path='new.mp4', review_revision=shown['review_revision']))
        self.assertEqual(blocked.exception.status_code, 409)

    def test_worker_rejects_same_task_directory_change_before_remote_write(self):
        shown = self.refresh()
        queued = api.resolve_collection_review('review1', api.CollectionReviewResolveModel(
            action='single', candidate_path='new.mp4', review_revision=shown.get('review_revision','missing')))
        with db.get_db() as conn:
            payload = json.loads(conn.execute('SELECT payload FROM background_jobs WHERE id=?', (queued['job_id'],)).fetchone()[0])
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/new-generation' WHERE id=?", (self.task_id,))
        with patch.object(CD2Client, 'publish_staged_video') as publish:
            with self.assertRaises(ValueError):
                execute_background_job('resolve_collection_main_video', payload)
        publish.assert_not_called()

    def test_parts_and_archive_workers_reject_changed_directory(self):
        self.live['candidates'].append({'path':'part2.mp4','name':'part2.mp4','size':31})
        self.live['candidate_count'] = 2
        for action, kind in [('multipart','resolve_collection_parts'), ('collection','archive_detected_collection')]:
            with self.subTest(action=action):
                shown = self.refresh()
                queued = api.resolve_collection_review('review1', api.CollectionReviewResolveModel(
                    action=action, candidate_paths=['new.mp4','part2.mp4'], review_revision=shown['review_revision']))
                with db.get_db() as conn:
                    payload = json.loads(conn.execute('SELECT payload FROM background_jobs WHERE id=?', (queued['job_id'],)).fetchone()[0])
                    conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/new-generation' WHERE id=?", (self.task_id,))
                self.assertEqual(db.claim_background_job()['id'], queued['job_id'])
                with patch.object(CD2Client, 'publish_staged_parts') as parts, patch.object(CD2Client, 'archive_existing_collection') as archive:
                    with self.assertRaises(ValueError):
                        execute_background_job(kind, payload)
                    parts.assert_not_called(); archive.assert_not_called()
                with db.get_db() as conn:
                    conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/review1' WHERE id=?", (self.task_id,))
                db.finish_background_job(queued['job_id'], False, error='old approval rejected')

    def test_direct_archive_endpoint_rejects_an_old_visible_snapshot(self):
        shown = self.refresh()
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/new-generation' WHERE id=?", (self.task_id,))
        with self.assertRaises(HTTPException) as blocked:
            api.archive_detected_collection('review1', api.CollectionReviewArchiveModel(review_revision=shown['review_revision']))
        self.assertEqual(blocked.exception.status_code, 409)

    def test_refresh_context_and_inputs_share_one_consistent_read(self):
        original = api._collection_review_context
        changed = False
        def context(code, conn=None):
            nonlocal changed
            result = original(code, conn)
            if conn is not None and not changed:
                changed = True
                with db.get_db() as other:
                    other.execute("UPDATE download_tasks SET staging_folder='/115/staging/racing-generation' WHERE id=?", (self.task_id,))
            return result
        with patch.object(api, '_collection_review_context', side_effect=context), \
             patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.live):
            with self.assertRaises(HTTPException) as blocked:
                api.refresh_collection_review('review1')
        self.assertEqual(blocked.exception.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM collection_review_snapshots').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM collection_candidates').fetchone()[0], 1)

    def test_shared_queue_connection_does_not_commit_a_rejected_approval(self):
        with self.assertRaises(RuntimeError):
            with db.get_db() as conn:
                conn.execute('BEGIN IMMEDIATE')
                db.enqueue_background_job('test_approval', {'code':'review1'}, conn=conn)
                raise RuntimeError('approval transaction rejected')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 0)

    def test_refresh_waits_for_active_approval_but_get_keeps_the_saved_snapshot(self):
        shown = self.refresh()
        api.resolve_collection_review('review1', api.CollectionReviewResolveModel(
            action='single', candidate_path='new.mp4', review_revision=shown['review_revision']))
        with patch.object(CD2Client, 'inspect_main_video_candidates') as scan:
            with self.assertRaises(HTTPException) as blocked:
                api.refresh_collection_review('review1')
            self.assertEqual(blocked.exception.status_code, 409)
            saved = api.get_collection_review('review1')
        scan.assert_not_called()
        self.assertEqual(saved['review_revision'], shown['review_revision'])

    def test_unrelated_background_work_does_not_block_refresh(self):
        db.enqueue_background_job('resolve_collection_parts', {'code':'another'})
        db.enqueue_background_job('sync_actor', {'code':'review1'})
        shown = self.refresh()
        self.assertFalse(shown['needs_refresh'])

    def test_approval_queued_during_remote_scan_prevents_snapshot_replacement(self):
        def concurrent(_folder):
            db.enqueue_background_job('resolve_collection_main_video', {'code':'review1'})
            return self.live
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=concurrent):
            with self.assertRaises(HTTPException) as blocked:
                api.refresh_collection_review('review1')
        self.assertEqual(blocked.exception.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM collection_review_snapshots').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM collection_candidates').fetchone()[0], 1)

    def test_same_approval_dedupes_and_conflicting_action_is_rejected(self):
        self.live['candidates'].append({'path':'part2.mp4','name':'part2.mp4','size':31})
        self.live['candidate_count'] = 2
        shown = self.refresh()
        payload = api.CollectionReviewResolveModel(action='single', candidate_path='new.mp4', review_revision=shown['review_revision'])
        first = api.resolve_collection_review('review1', payload)
        second = api.resolve_collection_review('review1', payload)
        self.assertTrue(second['duplicate'])
        self.assertEqual(second['job_id'], first['job_id'])
        with self.assertRaises(HTTPException) as blocked:
            api.resolve_collection_review('review1', api.CollectionReviewResolveModel(action='multipart',
                candidate_paths=['new.mp4','part2.mp4'], review_revision=shown['review_revision']))
        self.assertEqual(blocked.exception.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 1)

    def test_legacy_worker_payload_without_snapshot_is_never_reinterpreted(self):
        for kind, extra in [('resolve_collection_main_video', {'candidate_path':'new.mp4'}),
                            ('resolve_collection_parts', {'candidate_paths':['new.mp4','part2.mp4']}),
                            ('archive_detected_collection', {})]:
            with self.subTest(kind=kind), patch.object(CD2Client, 'publish_staged_video') as single, \
                 patch.object(CD2Client, 'publish_staged_parts') as parts, \
                 patch.object(CD2Client, 'archive_existing_collection') as archive:
                with self.assertRaises(ValueError):
                    execute_background_job(kind, {'code':'review1', 'expected_task_id':self.task_id, **extra})
                single.assert_not_called(); parts.assert_not_called(); archive.assert_not_called()


if __name__ == '__main__':
    unittest.main()
