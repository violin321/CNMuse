"""Multi-Magnet staging and explicit review; every external call is mocked."""
import base64
import os
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from fastapi import HTTPException
from app import database as db
from app import source_resources as resources
from app.api import CollectionReviewResolveModel, get_collection_review, refresh_collection_review, resolve_collection_review, push_video_download
from app.cd2_client import CD2Client
from app.jobs import execute_background_job


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040X}'


class SourceResourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'cd2_staging_folder': '/115/staging/{code}', 'cd2_dest_folder': '/115/library/{code}',
                            'scheduler_enabled': 'true', 'mdcng_enabled': 'true', 'mdcng_auto_trigger': 'true'})
        with db.get_db() as conn:
            self.video_id = conn.execute("""INSERT INTO videos(code,title,detail_url,actor_name,magnet,source)
                VALUES('test1','测试影片','https://example.test/test1','测试',?,'source')""", (magnet(1),)).lastrowid
            resources.sync_source_links(conn, self.video_id, [magnet(i) for i in range(1, 4)])

    def tearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def submit(self, results=None, **kwargs):
        with patch.object(CD2Client, 'add_offline_task', side_effect=results, return_value={'success': True}) as rpc:
            result = resources.submit_resources('test1', **kwargs)
        return result, rpc

    @staticmethod
    def landing(path, **kwargs):
        return {'success': True, 'candidates': [{'path': 'same.mp4', 'name': 'same.mp4', 'size': 200 * 1024**2}]}

    def review(self, **kwargs):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.landing):
            return resources.inspect_resources('test1', **kwargs)

    def test_extract_arbitrary_links_preserves_order_and_btih_dedup(self):
        for count in (3, 10, 61):
            with self.subTest(count=count):
                anchors = ''.join(f'<a href="{magnet(i)}&amp;dn=part">Magnet</a>' for i in range(1, count+1))
                b32 = base64.b32encode(bytes.fromhex(f'{1:040X}')).decode()
                soup = BeautifulSoup(f'<a href="{magnet(99)}">outside</a><div class="entry-content">{anchors}<a href="magnet:?xt=urn:btih:{b32}">duplicate</a></div>', 'html.parser')
                links = resources.extract_source_links(soup)
                self.assertEqual(len(links), count)
                self.assertEqual([CD2Client.magnet_identity(x['magnet']) for x in links], [CD2Client.magnet_identity(magnet(i)) for i in range(1,count+1)])
                self.assertIn('&dn=', links[0]['magnet'])

    def test_extract_does_not_use_page_links_without_a_body(self):
        soup = BeautifulSoup(f'<article class="resource-card"><a href="{magnet(99)}">recommendation</a></article>', 'html.parser')
        self.assertEqual(resources.extract_source_links(soup), [])

    def test_extract_requires_unambiguous_body_or_explicit_verified_scope(self):
        soup = BeautifulSoup(f'<div class="entry-content"><a href="{magnet(1)}">main</a></div>'
                             f'<aside><div class="entry-content"><a href="{magnet(99)}">recommendation</a></div></aside>', 'html.parser')
        self.assertEqual(resources.extract_source_links(soup), [])
        main = soup.select_one('.entry-content')
        links = resources.extract_source_links(main, verified_body=True)
        self.assertEqual([item['magnet'] for item in links], [magnet(1)])

    def test_schema_backfill_is_idempotent_and_preserves_tasks_statuses(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos(code,title,detail_url,magnet,mdc_status) VALUES('legacy','测试','https://example.test/legacy',?,'collection_review')", (magnet(8),))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('legacy',?,'success')", (magnet(8),))
            before = [tuple(r) for r in conn.execute('SELECT * FROM download_tasks')]
        db.init_db(); db.init_db()
        with db.get_db() as conn:
            self.assertEqual(len(resources.source_links(conn, 'legacy')), 1)
            self.assertEqual(len(resources.source_links(conn, 'test1')), 3)
            self.assertEqual(before, [tuple(r) for r in conn.execute('SELECT * FROM download_tasks')])
            self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='legacy'").fetchone()[0], 'collection_review')

    def test_reserves_all_before_rpc_and_uses_separate_folders(self):
        def check(**kwargs):
            with db.get_db() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM download_tasks WHERE video_code='test1'").fetchone()[0], 3)
                self.assertEqual(conn.execute("SELECT mdc_status FROM videos WHERE code='test1'").fetchone()[0], 'collection_review')
            return {'success': True}
        result, rpc = self.submit(check)
        self.assertEqual(result['submitted_count'], 3)
        folders = [c.kwargs['staging_override'] for c in rpc.call_args_list]
        self.assertEqual(len(set(folders)), 3)
        self.assertTrue(all(p.startswith(result['staging_folder']+'/resource-') for p in folders))
        self.assertTrue(all(c.kwargs['inject_nfo'] is False for c in rpc.call_args_list))
        self.assertEqual(self.submit(retry_failed=True)[1].call_count, 0)

    def test_failure_continues_and_retry_only_failed_resource(self):
        result, rpc = self.submit([{'success': True}, {'success': False, 'status': 'failed'}, {'success': True}])
        self.assertEqual(rpc.call_count, 3)
        self.assertFalse(result['success']); self.assertEqual(result['failed_count'], 1)
        again, rpc = self.submit(retry_failed=True)
        self.assertEqual(rpc.call_count, 1)
        self.assertEqual(rpc.call_args.kwargs['magnet'], magnet(2))
        self.assertTrue(again['success'])

    def test_rpc_exception_preserves_intent_and_blocks_same_and_cross_video_replay(self):
        result, rpc = self.submit([{'success': True}, RuntimeError('remote accepted then disconnected'), {'success': True}])
        self.assertEqual(rpc.call_count, 3)
        self.assertFalse(result['success'])
        self.assertTrue(result['partial'])
        self.assertEqual((result['submitted_count'], result['failed_count'], result['pending_count']), (2, 0, 1))
        self.assertIn('结果待核查', result['error'])
        with db.get_db() as conn:
            task = dict(conn.execute('SELECT * FROM download_tasks WHERE magnet=?', (magnet(2),)).fetchone())
            member = dict(conn.execute('SELECT * FROM video_resource_members WHERE task_id=?', (task['id'],)).fetchone())
        self.assertEqual((task['status'], member['state']), ('pending', 'pending'))
        self.assertIn('本地预留保护保留', task['error_message'])
        self.assertNotIn('disconnected', task['error_message'])
        again, rpc = self.submit(retry_failed=True)
        rpc.assert_not_called()
        self.assertFalse(again['success'])
        self.assertEqual(again['pending_count'], 1)
        with self.assertRaises(ValueError):
            self.review(require_ready=True)
        with db.get_db() as conn:
            other_id = conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,source)
                VALUES('other','其他影片','https://example.test/other',?,'source')""", (magnet(2),)).lastrowid
            resources.sync_source_links(conn, other_id, [magnet(2), magnet(4)])
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}) as rpc:
            resources.submit_resources('other', retry_failed=True)
        self.assertEqual([call.kwargs['magnet'] for call in rpc.call_args_list], [magnet(4)])
        self.assertEqual(resources.resource_snapshot('other')['resources'][0]['status'], 'shared')
        with db.get_db() as conn:
            protected = conn.execute('SELECT id,status FROM download_tasks WHERE magnet=?', (magnet(2),)).fetchall()
        self.assertEqual([tuple(row) for row in protected], [(task['id'], 'pending')])

    def test_process_interruption_keeps_all_reserved_resources_after_recovery(self):
        class ProcessInterrupted(BaseException):
            pass
        with patch.object(CD2Client, 'add_offline_task', side_effect=ProcessInterrupted):
            with self.assertRaises(ProcessInterrupted):
                resources.submit_resources('test1')
        with db.get_db() as conn:
            before = [tuple(row) for row in conn.execute('SELECT id,status FROM download_tasks ORDER BY id')]
        self.assertEqual([status for _id, status in before], ['pending'] * 3)
        db.recover_stale_background_jobs()
        result, rpc = self.submit(retry_failed=True)
        rpc.assert_not_called()
        self.assertFalse(result['success'])
        self.assertEqual((result['status'], result['pending_count']), ('pending', 3))
        with db.get_db() as conn:
            self.assertEqual([tuple(row) for row in conn.execute('SELECT id,status FROM download_tasks ORDER BY id')], before)
            self.assertEqual(conn.execute("SELECT download_status FROM videos WHERE code='test1'").fetchone()[0], 'pending')

    def test_selected_retry_does_not_submit_other_failed_members(self):
        self.submit([{'success': False}]*3)
        item = resources.resource_snapshot('test1')['resources'][1]
        _, rpc = self.submit(retry_failed=True, only_link_id=item['id'])
        self.assertEqual(rpc.call_count, 1)
        self.assertEqual(rpc.call_args.kwargs['magnet'], magnet(2))

    def test_accepted_single_root_adopted_without_resubmission(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder) VALUES('test1',?,'success','/115/staging/test1','/115/library/test1')", (magnet(1),))
        result, rpc = self.submit()
        self.assertEqual(result['staging_folder'], '/115/staging/test1')
        self.assertEqual(rpc.call_count, 2)
        own = resources.resource_snapshot('test1')['resources'][0]
        self.assertEqual(own['staging_folder'], '/115/staging/test1')
        def landing(path, **kwargs):
            result = self.landing(path)
            if path == '/115/staging/test1':
                result['candidates'] += [{'path': r['staging_folder'].split('/115/staging/test1/')[1]+'/same.mp4', 'size': 200*1024**2} for r in resources.resource_snapshot('test1')['resources'][1:]]
            return result
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=landing):
            review = resources.inspect_resources('test1', require_ready=True)
        self.assertEqual(review['candidate_count'], 3)

    def test_other_video_protection_and_superseded_hashes_not_resubmitted(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder) VALUES('other',?,'superseded','/115/staging/other')", (magnet(2),))
        _, rpc = self.submit()
        self.assertEqual(rpc.call_count, 2)
        snapshot = resources.resource_snapshot('test1')
        self.assertEqual(snapshot['resources'][1]['status'], 'shared')
        self.assertFalse(self.review()['resources_ready'])
        resources.set_resource_included('test1', snapshot['resources'][1]['id'], False)
        self.assertTrue(self.review()['resources_ready'])

    def test_partial_landing_blocks_confirmation_and_exclusion_keeps_tasks(self):
        self.submit()
        snapshot = resources.resource_snapshot('test1')
        missing = snapshot['resources'][1]
        def landing(path, **kwargs):
            return {'success': True, 'candidates': []} if path == missing['staging_folder'] else self.landing(path)
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=landing):
            with self.assertRaises(ValueError):
                resources.inspect_resources('test1', require_ready=True)
        resources.set_resource_included('test1', missing['id'], False)
        review = self.review(require_ready=True)
        self.assertEqual(review['candidate_count'], 2)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 3)
        with self.assertRaises(ValueError):
            self.review(require_ready=True, archive=True)

    def test_newly_discovered_fourth_link_blocks_and_can_be_excluded(self):
        self.submit()
        with db.get_db() as conn:
            resources.sync_source_links(conn, self.video_id, [magnet(4)])
        review = self.review()
        self.assertEqual(len(review['resources']), 4)
        self.assertFalse(review['resources_ready'])
        new = next(r for r in review['resources'] if r['identity'] == CD2Client.magnet_identity(magnet(4)))
        resources.set_resource_included('test1', new['link_id'], False)
        self.assertTrue(self.review()['resources_ready'])
        _, rpc = self.submit()
        self.assertEqual(rpc.call_count, 0)

    def test_review_keeps_same_names_as_distinct_paths(self):
        self.submit()
        review = self.review(require_ready=True)
        self.assertEqual(review['candidate_count'], 3)
        self.assertEqual(len({c['path'] for c in review['candidates']}), 3)

    def test_api_checks_allowed_paths_and_pins_resume_snapshot(self):
        self.submit()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.landing):
            review = refresh_collection_review('test1')
            with self.assertRaises(HTTPException) as exc:
                resolve_collection_review('test1', CollectionReviewResolveModel(action='single', candidate_path='outside.mp4', review_revision=review['review_revision']))
            self.assertEqual(exc.exception.status_code, 409)
            path = review['candidates'][0]['path']
            queued = resolve_collection_review('test1', CollectionReviewResolveModel(action='single', candidate_path=path, review_revision=review['review_revision']))
        with db.get_db() as conn:
            import json
            payload = json.loads(conn.execute('SELECT payload FROM background_jobs WHERE id=?', (queued['job_id'],)).fetchone()[0])
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('must allow moved files on resume')):
            resources.assert_review_ready('test1', payload)
        with patch.object(CD2Client, 'publish_staged_video', return_value={'success': True, 'main_video': 'test.mp4'}) as publish:
            result = execute_background_job('resolve_collection_main_video', payload)
        self.assertTrue(result['success'])
        self.assertEqual(publish.call_args.args[0], resources.resource_snapshot('test1')['batch']['root'])
        self.assertEqual(publish.call_args.kwargs['selected_path'], path)

    def test_get_preserves_multi_link_snapshot_and_invalidates_changed_inclusion(self):
        self.submit()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.landing):
            refreshed = refresh_collection_review('test1')
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET cannot scan')):
            saved = get_collection_review('test1')
        self.assertEqual(saved, refreshed)
        self.assertEqual(len(saved['resources']), 3)
        self.assertEqual([item['resource_number'] for item in saved['candidates']], [1, 2, 3])
        resources.set_resource_included('test1', saved['resources'][1]['link_id'], False)
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET cannot scan')):
            stale = get_collection_review('test1')
        self.assertTrue(stale['needs_refresh'])
        self.assertFalse(stale['resources_ready'])
        self.assertEqual(stale['candidates'], [])

    def test_multi_link_approval_and_worker_reject_changed_resource_inclusion(self):
        self.submit()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.landing):
            shown = refresh_collection_review('test1')
        selection = CollectionReviewResolveModel(action='single', candidate_path=shown['candidates'][0]['path'],
                                                review_revision=shown['review_revision'])
        queued = resolve_collection_review('test1', selection)
        with db.get_db() as conn:
            import json
            payload = json.loads(conn.execute('SELECT payload FROM background_jobs WHERE id=?', (queued['job_id'],)).fetchone()[0])
            conn.execute('UPDATE video_resource_members SET included=0 WHERE video_code=? AND link_id=?', ('test1',shown['resources'][1]['link_id']))
        with self.assertRaises(HTTPException) as blocked:
            resolve_collection_review('test1', selection)
        self.assertEqual(blocked.exception.status_code, 409)
        with patch.object(CD2Client, 'publish_staged_video') as publish:
            with self.assertRaises(ValueError):
                execute_background_job('resolve_collection_main_video', payload)
        publish.assert_not_called()

    def test_queued_revision_changes_rejected_and_excluded_paths_forbidden(self):
        self.submit()
        review = self.review(require_ready=True)
        payload = {**resources.review_payload(review), 'candidate_path': review['candidates'][0]['path']}
        with db.get_db() as conn:
            resources.sync_source_links(conn, self.video_id, [magnet(4)])
        with self.assertRaisesRegex(ValueError, '已变化'):
            resources.assert_review_ready('test1', payload)
        payload['candidate_path'] = 'forged.mp4'
        with self.assertRaises(ValueError):
            resources.validate_selection(review, [payload['candidate_path']])

    def test_archive_updates_every_member_location(self):
        self.submit()
        snapshot = resources.resource_snapshot('test1')
        with db.get_db() as conn:
            resources.finish_review(conn, 'test1', archived=True, target_folder='/115/collections/test1')
        after = resources.resource_snapshot('test1')
        self.assertEqual(after['batch']['root'], '/115/collections/test1')
        self.assertEqual(after['batch']['state'], 'archived')
        self.assertTrue(all(r['staging_folder'].startswith('/115/collections/test1/') for r in after['resources']))
        self.assertEqual([r['task_id'] for r in snapshot['resources']], [r['task_id'] for r in after['resources']])

    def test_default_push_routes_all_links_but_manual_override_stays_single(self):
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}) as rpc:
            push_video_download('test1')
        self.assertEqual(rpc.call_count, 3)

    def test_job_reports_partial_failure_as_failed(self):
        with patch.object(CD2Client, 'add_offline_task', side_effect=[{'success': True}, {'success': False}, {'success': True}]):
            result = execute_background_job('push_source_resources', {'code': 'test1'})
        self.assertFalse(result['success']); self.assertTrue(result['partial'])
        self.assertIn('失败 1 条', result['error'])

    def test_local_review_blocks_automatic_organizer(self):
        self.submit()
        with patch.object(CD2Client, 'publish_staged_video') as publish:
            with self.assertRaises(ValueError):
                execute_background_job('organize_video', {'code': 'test1'})
        publish.assert_not_called()

    def test_more_than_fifty_links_all_submit_without_part_limit(self):
        with db.get_db() as conn:
            resources.sync_source_links(conn, self.video_id, [magnet(i) for i in range(1,62)])
        result, rpc = self.submit()
        self.assertEqual(result['resource_count'], 61)
        self.assertEqual(rpc.call_count, 61)

    def test_queued_transfer_blocks_manual_primary_change(self):
        from app.api import update_video_magnet, VideoMagnetUpdateModel
        db.enqueue_background_job('push_source_resources', {'code':'test1'}, dedupe_key='push_video:test1')
        with self.assertRaises(HTTPException) as exc:
            update_video_magnet('test1', VideoMagnetUpdateModel(magnet=magnet(9)))
        self.assertEqual(exc.exception.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT magnet FROM videos WHERE code='test1'").fetchone()[0], magnet(1))
