"""Offline repair acceptance: source evidence, selected scope and stale plans."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import database as db
from app.source_metadata import resolve_detail_terms, save_detail_cache
from app.source_parser import parse_detail
from scripts import source_history_repair as repair


class SourceHistoryRepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        self.path = os.path.join(self.temp.name, 'history.db')
        db.DB_PATH = self.path
        db.init_db()
        self.conn = repair.connect_database(self.path, write=True)
        for value, name in ((1, 'Main'), (2, 'Joint'), (3, 'Recommended')):
            self.conn.execute('INSERT INTO actors(id,name,tag_url,wordpress_tag_id,is_subscribed,subscription_start_date) VALUES(?,?,?,?,1,?)',
                              (value, name, f'https://madouqu.com/video/tag/actor{value}/', 100 + value, 'all'))
            self.conn.execute('INSERT INTO studios(id,name,slug,wordpress_category_id) VALUES(?,?,?,?)',
                              (value, f'Studio {value}', f'studio{value}', 700 + value))
        self.seed_video(1)
        self.seed_video(2)

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def seed_video(self, video_id, *, actors=(1, 2), studios=(1, 2), unknown_actor=False, unknown_studio=False):
        code = f'tx{video_id:03d}'
        url = f'https://madouqu.com/video/{code}/'
        self.conn.execute('''INSERT INTO videos(id,code,title,detail_url,actor_name,category,magnet,
            source,download_status,mdc_status,in_emby,resource_staging_folder)
            VALUES(?,?,?,?,?,?,?,'madouqu','success','success',1,?)''',
            (video_id, code, 'Existing title', url, 'Recommended', 'Studio 3',
             'magnet:?xt=urn:btih:' + f'{video_id:040X}', f'/staging/{code}'))
        self.conn.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(?,3,1)', (video_id,))
        self.conn.execute('INSERT INTO video_studios(video_id,studio_id,is_primary) VALUES(?,3,1)', (video_id,))
        self.save_observation(video_id, actors=actors, studios=studios,
                              unknown_actor=unknown_actor, unknown_studio=unknown_studio)

    def save_observation(self, video_id=1, *, actors=(1, 2), studios=(1, 2), unknown_actor=False, unknown_studio=False):
        video = self.conn.execute('SELECT code,detail_url FROM videos WHERE id=?', (video_id,)).fetchone()
        names = {1: 'Main', 2: 'Joint', 3: 'Recommended'}
        tags = ''.join(f'<a href="https://madouqu.com/video/tag/actor{value}/" data-term-id="{100 + value}">{names[value]}</a>' for value in actors)
        if unknown_actor:
            tags += '<a href="https://madouqu.com/video/tag/unknown/">Unmapped</a>'
        classes = ' '.join(f'category-studio{value}' for value in studios)
        if unknown_studio:
            classes += ' category-unknown'
        html = (f'<html><head><link rel="canonical" href="{video["detail_url"]}"></head>'
                f'<body class="single postid-{200 + video_id}"><article class="entry post-{200 + video_id} {classes}">'
                f'<header class="entry-header"><h1>Actual main work</h1><div class="card-meta">{tags}</div></header>'
                '<div class="entry-content"><p>Verified work description</p></div></article>'
                '<aside><article class="resource-card"><a href="https://madouqu.com/video/tag/actor3/">Recommended</a></article></aside></body></html>')
        parsed = parse_detail(html, requested_url=video['detail_url'], base_url='https://madouqu.com')
        resolved = resolve_detail_terms(self.conn, parsed)
        save_detail_cache(self.conn, video_id, resolved)
        self.assertIsNotNone(self.conn.execute('SELECT 1 FROM source_detail_cache WHERE video_id=?', (video_id,)).fetchone())

    def business(self):
        tables = [row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if row[0] not in {'videos', 'video_actors', 'video_studios', 'source_history_repair_events', 'sqlite_sequence'}]
        return {table: repair._rows(self.conn, table) for table in tables}

    def selected_plan(self, values=(1,)):
        result = repair.build_plan(self.conn, list(values))
        self.assertTrue(result['applicable'], result)
        return result

    def test_default_audit_and_selected_dry_run_issue_no_writes_or_network(self):
        before = self.business()
        schema = list(self.conn.execute('SELECT name FROM sqlite_master ORDER BY name'))
        self.conn.close()
        self.conn = repair.connect_database(self.path)
        changes = self.conn.total_changes
        with patch('socket.socket.connect', side_effect=AssertionError('repair must remain offline')):
            audit = repair.build_plan(self.conn)
            self.assertTrue(audit['audit_only'])
            self.assertFalse(audit['applicable'])
            with self.assertRaisesRegex(repair.RepairError, 'explicit_selected_video_ids_required'):
                repair.apply_plan(self.conn, audit, selected_video_ids=[1])
            plan = self.selected_plan()
            result = repair.apply_plan(self.conn, plan, selected_video_ids=[1])
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['would_apply_video_ids'], [1])
        self.assertEqual(self.conn.total_changes, changes)
        self.assertEqual(list(self.conn.execute('SELECT name FROM sqlite_master ORDER BY name')), schema)
        self.assertEqual(self.business(), before)
        with self.assertRaises(sqlite3.OperationalError):
            self.conn.execute("UPDATE videos SET actor_name='not permitted'")

    def test_selected_apply_replaces_only_approved_relations_and_keeps_real_joint_work(self):
        before_business = self.business()
        before_videos = {row['id']: dict(row) for row in self.conn.execute('SELECT * FROM videos')}
        plan = self.selected_plan()
        entry = plan['entries'][0]
        self.assertEqual([row['id'] for row in entry['before']['actors']], [3])
        self.assertEqual([row['id'] for row in entry['after']['actors']], [1, 2])
        with patch('socket.socket.connect', side_effect=AssertionError('repair must remain offline')):
            result = repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)
        self.assertEqual(result['applied_video_ids'], [1])
        self.assertEqual([tuple(row) for row in self.conn.execute('SELECT actor_id,is_primary FROM video_actors WHERE video_id=1 ORDER BY actor_id')], [(1, 1), (2, 0)])
        self.assertEqual([tuple(row) for row in self.conn.execute('SELECT studio_id,is_primary FROM video_studios WHERE video_id=1 ORDER BY studio_id')], [(1, 1), (2, 0)])
        self.assertEqual(tuple(self.conn.execute('SELECT actor_name,category FROM videos WHERE id=1').fetchone()), ('Main', 'Studio 1'))
        for row in self.conn.execute('SELECT * FROM videos'):
            after = dict(row)
            previous = before_videos[row['id']]
            for field in ('actor_name', 'category') if row['id'] == 1 else ():
                after.pop(field)
                previous.pop(field)
            self.assertEqual(after, previous)
        self.assertEqual(tuple(self.conn.execute('SELECT actor_id,is_primary FROM video_actors WHERE video_id=2').fetchone()), (3, 1))
        self.assertEqual(self.business(), before_business)
        event = self.conn.execute('SELECT * FROM source_history_repair_events').fetchone()
        self.assertEqual(event['plan_hash'], plan['plan_hash'])
        self.assertEqual(json.loads(event['before_json']), entry['before'])
        self.assertEqual(json.loads(event['after_json']), entry['after'])
        self.assertNotIn('magnet:', event['evidence_json'])
        repeated = repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)
        self.assertTrue(repeated['already_applied'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM source_history_repair_events').fetchone()[0], 1)

    def test_selection_must_be_explicit_and_match_the_reviewed_plan(self):
        plan = self.selected_plan()
        for values in (None, [], [2], [1, 2]):
            with self.subTest(values=values), self.assertRaisesRegex(repair.RepairError, 'explicit_selected_video_ids_required'):
                repair.apply_plan(self.conn, plan, selected_video_ids=values, dry_run=False)
        self.assertFalse(repair._exists(self.conn, 'source_history_repair_events'))

    def test_manual_unknown_or_unverified_observations_are_blocked(self):
        cases = ('manual', 'missing_cache', 'wrong_identity', 'unknown_actor', 'unknown_studio', 'missing_studio')
        for case in cases:
            with self.subTest(case=case):
                self.conn.execute('SAVEPOINT fixture')
                if case == 'manual':
                    self.conn.execute("UPDATE videos SET source='manual' WHERE id=1")
                elif case == 'missing_cache':
                    self.conn.execute('DELETE FROM source_detail_cache WHERE video_id=1')
                elif case == 'wrong_identity':
                    self.conn.execute("UPDATE source_detail_cache SET detail_json=json_set(detail_json,'$.identity.verified',0) WHERE video_id=1")
                elif case == 'unknown_actor':
                    self.save_observation(unknown_actor=True)
                elif case == 'unknown_studio':
                    self.save_observation(unknown_studio=True)
                else:
                    self.save_observation(studios=())
                plan = repair.build_plan(self.conn, [1])
                self.assertFalse(plan['applicable'])
                self.assertTrue(plan['entries'][0]['blockers'])
                self.conn.execute('ROLLBACK TO fixture')
                self.conn.execute('RELEASE fixture')

    def test_active_actor_scan_transfer_or_publish_lock_blocks_the_plan(self):
        mutations = (
            "INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('sync_actor','{\"name\":\"Other\"}','queued','now','now')",
            "INSERT INTO download_tasks(video_code,magnet,status) VALUES('tx001','sample','pending')",
            "UPDATE mdc_publish_gate SET owner_code='tx001'",
            "UPDATE videos SET mdc_status='ready_for_mdc' WHERE id=1",
        )
        for sql in mutations:
            with self.subTest(sql=sql):
                self.conn.execute('SAVEPOINT fixture')
                self.conn.execute(sql)
                self.assertFalse(repair.build_plan(self.conn, [1])['applicable'])
                self.conn.execute('ROLLBACK TO fixture')
                self.conn.execute('RELEASE fixture')

    def test_any_changed_video_relation_alias_resource_or_cache_invalidates_the_plan(self):
        mutations = (
            "UPDATE videos SET magnet='changed resource' WHERE id=1",
            "UPDATE video_actors SET is_primary=0 WHERE video_id=1",
            "INSERT INTO actor_source_aliases(name,actor_id,created_at) VALUES('Past name',1,'now')",
            "UPDATE actors SET canonical_actor_id=1 WHERE id=2",
            "UPDATE videos SET resource_staging_folder='/different/generation' WHERE id=1",
            "INSERT INTO download_tasks(video_code,magnet,status) VALUES('tx001','old task','failed')",
            "UPDATE source_detail_cache SET observed_at='2000-01-01T00:00:00+00:00' WHERE video_id=1",
        )
        for sql in mutations:
            with self.subTest(sql=sql):
                plan = self.selected_plan()
                self.conn.execute(sql)
                with self.assertRaisesRegex(repair.RepairError, 'precondition_changed'):
                    repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)
                # Reloading the fixture database makes each independent mutation
                # realistic without leaving a writer transaction open at apply.
                self.conn.execute("DELETE FROM download_tasks WHERE magnet='old task'")
                self.conn.execute("DELETE FROM actor_source_aliases WHERE name='Past name'")
                self.conn.execute('UPDATE actors SET canonical_actor_id=NULL WHERE id=2')
                self.conn.execute("UPDATE videos SET magnet=?,resource_staging_folder='/staging/tx001' WHERE id=1", ('magnet:?xt=urn:btih:' + f'{1:040X}',))
                self.conn.execute('UPDATE video_actors SET is_primary=1 WHERE video_id=1')
                self.save_observation()

    def test_time_expired_cache_and_expired_or_tampered_plan_are_rejected(self):
        observed = datetime.now(timezone.utc) - timedelta(hours=23, minutes=30)
        self.conn.execute('UPDATE source_detail_cache SET observed_at=? WHERE video_id=1', (observed.isoformat(),))
        plan = self.selected_plan()
        with patch('app.source_metadata.datetime') as date:
            date.fromisoformat.side_effect = datetime.fromisoformat
            date.now.return_value = datetime.now(timezone.utc) + timedelta(hours=2)
            with self.assertRaisesRegex(repair.RepairError, 'current_evidence_or_activity_blocked'):
                repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)
        expired = json.loads(json.dumps(plan))
        expired['created_at'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        expired['plan_hash'] = repair._hash({key: value for key, value in expired.items() if key != 'plan_hash'})
        with self.assertRaisesRegex(repair.RepairError, 'plan_expired'):
            repair.apply_plan(self.conn, expired, selected_video_ids=[1], dry_run=False)
        plan['entries'][0]['after']['actors'].append({'id': 3, 'name': 'Recommended', 'is_primary': 0})
        with self.assertRaisesRegex(repair.RepairError, 'plan_hash_mismatch'):
            repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)
        plan['plan_hash'] = repair._hash({key: value for key, value in plan.items() if key != 'plan_hash'})
        with self.assertRaisesRegex(repair.RepairError, 'plan_projection_changed'):
            repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)

    def test_batch_failure_rolls_back_all_relations_and_audit_rows(self):
        plan = self.selected_plan((1, 2))
        before = [dict(row) for row in self.conn.execute('SELECT * FROM video_actors ORDER BY video_id,actor_id')]
        self.conn.execute('''CREATE TRIGGER reject_second BEFORE INSERT ON video_studios
            WHEN NEW.video_id=2 BEGIN SELECT RAISE(ABORT,'fixture failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'fixture failure'):
            repair.apply_plan(self.conn, plan, selected_video_ids=[1, 2], dry_run=False)
        self.assertEqual([dict(row) for row in self.conn.execute('SELECT * FROM video_actors ORDER BY video_id,actor_id')], before)
        self.assertEqual(tuple(self.conn.execute('SELECT actor_name,category FROM videos WHERE id=1').fetchone()), ('Recommended', 'Studio 3'))
        self.assertFalse(repair._exists(self.conn, 'source_history_repair_events'))

    def test_concurrent_same_plan_has_one_application_and_one_idempotent_result(self):
        plan = self.selected_plan()
        barrier = threading.Barrier(2)
        def apply():
            conn = repair.connect_database(self.path, write=True)
            try:
                barrier.wait(timeout=5)
                return repair.apply_plan(conn, plan, selected_video_ids=[1], dry_run=False)
            finally:
                conn.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: apply(), range(2)))
        self.assertEqual(sum(bool(result.get('applied_video_ids')) for result in results), 1)
        self.assertEqual(sum(result.get('already_applied', False) for result in results), 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM source_history_repair_events').fetchone()[0], 1)

    def test_applied_result_cannot_replay_over_later_operator_changes(self):
        plan = self.selected_plan()
        repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)
        self.conn.execute("UPDATE videos SET actor_name='Operator edit' WHERE id=1")
        with self.assertRaisesRegex(repair.RepairError, 'applied_result_changed'):
            repair.apply_plan(self.conn, plan, selected_video_ids=[1], dry_run=False)
        self.assertEqual(self.conn.execute('SELECT actor_name FROM videos WHERE id=1').fetchone()[0], 'Operator edit')

    def test_cli_without_subcommand_is_read_only_inspection(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = repair.main(['--db', self.path])
        self.assertEqual(result, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['mode'], 'inspect')
        self.assertTrue(report['audit_only'])
        self.assertFalse(repair._exists(self.conn, 'source_history_repair_events'))


if __name__ == '__main__':
    unittest.main()
