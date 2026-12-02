"""Persist source decisions by observation generation, never by a reused link."""
from datetime import datetime, timedelta
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import database as db
from app import source_review
from app.api import app
from app.cd2_client import CD2Client
from app.resource_replacement import replace_resource, replacement_context
from app.security import SESSION_COOKIE_NAME, create_control_session
from app.source_resources import sync_source_links


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040X}'


class SourceDecisionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'base_url': 'https://example.test', 'cd2_staging_folder': '/115/staging/{code}',
                            'cd2_dest_folder': '/115/library/{code}', 'scheduler_enabled': 'true',
                            'mdcng_enabled': 'true', 'mdcng_auto_trigger': 'true'})
        with db.get_db() as conn:
            self.video_id = conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,source)
                VALUES('test1','测试作品','https://example.test/video/test1/',?,'source')""", (magnet(1),)).lastrowid
            sync_source_links(conn, self.video_id, [magnet(1)])
        self.env = patch.dict(os.environ, {'CNMUSE_USERNAME': 'source-lifecycle', 'CNMUSE_PASSWORD': 'test-only-password'})
        self.env.start()
        self.scheduler = patch('app.api.start_scheduler')
        self.scheduler.start()
        self.client = TestClient(app)
        self.client.__enter__()
        self.client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
        self.headers = {'Origin': 'http://testserver'}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.scheduler.stop()
        self.env.stop()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def observe(self, numbers, **kwargs):
        with db.get_db() as conn:
            return source_review.record_observation(conn, 'test1', [magnet(n) for n in numbers], **kwargs)

    def context(self):
        response = self.client.get('/api/videos/test1/source-resources')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['source_review']

    def keep(self, context):
        response = self.client.post('/api/videos/test1/source-resources/source-decision',
                                    json={'source_revision': context['source_revision'], 'decision': 'keep_primary',
                                          'note': '已核对，保留原资源'}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['source_review']

    def business(self):
        with db.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('videos', 'download_tasks', 'collection_candidates')}

    def workbench(self):
        response = self.client.get('/api/workbench', params={'scope': 'all', 'stage': 'all', 'q': 'test1'})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_keep_primary_closes_only_this_generation_and_unchanged_refresh_stays_closed(self):
        now = datetime.now()
        self.observe([2], now=now)
        before = self.business()
        current = self.context()
        self.assertTrue(current['source_decision_pending'])
        self.assertEqual(self.workbench()['items'][0]['source_change_pending_count'], 1)
        decided = self.keep(current)
        self.assertFalse(decided['source_decision_pending'])
        self.assertEqual(decided['source_decision']['decision'], 'keep_primary')
        self.assertEqual(self.workbench()['items'][0]['source_change_pending_count'], 0)
        self.observe([2], now=now + timedelta(minutes=1))
        refreshed = self.context()
        self.assertEqual(refreshed['source_generation'], current['source_generation'])
        self.assertFalse(refreshed['source_decision_pending'])
        self.assertEqual(self.business(), before)

    def test_source_change_and_return_do_not_reuse_prior_decision_even_at_same_timestamp(self):
        now = datetime.now()
        self.observe([2], now=now)
        old = self.context()
        self.keep(old)
        self.observe([3], now=now)
        middle = self.context()
        self.assertTrue(middle['source_decision_pending'])
        self.observe([2], now=now)
        returned = self.context()
        self.assertGreater(returned['source_generation'], old['source_generation'])
        self.assertTrue(returned['source_decision_pending'])
        response = self.client.post('/api/videos/test1/source-resources/source-decision',
                                    json={'source_revision': old['source_revision'], 'decision': 'keep_primary'},
                                    headers=self.headers)
        self.assertEqual(response.status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_change_decisions').fetchone()[0], 1)

    def test_primary_change_and_return_invalidates_source_decision(self):
        self.observe([3])
        old = self.context()
        self.keep(old)
        for number in (2, 1):
            changed = self.client.patch('/api/videos/test1/magnet', json={'magnet': magnet(number), 'auto_transfer': False}, headers=self.headers)
            self.assertEqual(changed.status_code, 200, changed.text)
        current = self.context()
        self.assertGreater(current['source_generation'], old['source_generation'])
        self.assertTrue(current['source_decision_pending'])
        self.assertIsNone(current['source_decision'])

    def test_new_links_with_original_still_present_are_a_separate_current_decision(self):
        self.observe([1, 2])
        current = self.context()
        self.assertTrue(current['source_decision_pending'])
        self.keep(current)
        self.observe([1])
        self.assertFalse(self.context()['source_decision_pending'])
        self.observe([1, 2])
        self.assertTrue(self.context()['source_decision_pending'])

    def test_failed_periodic_read_does_not_reopen_an_unchanged_verified_generation(self):
        self.observe([1, 2])
        current = self.context()
        self.keep(current)
        self.observe([], state='network_error')
        failed = self.context()
        self.assertEqual(failed['source_generation'], current['source_generation'])
        self.assertFalse(failed['source_decision_pending'])
        self.assertFalse(failed['can_transfer'])
        self.observe([1, 2])
        recovered = self.context()
        self.assertEqual(recovered['source_generation'], current['source_generation'])
        self.assertFalse(recovered['source_decision_pending'])

    def test_completed_source_check_reports_no_unresolved_review_for_same_page(self):
        self.observe([2])
        current = self.context()
        self.keep(current)
        response = Mock(is_redirect=False, status_code=200)
        response.iter_content.return_value = [(
            '<html><head><link rel="canonical" href="https://example.test/video/test1/"></head>'
            '<body class="single postid-101"><article class="entry post-101">'
            '<header class="entry-header"><h1>Synthetic source</h1></header>'
            f'<div class="entry-content"><a href="{magnet(2)}">资源</a></div></article></body></html>'
        ).encode()]
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        session = Mock()
        session.get.return_value = response
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        with patch('app.source_review.requests.Session', return_value=session):
            result = source_review.check_source_page('test1')
        self.assertFalse(result['review_required'])
        self.assertEqual(self.context()['source_generation'], current['source_generation'])

    def test_accepted_supplement_records_the_same_generation_before_rpc(self):
        self.observe([2])
        current = self.context()
        queued = self.client.post('/api/videos/test1/source-resources/supplements',
            json={'confirm_source_change': True, 'source_revision': current['source_revision']}, headers=self.headers)
        self.assertEqual(queued.status_code, 200, queued.text)
        def remote(**kwargs):
            with db.get_db() as conn:
                stored = conn.execute('SELECT decision,generation FROM source_change_decisions').fetchone()
                self.assertEqual(tuple(stored), ('supplement', current['source_generation']))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM supplement_members WHERE status='pending'").fetchone()[0], 1)
            return {'success': True}
        from app.jobs import process_one_background_job
        with patch.object(CD2Client, 'add_offline_task', side_effect=remote) as rpc:
            result = process_one_background_job()
        self.assertTrue(result['success'], result)
        rpc.assert_called_once()
        after = self.context()
        self.assertFalse(after['source_decision_pending'])
        self.assertEqual(after['source_decision']['decision'], 'supplement')

    def accepted_supplement(self):
        self.observe([1, 2])
        current = self.context()
        queued = self.client.post('/api/videos/test1/source-resources/supplements',
            json={'confirm_source_change': True, 'source_revision': current['source_revision']}, headers=self.headers)
        self.assertEqual(queued.status_code, 200, queued.text)
        from app.jobs import process_one_background_job
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}) as rpc:
            result = process_one_background_job()
        self.assertTrue(result['success'], result)
        rpc.assert_called_once()
        from app.supplemental_resources import snapshot
        return snapshot('test1')

    def reviewed_supplement(self, decision='parts', paths=None):
        current = self.accepted_supplement()
        paths = paths or ['one.mp4', 'two.mp4']
        member = current['resources'][0]
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value={
                'success': True, 'candidates': [{'path': path, 'size': 200_000_000} for path in paths]}):
            reviewed = self.client.patch('/api/videos/test1/source-resources/supplements/' + str(member['id']),
                json={'revision': current['revision'], 'decision': decision, 'selected_paths': paths}, headers=self.headers)
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        finished = self.client.post('/api/videos/test1/source-resources/supplements/finish',
            json={'revision': reviewed.json()['revision']}, headers=self.headers)
        self.assertEqual(finished.status_code, 200, finished.text)
        return finished.json()

    def completed_publication(self, current, *, paths, state='library_confirmed', kind='supplement', suffix='one'):
        member_id = current['resources'][0]['id']
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            conn.execute('''INSERT INTO supplement_publications
                (id,video_id,batch_id,request_key,revision,kind,layout,state,manifest,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'parts',?,?,?,?)''',
                ('plan-' + suffix, self.video_id, current['batch']['id'], 'request-' + suffix, 'revision', kind,
                 state, json.dumps({'selection': [{'member_id': member_id, 'path': path} for path in paths]}), now, now))

    def supplement_business(self):
        with db.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('videos', 'supplement_batches', 'supplement_members',
                                  'supplement_publications', 'source_change_decisions', 'download_tasks')}

    def test_direct_primary_change_preserves_an_accepted_open_supplement_without_main_task(self):
        self.accepted_supplement()
        for status in ('pending', 'success', 'uncertain', 'rejected'):
            with self.subTest(status=status):
                with db.get_db() as conn:
                    conn.execute('UPDATE supplement_members SET status=?', (status,))
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)
                before = self.supplement_business()
                with patch.object(CD2Client, 'add_offline_task') as rpc:
                    changed = self.client.patch('/api/videos/test1/magnet',
                        json={'magnet': magnet(3), 'auto_transfer': False}, headers=self.headers)
                self.assertEqual(changed.status_code, 409, changed.text)
                self.assertIn('补充', changed.json()['detail'])
                self.assertEqual(self.supplement_business(), before)
                rpc.assert_not_called()
        same = self.client.patch('/api/videos/test1/magnet',
            json={'magnet': magnet(1), 'auto_transfer': False}, headers=self.headers)
        self.assertEqual(same.status_code, 200, same.text)

    def test_reviewed_supplement_protects_every_unpublished_file_then_releases_completed_history(self):
        current = self.reviewed_supplement()
        for completed_paths in ([], ['one.mp4']):
            with self.subTest(completed_paths=completed_paths):
                if completed_paths:
                    self.completed_publication(current, paths=completed_paths)
                before = self.supplement_business()
                changed = self.client.patch('/api/videos/test1/magnet',
                    json={'magnet': magnet(3), 'auto_transfer': False}, headers=self.headers)
                self.assertEqual(changed.status_code, 409, changed.text)
                self.assertEqual(self.supplement_business(), before)
        self.completed_publication(current, paths=['two.mp4'], suffix='two')
        released = self.client.patch('/api/videos/test1/magnet',
            json={'magnet': magnet(3), 'auto_transfer': False}, headers=self.headers)
        self.assertEqual(released.status_code, 200, released.text)

    def test_completed_nonpublishable_supplement_does_not_permanently_lock_the_primary(self):
        current = self.reviewed_supplement(decision='duplicate', paths=['one.mp4'])
        before = current['resources']
        released = self.client.patch('/api/videos/test1/magnet',
            json={'magnet': magnet(3), 'auto_transfer': False}, headers=self.headers)
        self.assertEqual(released.status_code, 200, released.text)
        from app.supplemental_resources import snapshot
        self.assertEqual(snapshot('test1')['resources'], before)

    def test_published_files_awaiting_library_confirmation_protect_the_primary(self):
        current = self.reviewed_supplement()
        self.completed_publication(current, paths=['one.mp4', 'two.mp4'], state='files_published')
        before = self.supplement_business()
        changed = self.client.patch('/api/videos/test1/magnet',
            json={'magnet': magnet(3), 'auto_transfer': False}, headers=self.headers)
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(self.supplement_business(), before)
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='library_confirmed'")
        released = self.client.patch('/api/videos/test1/magnet',
            json={'magnet': magnet(3), 'auto_transfer': False}, headers=self.headers)
        self.assertEqual(released.status_code, 200, released.text)

    def test_a_newer_confirmed_replacement_releases_an_older_unconfirmed_generation(self):
        current = self.reviewed_supplement()
        self.completed_publication(current, paths=['one.mp4', 'two.mp4'],
            state='files_published', kind='replace', suffix='old')
        self.completed_publication(current, paths=['one.mp4', 'two.mp4'],
            state='library_confirmed', kind='replace', suffix='new')
        released = self.client.patch('/api/videos/test1/magnet',
            json={'magnet': magnet(3), 'auto_transfer': False}, headers=self.headers)
        self.assertEqual(released.status_code, 200, released.text)

    def test_schema_upgrade_and_reinitialization_preserve_old_evidence_and_decisions(self):
        self.observe([2])
        with db.get_db() as conn:
            conn.execute('DROP TRIGGER source_review_primary_changed')
            conn.execute('ALTER TABLE source_page_checks DROP COLUMN review_generation')
            conn.execute("UPDATE source_page_checks SET review_note='原有人工证据'")
        db.init_db()
        current = self.context()
        self.assertEqual(current['source_generation'], 1)
        self.keep(current)
        db.init_db()
        self.assertFalse(self.context()['source_decision_pending'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT review_note FROM source_page_checks').fetchone()[0], '原有人工证据')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_change_decisions').fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='source_review_primary_changed'").fetchone()[0], 1)

    def test_observation_cannot_roll_back_a_concurrent_primary_epoch_and_revive_approval(self):
        self.observe([3])
        current = self.context()
        self.keep(current)
        from app import source_resources
        actual_sync = source_resources.sync_source_links
        writer_committed = False
        def change_primary():
            writer = sqlite3.connect(db.DB_PATH, timeout=0)
            try:
                writer.execute('BEGIN IMMEDIATE')
                for number in (2, 1):
                    writer.execute("UPDATE videos SET magnet=? WHERE code='test1'", (magnet(number),))
                writer.commit()
            finally:
                writer.close()
        def race(conn, video_id, links):
            nonlocal writer_committed
            try:
                change_primary()
                writer_committed = True
            except sqlite3.OperationalError as exc:
                self.assertIn('locked', str(exc).lower())
            return actual_sync(conn, video_id, links)
        with patch.object(source_resources, 'sync_source_links', side_effect=race):
            self.observe([3])
        # With an observation write reservation the competing writer waits;
        # run its already requested changes as soon as that reservation ends.
        if not writer_committed:
            change_primary()
        after = self.context()
        self.assertGreater(after['source_generation'], current['source_generation'])
        self.assertTrue(after['source_decision_pending'])
        self.assertIsNone(after['source_decision'])

    def test_stale_deferred_read_transaction_cannot_fall_back_and_save_old_evidence(self):
        self.observe([3])
        observer = sqlite3.connect(db.DB_PATH, timeout=0)
        observer.row_factory = sqlite3.Row
        try:
            observer.execute('BEGIN')
            observer.execute('SELECT * FROM source_page_checks').fetchone()
            with db.get_db() as writer:
                for number in (2, 1):
                    writer.execute("UPDATE videos SET magnet=? WHERE code='test1'", (magnet(number),))
            with self.assertRaises(sqlite3.OperationalError):
                source_review.record_observation(observer, 'test1', [magnet(3)])
            observer.rollback()
        finally:
            observer.close()
        self.assertEqual(self.context()['source_generation'], 3)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_page_check_history').fetchone()[0], 1)

    def test_source_decision_requires_csrf_exact_revision_and_a_known_decision(self):
        self.observe([2])
        current = self.context()
        endpoint = '/api/videos/test1/source-resources/source-decision'
        body = {'source_revision': current['source_revision'], 'decision': 'keep_primary'}
        self.assertEqual(self.client.post(endpoint, json=body, headers={'Origin': 'https://untrusted.test'}).status_code, 403)
        self.assertEqual(self.client.post(endpoint, json={**body, 'decision': 'adopt_primary'}, headers=self.headers).status_code, 422)
        self.observe([3])
        self.assertEqual(self.client.post(endpoint, json=body, headers=self.headers).status_code, 409)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_change_decisions').fetchone()[0], 0)

    def test_library_attention_filters_follow_current_decisions_and_current_links(self):
        cases = [
            ('conflict', [2], {}),
            ('missing', [], {}),
            ('redirect', [1], {'state': 'redirect', 'final_url': 'https://example.test/video/other/'}),
            ('new_links', [1, 2], {}),
        ]
        for attention, links, options in cases:
            with self.subTest(attention=attention):
                self.observe(links, **options)
                before = self.client.get('/api/videos', params={'resource_attention': attention}).json()
                self.assertEqual(before['total'], 1)
                self.keep(self.context())
                after = self.client.get('/api/videos', params={'resource_attention': attention}).json()
                self.assertEqual(after['total'], 0)
                self.assertEqual(after['videos'], [])
        self.observe([1])
        with db.get_db() as conn:
            self.assertGreater(conn.execute('SELECT new_link_count FROM source_page_checks').fetchone()[0], 0)
        historical = self.client.get('/api/videos', params={'resource_attention': 'new_links'}).json()
        self.assertEqual(historical['total'], 0)

    def test_retained_candidates_remain_reachable_from_original_film_after_replacement(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET download_status='success',mdc_status='collection_review' WHERE code='test1'")
            conn.execute("""INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder)
                VALUES('test1',?,'success','/115/staging/test1','/115/library/test1')""", (magnet(1),))
            db.sync_collection_candidates(conn, 'test1', [{'path': 'old.mp4', 'name': 'old.mp4', 'size': 200_000_000}])
        replacement = replace_resource('test1', magnet=magnet(2), revision=replacement_context('test1')['revision'], confirmed=True)
        self.assertTrue(replacement['success'])
        with patch.object(CD2Client, 'inspect_main_video_candidates') as rpc:
            shared_response = self.client.get('/api/videos/test1/shared-resource')
        self.assertEqual(shared_response.status_code, 200, shared_response.text)
        rpc.assert_not_called()
        shared = shared_response.json()
        old_sources = [source for source in shared['related_videos'] if source.get('resource_id')]
        self.assertEqual(len(old_sources), 1)
        self.assertTrue(old_sources[0]['has_staging'])
        self.assertEqual(shared['candidates'][0]['resource_id'], old_sources[0]['resource_id'])
        self.assertEqual(shared['candidates'][0]['candidate_path'], 'old.mp4')
        self.assertTrue(shared['candidates'][0]['retained'])
        current = self.workbench()['items'][0]
        self.assertEqual(current['retained_candidate_count'], 1)
        self.assertEqual(current['leftover_candidate_count'], 1)
        candidate = shared['candidates'][0]
        ignored = self.client.post('/api/videos/test1/collection-leftovers/' + str(candidate['id']) + '/ignore',
                                   params={'resource_id': candidate['resource_id']}, headers=self.headers)
        self.assertEqual(ignored.status_code, 200, ignored.text)
        after = self.workbench()['items'][0]
        self.assertEqual(after['retained_candidate_count'], 0)
        self.assertEqual(after['leftover_candidate_count'], 0)


if __name__ == '__main__':
    unittest.main()
