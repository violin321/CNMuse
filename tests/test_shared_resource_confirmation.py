"""Direct shared-resource approval uses isolated DBs and never a real CD2 write."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import database as db
from app.api import (SharedResourceConfirmModel, confirm_shared_resource,
                     get_shared_resource)
from app.cd2_client import CD2Client
from app.jobs import execute_background_job


MAGNET = 'magnet:?xt=urn:btih:' + 'A' * 40
OTHER = 'magnet:?xt=urn:btih:' + 'B' * 40


class SharedResourceConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'shared.db')
        db.init_db()
        with db.get_db() as conn:
            for code in ('source', 'target', 'other'):
                conn.execute('''INSERT INTO videos(code,title,detail_url,magnet,
                    download_status,mdc_status,in_emby)
                    VALUES(?,?,?,?,'pending','none',0)''',
                    (code, code, 'https://example.test/' + code, MAGNET))
            conn.execute("UPDATE videos SET download_status='success',mdc_status='collection_review' WHERE code='source'")
            self.task_id = conn.execute('''INSERT INTO download_tasks
                (video_code,magnet,status,staging_folder,dest_folder)
                VALUES('source',?,'success','/115/staging/source','/115/library/source')''',
                (MAGNET,)).lastrowid
            rows = db.sync_collection_candidates(conn, 'source', [
                {'path': 'first.mp4', 'name': 'first.mp4', 'size': 200_000_000},
                {'path': 'second.mp4', 'name': 'second.mp4', 'size': 300_000_000},
            ])
            self.ids = [row['id'] for row in rows]

    def tearDown(self):
        db.DB_PATH = self.original
        self.tmp.cleanup()

    def snapshot(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET must not scan')):
            return get_shared_resource('target')

    def payload(self, ids=None, action='single', revision=None, resource_id=0):
        if revision is None:
            revision = next(item['review_revision'] for item in self.snapshot()['candidates']
                            if item['source_code'] == 'source' and item.get('resource_id', 0) == resource_id)
        return SharedResourceConfirmModel(source_code='source', resource_id=resource_id,
            review_revision=revision, candidate_ids=ids or self.ids[:1], action=action)

    def state(self):
        with db.get_db() as conn:
            return ([tuple(row) for row in conn.execute('SELECT id,state,assigned_code FROM collection_candidates ORDER BY id')],
                    [dict(row) for row in conn.execute('SELECT * FROM background_jobs ORDER BY id')])

    def test_get_exposes_same_revision_and_explicit_eligibility_without_writes(self):
        before = self.state()
        rows = self.snapshot()['candidates']
        self.assertEqual(len(rows), 2)
        self.assertRegex(rows[0]['review_revision'], r'^[0-9a-f]{64}$')
        self.assertEqual(rows[0]['review_revision'], rows[1]['review_revision'])
        self.assertTrue(all(row['eligible'] is True and row['blocked_reason'] == '' for row in rows))
        self.assertEqual(before, self.state())

    def test_unassigned_selection_saves_and_queues_in_one_confirmation(self):
        result = confirm_shared_resource('target', self.payload())
        self.assertTrue(result['queued'])
        states, jobs = self.state()
        self.assertEqual(states, [(self.ids[0], 'assigned_pending', 'target'),
                                  (self.ids[1], 'pending_review', None)])
        self.assertEqual(len(jobs), 1)
        queued = json.loads(jobs[0]['payload'])
        self.assertEqual(queued['candidate_paths'], ['first.mp4'])
        self.assertEqual(queued['source_task_id'], self.task_id)
        self.assertEqual(queued['expected_source_staging_folder'], '/115/staging/source')
        self.assertEqual(queued['expected_source_dest_folder'], '/115/library/source')
        self.assertEqual(queued['expected_source_magnet'], CD2Client.magnet_identity(MAGNET))
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 1)

    def test_repeat_exact_confirmation_returns_same_job(self):
        payload = self.payload()
        first = confirm_shared_resource('target', payload)
        again = confirm_shared_resource('target', payload)
        self.assertTrue(again['duplicate'])
        self.assertEqual(first['job_id'], again['job_id'])
        self.assertEqual(len(self.state()[1]), 1)

    def test_task_folder_and_target_magnet_changes_reject_stale_snapshot(self):
        for sql, params in [
                ("UPDATE download_tasks SET staging_folder='/115/staging/changed' WHERE id=?", (self.task_id,)),
                ("UPDATE download_tasks SET dest_folder='/115/library/changed' WHERE id=?", (self.task_id,)),
                ("UPDATE download_tasks SET magnet=? WHERE id=?", (OTHER, self.task_id)),
                ("UPDATE videos SET magnet=? WHERE code='target'", (OTHER,))]:
            with self.subTest(sql=sql):
                payload = self.payload()
                with db.get_db() as conn:
                    conn.execute(sql, params)
                before = self.state()
                with self.assertRaises(HTTPException) as blocked:
                    confirm_shared_resource('target', payload)
                self.assertEqual(blocked.exception.status_code, 409)
                self.assertEqual(before, self.state())
                with db.get_db() as conn:
                    conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/source',dest_folder='/115/library/source',magnet=? WHERE id=?", (MAGNET, self.task_id))
                    conn.execute("UPDATE videos SET magnet=? WHERE code='target'", (MAGNET,))

    def test_candidate_assigned_to_another_target_cannot_be_stolen(self):
        payload = self.payload()
        with db.get_db() as conn:
            conn.execute("UPDATE collection_candidates SET state='assigned_pending',assigned_code='other' WHERE id=?", (self.ids[0],))
        row = next(item for item in self.snapshot()['candidates'] if item['id'] == self.ids[0])
        self.assertFalse(row['eligible'])
        self.assertIn('其他', row['blocked_reason'])
        before = self.state()
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        self.assertEqual(before, self.state())

    def test_already_in_emby_target_is_blocked_before_queueing(self):
        payload = self.payload()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET in_emby=1 WHERE code='target'")
        self.assertTrue(all(row['eligible'] is False for row in self.snapshot()['candidates']))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        self.assertEqual(len(self.state()[1]), 0)

    def test_conflicting_active_publication_is_blocked(self):
        payload = self.payload()
        db.enqueue_background_job('resolve_collection_main_video', {'code': 'source'})
        before = self.state()
        self.assertTrue(all(row['eligible'] is False for row in self.snapshot()['candidates']))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        self.assertEqual(before, self.state())

    def test_enqueue_failure_rolls_back_assignment(self):
        payload = self.payload()
        before = self.state()
        with patch('app.api.enqueue_background_job', side_effect=RuntimeError('local test failure')):
            with self.assertRaises(RuntimeError):
                confirm_shared_resource('target', payload)
        self.assertEqual(before, self.state())

    def test_multipart_preserves_the_explicit_order(self):
        ordered = list(reversed(self.ids))
        result = confirm_shared_resource('target', self.payload(ordered, 'multipart'))
        self.assertEqual(result['candidate_ids'], ordered)
        queued = json.loads(self.state()[1][0]['payload'])
        self.assertEqual(queued['candidate_ids'], ordered)
        self.assertEqual(queued['candidate_paths'], ['second.mp4', 'first.mp4'])
        with patch.object(CD2Client, 'publish_staged_parts', return_value={'success': True}) as publish, \
             patch('app.mdc_publish_gate.try_acquire_publish_slot', return_value={'acquired': True}), \
             patch('app.mdc_publish_gate.mark_publish_started'):
            self.assertTrue(execute_background_job('publish_assigned_collection_parts', queued)['success'])
        self.assertEqual(publish.call_args.args[4], ['second.mp4', 'first.mp4'])

    def test_worker_rechecks_same_task_id_folder_binding(self):
        confirm_shared_resource('target', self.payload())
        queued = json.loads(self.state()[1][0]['payload'])
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/changed' WHERE id=?", (self.task_id,))
        with patch.object(CD2Client, 'publish_staged_video') as publish:
            with self.assertRaises(ValueError):
                execute_background_job('publish_assigned_collection_main', queued)
        publish.assert_not_called()

    def test_duplicate_request_rechecks_source_binding_before_dedupe(self):
        payload = self.payload()
        confirm_shared_resource('target', payload)
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/changed' WHERE id=?", (self.task_id,))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        self.assertEqual(len(self.state()[1]), 1)

    def test_retained_generation_can_confirm_to_the_still_shared_target(self):
        with db.get_db() as conn:
            video = dict(conn.execute("SELECT * FROM videos WHERE code='source'").fetchone())
            task = dict(conn.execute('SELECT * FROM download_tasks WHERE id=?', (self.task_id,)).fetchone())
            original_rows = [dict(row) for row in conn.execute("SELECT * FROM collection_candidates WHERE video_code='source'")]
            rid = conn.execute('''INSERT INTO video_resource_replacements
                (video_code,old_magnet,new_magnet,expected_revision,old_snapshot,new_staging_folder,created_at)
                VALUES('source',?,?,'revision',?,'/115/staging/new','now')''',
                (MAGNET, OTHER, json.dumps({'video': video, 'tasks': [task]}))).lastrowid
            from app.collection_resources import retain_candidates
            retain_candidates(conn, rid, {'candidates': original_rows})
            conn.execute("UPDATE download_tasks SET status='superseded' WHERE id=?", (self.task_id,))
            conn.execute("UPDATE videos SET magnet=? WHERE code='source'", (OTHER,))
            conn.execute("DELETE FROM collection_candidates WHERE video_code='source'")
            retained_ids = [row['id'] for row in conn.execute('SELECT id FROM retained_resource_candidates WHERE resource_id=? ORDER BY id', (rid,))]
        from app.api import shared_group_review
        review = shared_group_review('source')
        retained = next(r for r in review['candidates'] if r.get('resource_id')==rid)
        self.assertTrue(any(o['code']=='target' and not o['reason'] for o in retained['options']))
        result = confirm_shared_resource('target', self.payload(retained_ids[:1], resource_id=rid))
        self.assertTrue(result['queued'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT assigned_code FROM retained_resource_candidates WHERE id=?', (retained_ids[0],)).fetchone()[0], 'target')
            self.assertEqual(conn.execute("SELECT magnet FROM videos WHERE code='source'").fetchone()[0], OTHER)

    def test_post_route_accepts_the_shared_get_snapshot_without_an_assign_request(self):
        from fastapi.testclient import TestClient
        from app.api import app
        from app.security import SESSION_COOKIE_NAME, create_control_session
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'shared-test', 'CNMUSE_PASSWORD': 'test-only-password'}):
            client = TestClient(app)
            client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
            snapshot = client.get('/api/videos/target/shared-resource')
            self.assertEqual(snapshot.headers.get('cache-control'), 'no-store')
            payload = self.payload(revision=snapshot.json()['candidates'][0]['review_revision']).model_dump()
            response = client.post('/api/videos/target/shared-resource/confirm', json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['target_code'], 'target')
            self.assertTrue(response.json()['queued'])
            self.assertFalse(response.json()['duplicate'])

    def test_active_gate_is_preserved_and_cannot_be_cleared_by_confirmation(self):
        payload = self.payload()
        with db.get_db() as conn:
            conn.execute("INSERT OR REPLACE INTO mdc_publish_gate(id,owner_code,acquired_at,updated_at) VALUES(1,'target','now','now')")
        with patch('app.mdc_publish_gate.release_publish_slot') as release:
            with self.assertRaises(HTTPException):
                confirm_shared_resource('target', payload)
        release.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT owner_code FROM mdc_publish_gate WHERE id=1').fetchone()[0], 'target')
        self.assertEqual(self.state()[1], [])

    def test_worker_rejects_selected_candidate_size_change(self):
        confirm_shared_resource('target', self.payload())
        queued = json.loads(self.state()[1][0]['payload'])
        with db.get_db() as conn:
            conn.execute('UPDATE collection_candidates SET size=size+1 WHERE id=?', (self.ids[0],))
        with patch.object(CD2Client, 'publish_staged_video') as publish:
            with self.assertRaises(ValueError):
                execute_background_job('publish_assigned_collection_main', queued)
        publish.assert_not_called()

    def test_duplicate_request_does_not_adopt_a_changed_target(self):
        payload = self.payload()
        confirm_shared_resource('target', payload)
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=? WHERE code='target'", (OTHER,))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        self.assertEqual(len(self.state()[1]), 1)

    def test_new_successful_source_task_invalidates_the_previous_user_snapshot(self):
        payload = self.payload()
        with db.get_db() as conn:
            conn.execute('''INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder)
                VALUES('source',?,'success','/115/staging/new','/115/library/source')''', (MAGNET,))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        self.assertEqual(self.state()[1], [])

    def test_existing_pending_transfer_is_not_reclassified_or_overwritten(self):
        payload = self.payload()
        with db.get_db() as conn:
            pending_id = conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('target',?,'pending')", (MAGNET,)).lastrowid
        self.assertTrue(all(row['eligible'] is False for row in self.snapshot()['candidates']))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT status FROM download_tasks WHERE id=?', (pending_id,)).fetchone()[0], 'pending')
        self.assertEqual(self.state()[1], [])

    def test_source_primary_pointer_must_match_the_accepted_task(self):
        payload = self.payload()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=? WHERE code='source'", (OTHER,))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', payload)
        self.assertEqual(self.state()[1], [])

    def test_direct_approval_for_origin_keeps_remaining_staging_candidates_reachable(self):
        snapshot = get_shared_resource('source')
        revision = next(item['review_revision'] for item in snapshot['candidates'] if item['source_code'] == 'source')
        payload = self.payload(revision=revision)
        confirm_shared_resource('source', payload)
        queued = json.loads(self.state()[1][0]['payload'])
        with patch.object(CD2Client, 'publish_staged_video', return_value={'success': True}), \
             patch('app.mdc_publish_gate.try_acquire_publish_slot', return_value={'acquired': True}), \
             patch('app.mdc_publish_gate.mark_publish_started'):
            self.assertTrue(execute_background_job('publish_assigned_collection_main', queued)['success'])
        from app.collection_resources import candidate_source
        with db.get_db() as conn:
            source = candidate_source(conn, 'source')
            self.assertEqual(source.task['id'], self.task_id)
            self.assertEqual(source.task['staging_folder'], '/115/staging/source')
            self.assertEqual([row['candidate_path'] for row in source.rows(conn, pending_only=True)], ['second.mp4'])

    def make_multi_link_batch(self):
        from app.source_resources import sync_source_links
        with db.get_db() as conn:
            video_id = conn.execute("SELECT id FROM videos WHERE code='source'").fetchone()[0]
            sync_source_links(conn, video_id, [MAGNET, OTHER])
            links = list(conn.execute('SELECT id,identity FROM video_source_links WHERE video_id=? ORDER BY position', (video_id,)))
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('source','/115/staging/source','/115/library/source','review','now')")
            self.secondary_task = conn.execute('''INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder)
                VALUES('source',?,'success','/115/staging/source/resource-b','/115/library/source')''', (OTHER,)).lastrowid
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,staging_folder,task_id,included,state) VALUES('source',?,'/115/staging/source',?,1,'success')", (links[0]['id'], self.task_id))
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,staging_folder,task_id,included,state) VALUES('source',?,'/115/staging/source/resource-b',?,1,'success')", (links[1]['id'], self.secondary_task))
            conn.execute("UPDATE collection_candidates SET candidate_path='resource-b/second.mp4' WHERE id=?", (self.ids[1],))
            self.secondary_link = links[1]['id']

    def test_batch_primary_candidates_do_not_inherit_the_latest_secondary_task_identity(self):
        self.make_multi_link_batch()
        candidates = {row['id']: row for row in self.snapshot()['candidates']}
        self.assertTrue(candidates[self.ids[0]]['eligible'])
        self.assertFalse(candidates[self.ids[1]]['eligible'])
        self.assertIn('磁链', candidates[self.ids[1]]['blocked_reason'])
        confirm_shared_resource('target', self.payload())

    def test_secondary_shared_link_discovers_the_batch_and_records_the_correct_audit_magnet(self):
        self.make_multi_link_batch()
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=? WHERE code='target'", (OTHER,))
        from app.api import shared_group_review
        from app.workbench import workbench_detail
        self.assertTrue(workbench_detail('target')['video']['group_review_available'])
        grouped = shared_group_review('source')
        choices = {r['id']:next(o for o in r['options'] if o['code']=='target') for r in grouped['candidates']}
        self.assertTrue(choices[self.ids[0]]['reason'])
        self.assertFalse(choices[self.ids[1]]['reason'])
        snapshot = self.snapshot()
        self.assertIn('source', {item['code'] for item in snapshot['related_videos']})
        candidates = {row['id']: row for row in snapshot['candidates'] if row['source_code'] == 'source'}
        self.assertFalse(candidates[self.ids[0]]['eligible'])
        self.assertTrue(candidates[self.ids[1]]['eligible'])
        payload = self.payload(self.ids[1:], revision=candidates[self.ids[1]]['review_revision'])
        confirm_shared_resource('target', payload)
        queued = json.loads(self.state()[1][0]['payload'])
        with patch.object(CD2Client, 'publish_staged_video', return_value={'success': True}), \
             patch('app.mdc_publish_gate.try_acquire_publish_slot', return_value={'acquired': True}), \
             patch('app.mdc_publish_gate.mark_publish_started'):
            self.assertTrue(execute_background_job('publish_assigned_collection_main', queued)['success'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT magnet FROM download_tasks WHERE video_code='target' ORDER BY id DESC LIMIT 1").fetchone()[0], OTHER)

    def test_same_work_batch_accepts_included_parts_and_finishes_its_review(self):
        self.make_multi_link_batch()
        snapshot = get_shared_resource('source')
        candidates = [row for row in snapshot['candidates'] if row['source_code'] == 'source']
        self.assertTrue(all(row['eligible'] for row in candidates))
        payload = self.payload(list(reversed(self.ids)), 'multipart', candidates[0]['review_revision'])
        confirm_shared_resource('source', payload)
        queued = json.loads(self.state()[1][0]['payload'])
        with patch.object(CD2Client, 'publish_staged_parts', return_value={'success': True}) as publish, \
             patch('app.mdc_publish_gate.try_acquire_publish_slot', return_value={'acquired': True}), \
             patch('app.mdc_publish_gate.mark_publish_started'):
            self.assertTrue(execute_background_job('publish_assigned_collection_parts', queued)['success'])
        self.assertEqual(publish.call_args.args[4], ['resource-b/second.mp4', 'first.mp4'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT state FROM video_resource_batches WHERE video_code='source'").fetchone()[0], 'resolved')
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_tasks WHERE video_code='source'").fetchone()[0], 2)

    def test_excluded_child_member_never_falls_back_to_the_primary_root(self):
        self.make_multi_link_batch()
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_members SET included=0 WHERE video_code='source' AND link_id=?", (self.secondary_link,))
        snapshot = get_shared_resource('source')
        secondary = next(row for row in snapshot['candidates'] if row['source_code'] == 'source' and row['id'] == self.ids[1])
        self.assertFalse(secondary['eligible'])
        self.assertIn('未纳入', secondary['blocked_reason'])
        with self.assertRaises(HTTPException):
            confirm_shared_resource('source', self.payload(self.ids[1:], revision=secondary['review_revision']))

    def test_ambiguous_member_directory_cannot_approve_any_of_its_files(self):
        self.make_multi_link_batch()
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_members SET staging_folder='/115/staging/source' WHERE link_id=?", (self.secondary_link,))
            conn.execute("UPDATE download_tasks SET staging_folder='/115/staging/source' WHERE id=?", (self.secondary_task,))
        self.assertTrue(all(row['eligible'] is False for row in self.snapshot()['candidates']))

    def test_worker_rechecks_batch_member_inclusion_after_confirmation(self):
        self.make_multi_link_batch()
        snapshot = get_shared_resource('source')
        revision = next(row['review_revision'] for row in snapshot['candidates'] if row['source_code'] == 'source')
        confirm_shared_resource('source', self.payload(self.ids[1:], revision=revision))
        queued = json.loads(self.state()[1][0]['payload'])
        with db.get_db() as conn:
            conn.execute('UPDATE video_resource_members SET included=0 WHERE link_id=?', (self.secondary_link,))
        with patch.object(CD2Client, 'publish_staged_video') as publish:
            with self.assertRaises(ValueError):
                execute_background_job('publish_assigned_collection_main', queued)
        publish.assert_not_called()

    def test_shared_primary_without_own_task_does_not_block_verified_secondary_candidates(self):
        self.make_multi_link_batch()
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_members SET task_id=NULL,state='shared' WHERE video_code='source' AND task_id=?", (self.task_id,))
            conn.execute('DELETE FROM download_tasks WHERE id=?', (self.task_id,))
            conn.execute("UPDATE videos SET magnet=? WHERE code='target'", (OTHER,))
        candidates = {row['id']: row for row in self.snapshot()['candidates'] if row['source_code'] == 'source'}
        self.assertFalse(candidates[self.ids[0]]['eligible'])
        self.assertTrue(candidates[self.ids[1]]['eligible'])
        confirm_shared_resource('target', self.payload(self.ids[1:], revision=candidates[self.ids[1]]['review_revision']))

    def test_cross_source_target_with_own_staging_requires_its_original_review(self):
        with db.get_db() as conn:
            conn.execute('''INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder)
                VALUES('target',?,'success','/115/staging/target','/115/library/target')''', (MAGNET,))
        rows = [row for row in self.snapshot()['candidates'] if row['source_code'] == 'source']
        self.assertTrue(all(not row['eligible'] and '目标' in row['blocked_reason'] for row in rows))
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', self.payload(revision=rows[0]['review_revision']))

    def test_empty_shared_only_target_batch_finishes_after_explicit_publication(self):
        from app.source_resources import sync_source_links
        with db.get_db() as conn:
            video_id = conn.execute("SELECT id FROM videos WHERE code='target'").fetchone()[0]
            sync_source_links(conn, video_id, [MAGNET, OTHER])
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('target','/115/staging/target','/115/library/target','review','now')")
            for row in conn.execute('SELECT id,identity FROM video_source_links WHERE video_id=?', (video_id,)).fetchall():
                conn.execute("INSERT INTO video_resource_members(video_code,link_id,staging_folder,included,state) VALUES('target',?,?,1,'shared')", (row['id'], '/115/staging/target/' + str(row['id'])))
        payload = self.payload()
        self.assertTrue(next(row for row in self.snapshot()['candidates'] if row['source_code'] == 'source')['eligible'])
        confirm_shared_resource('target', payload)
        queued = json.loads(self.state()[1][0]['payload'])
        with patch.object(CD2Client, 'publish_staged_video', return_value={'success': True}), \
             patch('app.mdc_publish_gate.try_acquire_publish_slot', return_value={'acquired': True}), \
             patch('app.mdc_publish_gate.mark_publish_started'):
            self.assertTrue(execute_background_job('publish_assigned_collection_main', queued)['success'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT state FROM video_resource_batches WHERE video_code='target'").fetchone()[0], 'resolved')

    def make_target_batch(self, secondary_state=None, secondary_included=1):
        from app.source_resources import sync_source_links
        with db.get_db() as conn:
            video_id = conn.execute("SELECT id FROM videos WHERE code='target'").fetchone()[0]
            sync_source_links(conn, video_id, [MAGNET, OTHER])
            links = conn.execute('SELECT id FROM video_source_links WHERE video_id=? ORDER BY position', (video_id,)).fetchall()
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('target','/115/staging/target','/115/library/target','review','now')")
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,staging_folder,included,state) VALUES('target',?,'/115/staging/target/a',1,'shared')", (links[0]['id'],))
            if secondary_state is not None:
                conn.execute("INSERT INTO video_resource_members(video_code,link_id,staging_folder,included,state) VALUES('target',?,'/115/staging/target/b',?,?)", (links[1]['id'], secondary_included, secondary_state))
            return links[0]['id'], links[1]['id']

    def test_cross_source_target_batch_cannot_skip_an_included_unsubmitted_resource(self):
        self.make_target_batch()
        row = next(item for item in self.snapshot()['candidates'] if item['source_code'] == 'source')
        self.assertFalse(row['eligible'])
        self.assertIn('统一审核', row['blocked_reason'])
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', self.payload(revision=row['review_revision']))
        self.assertEqual(self.state()[1], [])

    def test_cross_source_target_batch_failed_resource_requires_explicit_exclusion(self):
        self.make_target_batch('failed')
        row = next(item for item in self.snapshot()['candidates'] if item['source_code'] == 'source')
        self.assertFalse(row['eligible'])
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', self.payload(revision=row['review_revision']))
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_members SET included=0 WHERE video_code='target' AND state='failed'")
        row = next(item for item in self.snapshot()['candidates'] if item['source_code'] == 'source')
        self.assertTrue(row['eligible'])
        self.assertTrue(confirm_shared_resource('target', self.payload(revision=row['review_revision']))['queued'])

    def test_cross_source_target_primary_must_be_an_included_shared_member(self):
        primary_id, _secondary_id = self.make_target_batch('shared')
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_members SET included=0 WHERE video_code='target' AND link_id=?", (primary_id,))
        row = next(item for item in self.snapshot()['candidates'] if item['source_code'] == 'source')
        self.assertFalse(row['eligible'])
        with self.assertRaises(HTTPException):
            confirm_shared_resource('target', self.payload(revision=row['review_revision']))

    def test_same_work_batch_cannot_finish_while_an_included_resource_is_unsubmitted(self):
        self.make_multi_link_batch()
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_members SET task_id=NULL,state='unsubmitted' WHERE link_id=?", (self.secondary_link,))
            conn.execute('DELETE FROM download_tasks WHERE id=?', (self.secondary_task,))
        snapshot = get_shared_resource('source')
        first = next(item for item in snapshot['candidates'] if item['source_code'] == 'source' and item['id'] == self.ids[0])
        self.assertFalse(first['eligible'])
        with self.assertRaises(HTTPException):
            confirm_shared_resource('source', self.payload(revision=first['review_revision']))
        with db.get_db() as conn:
            conn.execute('UPDATE video_resource_members SET included=0 WHERE link_id=?', (self.secondary_link,))
        snapshot = get_shared_resource('source')
        first = next(item for item in snapshot['candidates'] if item['source_code'] == 'source' and item['id'] == self.ids[0])
        self.assertTrue(first['eligible'])
        self.assertTrue(confirm_shared_resource('source', self.payload(revision=first['review_revision']))['queued'])

    def test_empty_shared_target_batch_keeps_its_approved_custom_destination(self):
        self.make_target_batch('shared')
        custom = '/115/custom-library/selected-target'
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_batches SET dest_folder=? WHERE video_code='target'", (custom,))
        confirm_shared_resource('target', self.payload())
        queued = json.loads(self.state()[1][0]['payload'])
        self.assertEqual(queued['shared_binding']['expected_target_dest_folder'], custom)
        with patch.object(CD2Client, 'publish_staged_video', return_value={'success': True}) as publish, \
             patch('app.mdc_publish_gate.try_acquire_publish_slot', return_value={'acquired': True}), \
             patch('app.mdc_publish_gate.mark_publish_started'):
            self.assertTrue(execute_background_job('publish_assigned_collection_main', queued)['success'])
        self.assertEqual(publish.call_args.args[1], custom)


if __name__ == '__main__':
    unittest.main()
