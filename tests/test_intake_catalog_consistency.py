"""Catalog status and processing counts share the workbench's persisted view."""
import os
import tempfile
import unittest
from unittest.mock import patch

from app import api, database as db
from app.workbench import list_workbench


class IntakeCatalogConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'catalog.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date) VALUES(1,'合成艺人','https://example.test/actor',1,'all')")
            for i, (code, mdc, emby, linked) in enumerate([
                ('QA-CONFLICT', 'metadata_conflict', 1, True),
                ('QA-LEFTOVERS', 'success', 1, True),
                ('QA-COMPLETE', 'success', 1, True),
                ('QA-OUTSIDE', 'metadata_conflict', 1, False),
            ], 1):
                magnet = 'magnet:?xt=urn:btih:' + str(i).zfill(40)
                conn.execute("INSERT INTO videos(id,code,title,detail_url,actor_name,publish_time,magnet,download_status,mdc_status,in_emby) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (i, code, '合成作品', 'https://example.test/video/'+code, '合成艺人' if linked else '其他艺人', '2026-10-19', magnet, 'success', mdc, emby))
                if linked:
                    conn.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(?,1,1)', (i,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder) SELECT code,magnet,'success','/synthetic/staging' FROM videos WHERE code='QA-LEFTOVERS'")
            db.sync_collection_candidates(conn, 'QA-LEFTOVERS', [
                {'path': f'candidate-{i}.mp4', 'name': f'candidate-{i}.mp4', 'size': 200_000_000}
                for i in range(5)
            ])

    def tearDown(self):
        db.DB_PATH = self.original_path
        self.temp.cleanup()

    def catalog(self):
        return api.list_videos(actor=None, q=None, page=1, limit=30)['videos']

    def test_catalog_and_workbench_agree_for_imported_attention_items(self):
        workbench = list_workbench(scope='all', stage='all', q='', actor='', page=1, limit=30)
        states = {item['code']: item for item in workbench['items']}
        with patch('requests.sessions.Session.request', side_effect=AssertionError('remote request')):
            items = self.catalog()
        for item in items:
            state = states[item['code']]
            self.assertEqual(item['intake_stage'], state['stage'])
            self.assertEqual(item['intake_label'], state['label'])
            self.assertEqual(item['intake_group'], state['group'])
            self.assertEqual(item['intake_pending'], state['group'] != 'done')
        leftovers = next(item for item in items if item['code'] == 'QA-LEFTOVERS')
        self.assertEqual(leftovers['intake_counts']['leftover_candidate_count'], 5)
        self.assertTrue(leftovers['in_emby'])
        self.assertTrue(leftovers['intake_pending'])

    def test_dashboard_distinguishes_subscription_gaps_from_processing_work(self):
        stats = api.get_stats()
        self.assertEqual(stats['subscription_pending_videos'], 0)
        summary = stats['workbench_summary']
        self.assertEqual(summary['scope'], 'subscription')
        self.assertEqual(summary['pending'], 2)
        self.assertEqual(summary['attention'], 2)
        self.assertEqual(summary['in_emby_pending'], 2)
        self.assertEqual(summary['done'], 1)
        self.assertEqual(summary['all'], 3)

    def test_actor_profile_preserves_imported_count_and_exposes_pending_work(self):
        profile = api.actor_profile(actor_id=1, scope='all', stage='all', page=1, limit=12)
        self.assertEqual(profile['summary']['pending_total'], 0)
        self.assertEqual(profile['summary']['in_emby_total'], 3)
        self.assertEqual(profile['summary']['workbench_pending_total'], 2)
        self.assertEqual(profile['summary']['workbench_attention_total'], 2)
        self.assertEqual(profile['summary']['workbench_in_emby_pending_total'], 2)
        items = {item['code']: item for item in profile['videos']}
        self.assertEqual(items['QA-CONFLICT']['intake_stage'], 'metadata_conflict')
        self.assertEqual(items['QA-LEFTOVERS']['intake_stage'], 'leftovers')

    def test_reads_do_not_mutate_workflow_records(self):
        with db.get_db() as conn:
            before = [tuple(row) for row in conn.execute('SELECT * FROM videos ORDER BY id')]
        self.catalog()
        api.get_stats()
        api.actor_profile(actor_id=1, scope='all', stage='all', page=1, limit=12)
        with db.get_db() as conn:
            self.assertEqual(before, [tuple(row) for row in conn.execute('SELECT * FROM videos ORDER BY id')])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 0)

    def concurrent_conflict(self):
        """Commit the same change a worker may finish between read queries."""
        with db.get_db() as writer:
            writer.execute("UPDATE videos SET mdc_status='metadata_conflict' WHERE code='QA-COMPLETE'")

    def test_catalog_uses_one_read_snapshot_for_record_and_intake_status(self):
        annotate = api._intake_page_annotations
        def after_catalog_read(conn, ids):
            self.concurrent_conflict()
            return annotate(conn, ids)
        with patch.object(api, '_intake_page_annotations', side_effect=after_catalog_read):
            items = {item['code']: item for item in self.catalog()}
        self.assertEqual(items['QA-COMPLETE']['mdc_status'], 'success')
        self.assertEqual(items['QA-COMPLETE']['intake_stage'], 'complete')
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='QA-COMPLETE'").fetchone()[0], 'metadata_conflict')

    def test_actor_summary_and_intake_annotations_share_one_read_snapshot(self):
        annotate = api._intake_page_annotations
        def after_profile_read(conn, ids):
            self.concurrent_conflict()
            return annotate(conn, ids)
        with patch.object(api, '_intake_page_annotations', side_effect=after_profile_read):
            profile = api.actor_profile(actor_id=1, scope='all', stage='all', page=1, limit=12)
        items = {item['code']: item for item in profile['videos']}
        self.assertEqual(items['QA-COMPLETE']['mdc_status'], 'success')
        self.assertEqual(items['QA-COMPLETE']['intake_stage'], 'complete')
        self.assertEqual(profile['summary']['workbench_pending_total'], 2)

    def test_dashboard_workbench_summary_does_not_read_a_newer_worker_snapshot(self):
        summarize = api._intake_summary
        def after_dashboard_counts(conn, where='subscription_expected=1', params=()):
            self.concurrent_conflict()
            return summarize(conn, where, params)
        with patch.object(api, '_intake_summary', side_effect=after_dashboard_counts):
            stats = api.get_stats()
        self.assertEqual(stats['subscription_pending_videos'], 0)
        self.assertEqual(stats['workbench_summary']['pending'], 2)
        self.assertEqual(stats['workbench_summary']['done'], 1)

