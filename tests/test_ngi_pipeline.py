"""Durability and real-output seams for native URL publications; no network."""
from datetime import datetime, timedelta
import json
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app import database as db
from app import ngi_pipeline as native


class NativePipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.previous_db = db.DB_PATH
        db.DB_PATH = str(self.root / 'test.db')
        self.addCleanup(setattr, db, 'DB_PATH', self.previous_db)
        db.init_db()
        self.source = '/CloudNAS/CloudDrive/staging/Actor/[tx4] title/[tx4] title.mp4'
        self.stage = '/115open/staging/Actor/[tx4] title'
        self.env = patch.dict(os.environ, {
            'CNMUSE_NGI_ENABLED': 'true', 'CNMUSE_NGI_DRIVE_PREFIX': '/CloudNAS/CloudDrive',
            'CNMUSE_NGI_CD2_PREFIX': '/115open',
            'CNMUSE_NGI_SOURCE_PREFIX': '/CloudNAS/CloudDrive/staging',
            'CNMUSE_NGI_METADATA_PREFIX': '/metadata',
            'CNMUSE_MDC_NFO_ROOT': str(self.root / 'output'),
            'CNMUSE_PUBLICATION_OUTPUT_ROOT': str(self.root / 'output'),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        (self.root / 'output/Actor/TX4').mkdir(parents=True)
        self.plan = {'source': self.source, 'video': '/CloudNAS/CloudDrive/output/Actor/TX4/TX4.mp4',
                     'nfo': '/metadata/Actor/TX4/TX4.nfo', 'mode': 2,
                     'automatic_metadata': {'receipt_id': 'receipt-1', 'sha256': 'a' * 64}}
        self.prepared = {'plan': self.plan, 'metadata': {'data': {'review': {'presentation': {
            'metadata': {'studio': 'Studio', 'release': '2022-06-29', 'actors': ['Actor']}}}}}}
        self.job = dict(self.plan, id='job-1', status='succeeded', operation_id='operation-1')
        self.job['result'] = dict(self.plan, assets=[])
        self.client, self.cd2 = Mock(), Mock()
        self.client.short_file_attributes.return_value = {'parser_category': 'cn', 'has_subtitle': False, 'part': '', 'mosaic': 'uncensored'}
        self.client.prepare_plan.return_value = self.prepared
        self.client.enqueue.return_value = dict(self.job, status='queued')
        self.client.get_job.return_value = self.job
        self.client.find_job.return_value = self.job
        with db.get_db() as conn:
            native.init_schema(conn)
            conn.execute("INSERT INTO videos(id,code,title,detail_url,magnet,download_status,mdc_status) VALUES(1,'tx4','title','https://madouqu.com/video/tx4/','magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','success','ready_for_mdc')")
            conn.execute("INSERT INTO download_tasks(id,video_code,magnet,staging_folder,status) VALUES(10,'tx4','magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',?,'success')", (self.stage,))
            v = conn.execute('SELECT * FROM videos WHERE id=1').fetchone()
            t = conn.execute('SELECT * FROM download_tasks WHERE id=10').fetchone()
            snap = native._snapshot(v, t, self.source, 123456789)
            now = datetime.now().isoformat()
            conn.execute("INSERT INTO ngi_publications(id,video_id,task_id,code,source,size,snapshot,state,prepared,created_at,updated_at) VALUES(1,1,10,'tx4',?,123456789,?,'submitting',?,?,?)", (self.source, json.dumps(snap), json.dumps(self.prepared), now, now))

    def row(self):
        with db.get_db() as conn:
            return dict(conn.execute('SELECT * FROM ngi_publications WHERE id=1').fetchone())

    def test_existing_stream_line_endings_preserve_exact_target_and_bytes(self):
        path = self.root / 'output/Actor/TX4/TX4.strm'
        target = self.plan['video'].encode()
        for raw in (target, target + b'\n', target + b'\r\n',
                    b'\xef\xbb\xbf' + target, b'\xef\xbb\xbf' + target + b'\r\n'):
            with self.subTest(raw=raw):
                with db.get_db() as conn:
                    conn.execute("UPDATE ngi_publications SET state='queued' WHERE id=1")
                    conn.execute("UPDATE videos SET mdc_status='ready_for_mdc' WHERE id=1")
                path.write_bytes(raw)
                with patch.object(native, 'verify_outputs', return_value={'verified': True}):
                    native.reconcile(self.client, self.cd2)
                self.assertEqual(self.row()['state'], 'verified')
                self.assertEqual(path.read_bytes(), raw)
                evidence = json.loads(self.row()['evidence'])
                self.assertEqual(evidence['strm_sha256'], hashlib.sha256(raw).hexdigest())
        self.client.enqueue.assert_not_called()

    def test_existing_stream_other_target_or_multiple_lines_stays_blocked(self):
        path = self.root / 'output/Actor/TX4/TX4.strm'
        for raw in (b'/CloudNAS/CloudDrive/other.mp4',
                    (self.plan['video'] + '\n/other.mp4\n').encode()):
            with self.subTest(raw=raw):
                with db.get_db() as conn:
                    conn.execute("UPDATE ngi_publications SET state='queued' WHERE id=1")
                    conn.execute("UPDATE videos SET mdc_status='ready_for_mdc' WHERE id=1")
                path.write_bytes(raw)
                with patch.object(native, 'verify_outputs', return_value={'verified': True}):
                    native.reconcile(self.client, self.cd2)
                self.assertEqual(self.row()['state'], 'blocked')
                self.assertEqual(path.read_bytes(), raw)
        self.client.enqueue.assert_not_called()

    def test_stream_generator_winning_link_race_keeps_its_actual_fingerprint(self):
        path = self.root / 'output/Actor/TX4/TX4.strm'
        raw = self.plan['video'].encode()

        def generator_wins(*_):
            path.write_bytes(raw)
            raise FileExistsError()

        with patch.object(native, 'verify_outputs', return_value={'verified': True}), \
             patch.object(native.os, 'link', side_effect=generator_wins):
            native.reconcile(self.client, self.cd2)
        self.assertEqual(self.row()['state'], 'verified')
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(json.loads(self.row()['evidence'])['strm_sha256'],
                         hashlib.sha256(raw).hexdigest())
        self.client.enqueue.assert_not_called()

    def test_uncertain_enqueue_with_no_job_never_posts_again_after_restart(self):
        self.client.find_job.return_value = None
        self.assertTrue(native.reconcile(self.client, self.cd2))
        self.assertEqual(self.row()['state'], 'uncertain')
        self.assertTrue(native.reconcile(self.client, self.cd2))
        self.client.enqueue.assert_not_called()
        self.client.prepare_plan.assert_not_called()

    def test_lost_response_reconciles_same_job_and_enqueues_emby_atomically(self):
        with patch.object(native, 'verify_outputs', return_value={'verified': True}), \
             patch.object(native, 'publish_stream_index', side_effect=lambda r, p, e: e):
            native.reconcile(self.client, self.cd2)
        self.assertEqual(self.row()['state'], 'verified')
        self.assertEqual(self.row()['job_id'], 'job-1')
        self.client.enqueue.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE id=1').fetchone()[0], 'success')
            self.assertEqual(conn.execute("SELECT count(*) FROM background_jobs WHERE job_type='emby_refresh'").fetchone()[0], 1)
        native.reconcile(self.client, self.cd2)
        self.client.enqueue.assert_not_called()

    def test_changed_resource_never_promotes_or_resubmits(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet='magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' WHERE id=1")
        with patch.object(native, 'verify_outputs', return_value={}), patch.object(native, 'publish_stream_index', return_value={}) as publish:
            native.reconcile(self.client, self.cd2)
            publish.assert_not_called()
        self.assertEqual(self.row()['state'], 'blocked')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE id=1').fetchone()[0], 'ready_for_mdc')
        self.client.enqueue.assert_not_called()

    def test_selected_resource_must_match_accepted_task_even_without_source_check(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet='magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' WHERE id=1")
            # A snapshot freshly created after a normal source rescan must
            # still reject the old accepted transfer, even with no check row.
            self.assertIsNone(conn.execute('SELECT 1 FROM source_page_checks').fetchone())
            v = conn.execute('SELECT * FROM videos WHERE id=1').fetchone()
            task = conn.execute('SELECT * FROM download_tasks WHERE id=10').fetchone()
            changed_snapshot = native._snapshot(v, task, self.source, 123456789)
            self.assertFalse(native._generation(conn, changed_snapshot))
            self.assertFalse(native._current(conn, changed_snapshot))

    def test_unreserved_task_resource_mismatch_blocks_both_automatic_routes(self):
        with db.get_db() as conn:
            conn.execute('DELETE FROM ngi_publications')
            conn.execute("UPDATE videos SET mdc_status='pending',magnet='magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' WHERE id=1")
        with patch('app.ngi_client.NGiClient.from_environment', return_value=self.client), \
             patch('app.cd2_client.CD2Client.__init__', return_value=None), \
             patch('app.cd2_client.CD2Client.inspect_main_video_candidates') as inspect, \
             patch.object(native, 'verify_outputs') as verify, \
             patch.object(native, 'publish_stream_index') as publish:
            # The real static resource normalizer remains active; only the
            # unused connection setup and physical probe are intercepted.
            self.assertTrue(native.advance())
            inspect.assert_not_called()
            self.client.prepare_plan.assert_not_called()
            self.client.enqueue.assert_not_called()
            verify.assert_not_called()
            publish.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE id=1').fetchone()[0],
                             'metadata_conflict')
            self.assertEqual(conn.execute('SELECT count(*) FROM ngi_publications').fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM videos WHERE download_status='success' AND mdc_status='pending'").fetchone()[0], 0)

    def test_empty_task_identity_is_not_resource_confirmation(self):
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET magnet='' WHERE id=10")
            snap = json.loads(self.row()['snapshot'])
            self.assertFalse(native._generation(conn, snap))

    def test_resource_mismatch_review_does_not_mark_a_newer_task_conflicted(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET mdc_status='pending',magnet='magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' WHERE id=1")
            conn.execute("INSERT INTO download_tasks(id,video_code,magnet,status) VALUES(11,'tx4','magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb','success')")
        self.assertFalse(native._review_transfer_mismatch(1, 10))
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE id=1').fetchone()[0], 'pending')

    def test_resource_change_during_candidate_probe_does_not_fall_through(self):
        with db.get_db() as conn:
            conn.execute('DELETE FROM ngi_publications')
            conn.execute("UPDATE videos SET mdc_status='pending' WHERE id=1")

        def inspect_then_source_rescan(*_, **__):
            with db.get_db() as conn:
                conn.execute("UPDATE videos SET magnet='magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' WHERE id=1")
            return {'success': True, 'candidates': [
                {'path': '[tx4] title.mp4', 'name': '[tx4] title.mp4', 'size': 123456789}]}

        with patch('app.ngi_client.NGiClient.from_environment', return_value=self.client), \
             patch('app.cd2_client.CD2Client.__init__', return_value=None), \
             patch('app.cd2_client.CD2Client.inspect_main_video_candidates', side_effect=inspect_then_source_rescan):
            self.assertTrue(native.advance())
        self.client.prepare_plan.assert_not_called()
        self.client.enqueue.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE id=1').fetchone()[0], 'metadata_conflict')
            self.assertEqual(conn.execute('SELECT count(*) FROM ngi_publications').fetchone()[0], 0)
            self.assertFalse(conn.execute('SELECT owner_code FROM mdc_publish_gate WHERE id=1').fetchone()[0])

    def test_pre_enqueue_restart_resumes_only_after_source_size_check(self):
        native._update(1, 'reserved')
        with patch.object(native, '_file_size', return_value=123456789):
            native.reconcile(self.client, self.cd2)
        self.client.enqueue.assert_called_once_with(self.prepared)
        self.assertEqual(self.row()['state'], 'queued')

    def test_changed_source_blocks_before_enqueue(self):
        native._update(1, 'reserved')
        with patch.object(native, '_file_size', return_value=1):
            native.reconcile(self.client, self.cd2)
        self.assertEqual(self.row()['state'], 'blocked')
        self.client.enqueue.assert_not_called()

    def test_source_changed_during_metadata_fetch_never_enqueues(self):
        native._update(1, 'reserved')
        with patch.object(native, '_file_size', side_effect=[123456789, 99]):
            native.reconcile(self.client, self.cd2)
        self.assertEqual(self.row()['state'], 'blocked')
        self.client.prepare_plan.assert_called_once()
        self.client.enqueue.assert_not_called()

    def test_two_preparing_workers_can_enqueue_only_one_native_job(self):
        native._update(1, 'reserved')
        row = self.row()
        barrier = threading.Barrier(2)
        errors = []

        def prepare(*_, **__):
            barrier.wait(timeout=5)
            return self.prepared

        def worker():
            try:
                native._submit(row, self.client, self.cd2)
            except BaseException as error:
                errors.append(error)

        self.client.prepare_plan.side_effect = prepare
        with patch.object(native, '_file_size', return_value=123456789):
            workers = [threading.Thread(target=worker) for _ in range(2)]
            for thread in workers:
                thread.start()
            for thread in workers:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.client.enqueue.assert_called_once_with(self.prepared)
        self.assertEqual(self.row()['state'], 'queued')

    def test_stale_preparing_worker_cannot_block_a_job_already_queued(self):
        native._update(1, 'reserved')

        def winner_prepared(*_, **__):
            native._update(1, 'queued', prepared=self.prepared, job_id='job-winner')
            return self.prepared

        self.client.prepare_plan.side_effect = winner_prepared
        with patch.object(native, '_file_size', side_effect=[123456789, None]):
            native.reconcile(self.client, self.cd2)
        self.assertEqual(self.row()['state'], 'queued')
        self.assertEqual(self.row()['job_id'], 'job-winner')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE id=1').fetchone()[0],
                             'ready_for_mdc')
        self.client.enqueue.assert_not_called()

    def test_stale_prepare_validation_error_cannot_block_a_winning_submission(self):
        from app.ngi_client import NGiError
        native._update(1, 'reserved')

        def winner_queued_then_stale_plan_fails(*_, **__):
            native._update(1, 'queued', prepared=self.prepared, job_id='job-winner')
            raise NGiError('native_plan_outputs_missing')

        self.client.prepare_plan.side_effect = winner_queued_then_stale_plan_fails
        with patch.object(native, '_file_size', return_value=123456789):
            native.reconcile(self.client, self.cd2)
        self.assertEqual(self.row()['state'], 'queued')
        self.assertEqual(self.row()['job_id'], 'job-winner')
        self.client.enqueue.assert_not_called()

    def test_stale_reconciler_cannot_downgrade_a_verified_publication(self):
        native._update(1, 'queued', job_id='job-1')

        def another_worker_verified(*_, **__):
            with db.get_db() as conn:
                conn.execute("UPDATE ngi_publications SET state='verified' WHERE id=1")
                conn.execute("UPDATE videos SET mdc_status='success' WHERE id=1")
            return self.job

        self.client.get_job.side_effect = another_worker_verified
        with patch.object(native, 'verify_outputs', return_value={}), \
             patch.object(native, 'publish_stream_index', return_value={}) as publish:
            native.reconcile(self.client, self.cd2)
            publish.assert_not_called()
        self.assertEqual(self.row()['state'], 'verified')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE id=1').fetchone()[0],
                             'success')
        self.client.enqueue.assert_not_called()

    def test_old_gate_timeout_does_not_release_native_owner(self):
        from app.mdc_publish_gate import try_acquire_publish_slot
        with db.get_db() as conn:
            conn.execute("UPDATE mdc_publish_gate SET owner_code='tx4',acquired_at=? WHERE id=1", ((datetime.now()-timedelta(days=2)).isoformat(),))
        result = try_acquire_publish_slot('tx5')
        self.assertFalse(result['acquired'])
        self.assertEqual(result['owner_status'], 'native_queue')

    def test_ownership_tracks_generation_and_permanent_source_uniqueness(self):
        with db.get_db() as conn:
            self.assertTrue(native.owns_current(conn, 1))
            conn.execute("INSERT INTO download_tasks(id,video_code,magnet,status) VALUES(11,'tx4','different','success')")
            self.assertFalse(native.owns_current(conn, 1))

    def test_manual_watcher_publish_cannot_take_native_owned_source(self):
        from app.mdc_publish_gate import try_acquire_publish_slot
        native._update(1, 'blocked')
        with self.assertRaisesRegex(ValueError, '原生 URL'):
            try_acquire_publish_slot('tx4')

    def test_stream_install_survives_restart_and_never_clobbers(self):
        proof = native.publish_stream_index(self.row(), self.prepared, {'video_verified': True})
        path = self.root / 'output/Actor/TX4/TX4.strm'
        self.assertEqual(path.read_text(), self.plan['video'] + '\n')
        self.assertEqual(native.publish_stream_index(self.row(), self.prepared, {'video_verified': True}), proof)
        path.write_text('/unrelated.mp4\n')
        with self.assertRaisesRegex(ValueError, 'conflict'):
            native.publish_stream_index(self.row(), self.prepared, {})
        self.assertEqual(path.read_text(), '/unrelated.mp4\n')

    def test_stream_index_refuses_symlink_parent_and_retains_target(self):
        output = self.root / 'output'
        real = output / 'real-actor'
        real.mkdir()
        (real / 'TX4').mkdir()
        (output / 'Actor/TX4').rmdir()
        (output / 'Actor').rmdir()
        (output / 'Actor').symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            native.publish_stream_index(self.row(), self.prepared, {})
        self.assertFalse((real / 'TX4/TX4.strm').exists())

    def test_existing_index_requires_same_bytes_on_readonly_mount(self):
        readonly = self.root / 'readonly'
        (readonly / 'Actor/TX4').mkdir(parents=True)
        written = self.root / 'output/Actor/TX4/TX4.strm'
        written.write_text(self.plan['video'] + '\n')
        with patch.dict(os.environ, {'CNMUSE_MDC_NFO_ROOT': str(readonly)}):
            with self.assertRaises(FileNotFoundError):
                native.publish_stream_index(self.row(), self.prepared, {})
        self.assertEqual(written.read_text(), self.plan['video'] + '\n')

    def test_real_nfo_and_images_required_even_for_succeeded_job(self):
        from PIL import Image
        nfo = self.root / 'output/Actor/TX4/TX4.nfo'
        nfo.write_text('<movie><num>TX4</num><website>https://madouqu.com/video/tx4/</website><studio>Studio</studio><premiered>2022-06-29</premiered><actor><name>Actor</name></actor></movie>')
        self.job['result']['nfo_preview'] = nfo.read_text()
        for kind in ('poster', 'thumb', 'fanart'):
            image = nfo.parent / (kind + '.jpg')
            Image.new('RGB', (20, 30), 'red').save(image)
            self.job['result']['assets'].append({'kind': kind, 'target': '/metadata/Actor/TX4/' + image.name, 'bytes': image.stat().st_size, 'width': 20, 'height': 30})
        with patch.object(native, '_file_size', return_value=123456789):
            proof = native.verify_outputs(self.row(), self.prepared, self.job, self.cd2)
            self.assertEqual(len(proof['images']), 3)
            nfo.write_text(nfo.read_text().replace('TX4', 'TX5'))
            with self.assertRaisesRegex(ValueError, 'identity_conflict'):
                native.verify_outputs(self.row(), self.prepared, self.job, self.cd2)

    def test_same_identity_with_changed_nfo_title_cannot_pass(self):
        nfo = self.root / 'output/Actor/TX4/TX4.nfo'
        expected = '<movie><num>TX4</num><title>Correct</title><website>https://madouqu.com/video/tx4/</website><studio>Studio</studio><premiered>2022-06-29</premiered><actor><name>Actor</name></actor></movie>'
        nfo.write_text(expected.replace('Correct', 'Unrelated'))
        self.job['result']['nfo_preview'] = expected
        with patch.object(native, '_file_size', return_value=123456789):
            with self.assertRaisesRegex(ValueError, 'native_nfo_content_conflict'):
                native.verify_outputs(self.row(), self.prepared, self.job, self.cd2)


if __name__ == '__main__':
    unittest.main()
