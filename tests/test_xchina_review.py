"""Durable human matching decisions are strictly separate from media state."""
import json
import os
import re
import tempfile
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import database as db
from app.api import app, ActorExternalReferenceModel, update_actor_external_reference
from app.jobs import process_one_background_job
from app.security import clear_login_rate_limits
from app.xchina_service import queue_external, external_state, review_match, ReviewConflict
from test_xchina_integration import listing, URL

TITLE = '城市图书馆之旅'


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'test.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url,xchina_url,xchina_aliases) VALUES(1,'测试艺人','https://example.test/a',?,'[\"小林\"]')", (URL,))
            conn.execute("INSERT INTO actors(id,name,tag_url) VALUES(2,'另一艺人','https://example.test/b')")
            for id_, name in ((1,'测试艺人'), (2,'另一艺人'), (3,'另一艺人')):
                conn.execute('INSERT INTO videos(id,code,title,actor_name,in_emby,detail_url) VALUES(?,?,?,?,?,?)',
                             (id_, f'tx{1000+id_}', TITLE, name, id_ == 2, f'https://example.test/v{id_}'))
            # Shared work: not the primary name but explicitly linked to this actor.
            conn.execute('INSERT INTO video_actors(video_id,actor_id) VALUES(3,1)')

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def scan(self, title=None, pager=True):
        # Confirming a match now schedules a durable screenshot prefetch. Keep
        # the fixture's page-scan helper focused on scan behavior by completing
        # that idempotent auxiliary job before queuing the next scan.
        while True:
            with db.get_db() as conn:
                queued = conn.execute(
                    "SELECT job_type FROM background_jobs WHERE status='queued' ORDER BY id LIMIT 1"
                ).fetchone()
            if not queued or queued['job_type'] != 'xchina_screenshot':
                break
            with patch('app.xchina_screenshots.screenshot_bytes', return_value=b'cached-jpeg'):
                self.assertTrue(process_one_background_job()['success'])
        queue_external(1, 'scan')
        soup = listing(1, 1, [title or '小林 ' + TITLE], ['work'])
        if not pager: soup.select_one('.pager').decompose()
        with patch('app.xchina_service.fetch_page', return_value=soup):
            self.assertTrue(process_one_background_job()['success'])
        return external_state(1, filter_by='all')

    def payload(self, work=None, video_id=1, action='confirm'):
        state = external_state(1, filter_by='all')
        work = work or state['works'][0]
        candidates = work['candidates'] + work['rejected_candidates'] + ([work['local_video']] if work['local_video'] else [])
        candidate = next(item for item in candidates if item['id'] == video_id)
        return dict(actor_id=1, scan_id=state['scan']['id'], work_url=work['url'], video_id=video_id, action=action, review_token=candidate['review_token'])

    def business_snapshot(self):
        with db.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                    for table in ('actors','videos','video_actors','download_tasks','background_jobs','actor_external_profiles','actor_external_scans','actor_external_works')}

    def test_same_actor_only_and_shared_films_are_eligible(self):
        state = self.scan()
        self.assertEqual(state['works'][0]['match_status'], 'title_candidate')
        self.assertEqual([item['id'] for item in state['works'][0]['candidates']], [1,3])
        self.assertEqual(state['counts']['review'], 1)
        self.assertFalse(state['works'][0]['in_emby'])

    def test_unique_title_at_eighty_percent_is_auto_confirmed(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET title='完全不同' WHERE id=3")
        state = self.scan('TX9999 ' + TITLE)
        work = state['works'][0]
        self.assertEqual(work['match_status'], 'confirmed')
        self.assertEqual(work['local_video']['id'], 1)
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM actor_external_matches WHERE decision='confirmed'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='xchina_screenshot'").fetchone()[0], 1)

    def test_local_cover_remains_available_after_manual_confirmation(self):
        cover = 'https://madouqu.com/wp-content/uploads/example.jpg'
        with db.get_db() as conn:
            conn.execute('UPDATE videos SET cover_url=? WHERE id=1', (cover,))
        pending = self.scan()['works'][0]
        self.assertEqual(pending['candidates'][0]['cover_url'], cover)
        review_match(**self.payload())
        confirmed = external_state(1, filter_by='confirmed')['works'][0]
        self.assertEqual(confirmed['local_video']['cover_url'], cover)
        self.assertEqual(confirmed['url'], pending['url'])

    def test_confirm_idempotent_undo_and_no_business_writes(self):
        self.scan()
        before = self.business_snapshot()
        payload = self.payload()
        self.assertFalse(review_match(**payload)['duplicate'])
        self.assertTrue(review_match(**payload)['duplicate'])
        state = external_state(1, filter_by='confirmed')
        self.assertEqual(state['counts']['review'], 0)
        self.assertEqual(state['works'][0]['match_status'], 'confirmed')
        self.assertFalse(state['works'][0]['in_emby'])
        undo = self.payload(action='undo')
        review_match(**undo)
        self.assertTrue(review_match(**undo)['duplicate'])
        self.assertEqual(external_state(1)['works'][0]['match_status'], 'title_candidate')
        after = self.business_snapshot()
        for table in before:
            if table == 'background_jobs':
                self.assertEqual(after[table][:-1], before[table])
                self.assertEqual(after[table][-1][1], 'xchina_screenshot')
            else:
                self.assertEqual(after[table], before[table], table)

    def test_confirm_queues_screenshot_but_reject_does_not(self):
        self.scan()
        result = review_match(**self.payload())
        self.assertFalse(result['duplicate'])
        self.assertEqual(result['screenshot_job']['job_id'], 2)
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT job_type,payload FROM background_jobs WHERE id=?",
                (result['screenshot_job']['job_id'],),
            ).fetchone()
            self.assertEqual(row['job_type'], 'xchina_screenshot')
            payload = json.loads(row['payload'])
            self.assertEqual(payload['actor_id'], 1)
            self.assertEqual(payload['work_id'], 'work')
            self.assertEqual(payload['video_id'], 1)

        review_match(**self.payload(action='undo'))
        # Rejecting (including after an undo) never creates another prefetch.
        rejected = review_match(**self.payload(action='reject'))
        self.assertNotIn('screenshot_job', rejected)
        with db.get_db() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM background_jobs WHERE job_type='xchina_screenshot'"
            ).fetchone()[0], 1)

    def test_screenshot_worker_is_idempotent_and_requires_live_confirmation(self):
        self.scan()
        result = review_match(**self.payload())
        with patch('app.xchina_screenshots.screenshot_bytes', return_value=b'cached-jpeg') as fetch:
            completed = process_one_background_job()
        self.assertTrue(completed['success'])
        self.assertTrue(completed['result']['cached'])
        fetch.assert_called_once_with(1, 'work')

        # Undo after a confirmation must prevent a queued retry from fetching
        # an image that is no longer exposed by the confirmed relationship.
        review_match(**self.payload(action='undo'))
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO background_jobs(job_type,payload,dedupe_key,created_at,updated_at) "
                "VALUES(?,?,?,?,?)",
                ('xchina_screenshot', json.dumps({
                    'actor_id': 1, 'work_id': 'work', 'work_url': self.payload()['work_url'],
                    'source_url': URL, 'video_id': 1,
                }), 'test:xchina_screenshot:retry', 'now', 'now'),
            )
        with patch('app.xchina_screenshots.screenshot_bytes') as fetch:
            skipped = process_one_background_job()
        self.assertTrue(skipped['success'])
        self.assertTrue(skipped['result']['skipped'])
        fetch.assert_not_called()

    def test_reject_persists_and_can_be_undone(self):
        self.scan()
        payload = self.payload(action='reject')
        review_match(**payload)
        self.assertTrue(review_match(**payload)['duplicate'])
        work = external_state(1)['works'][0]
        self.assertEqual([c['id'] for c in work['candidates']], [3])
        self.assertEqual([c['id'] for c in work['rejected_candidates']], [1])
        with self.assertRaises(ReviewConflict): review_match(**{**payload, 'action':'confirm'})
        review_match(**self.payload(action='undo'))
        self.assertEqual([c['id'] for c in external_state(1)['works'][0]['candidates']], [1,3])

    def test_rejecting_all_does_not_claim_missing_or_matched(self):
        self.scan()
        for id_ in (1,3): review_match(**self.payload(action='reject', video_id=id_))
        state = external_state(1)
        self.assertEqual(state['works'][0]['match_status'], 'unmatched')
        self.assertEqual(state['counts']['unmatched'], 1)
        self.assertEqual(len(state['works'][0]['rejected_candidates']), 2)

    def test_decisions_survive_rescan_and_pruning(self):
        self.scan(); review_match(**self.payload())
        for _ in range(3):
            self.assertEqual(self.scan()['works'][0]['match_status'], 'confirmed')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM actor_external_scans').fetchone()[0], 2)
            self.assertEqual(conn.execute('SELECT count(*) FROM actor_external_matches').fetchone()[0], 1)

    def test_relink_clears_decisions_and_old_request_cannot_apply(self):
        self.scan(); payload = self.payload(); review_match(**payload)
        update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url='https://xchina.co/model/id-other.html'))
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM actor_external_matches').fetchone()[0], 0)
        with self.assertRaises(ReviewConflict): review_match(**payload)

    def test_old_scan_arbitrary_work_and_cross_actor_are_rejected(self):
        self.scan(); payload = self.payload()
        for update in ({'work_url':'https://evil.test/a'}, {'video_id':2}, {'video_id':999}):
            with self.assertRaises(ReviewConflict): review_match(**{**payload, **update})
        self.scan()
        with self.assertRaises(ReviewConflict): review_match(**payload)

    def test_stale_local_title_and_decision_fail_closed(self):
        self.scan(); payload = self.payload()
        with db.get_db() as conn: conn.execute('UPDATE videos SET title=? WHERE id=1', (TITLE + ' 悠长的午后',))
        with self.assertRaises(ReviewConflict): review_match(**payload)
        review_match(**self.payload())
        undo = self.payload(action='undo'); review_match(**undo)
        review_match(**self.payload())
        with self.assertRaises(ReviewConflict): review_match(**undo)

    def test_cannot_replace_confirmation_without_undo(self):
        self.scan(); other = self.payload(video_id=3); review_match(**self.payload())
        with self.assertRaises(ReviewConflict): review_match(**other)
        self.assertEqual(external_state(1, filter_by='all')['works'][0]['local_video']['id'], 1)

    def test_metadata_changes_invalidate_decision(self):
        for field, value in [('title', TITLE + ' 后记'), ('media_type', 'collection'), ('actor_name','已改归属')]:
            with self.subTest(field=field):
                with db.get_db() as conn:
                    conn.execute('DELETE FROM actor_external_matches')
                    conn.execute("UPDATE videos SET title=?,code='tx1001',media_type='movie',actor_name='测试艺人' WHERE id=1", (TITLE,))
                self.scan(); review_match(**self.payload())
                with db.get_db() as conn: conn.execute(f'UPDATE videos SET {field}=? WHERE id=1', (value,))
                state = external_state(1, filter_by='all')
                self.assertNotEqual(state['works'][0]['match_status'], 'confirmed')
                self.assertTrue(state['works'][0]['review_notice'])

    def test_external_title_change_invalidates_decision(self):
        self.scan(); review_match(**self.payload())
        state = self.scan(TITLE + ' 悠长的午后')
        self.assertEqual(state['works'][0]['match_status'], 'title_candidate')
        self.assertTrue(state['works'][0]['review_notice'])
        review_match(**self.payload())
        self.assertEqual(external_state(1, filter_by='all')['works'][0]['match_status'], 'confirmed')

    def test_actual_library_progress_is_read_live_without_invalidating_identity(self):
        self.scan(); review_match(**self.payload())
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET in_emby=1,download_status='success' WHERE id=1")
        work = external_state(1, filter_by='all')['works'][0]
        self.assertEqual(work['match_status'], 'confirmed')
        self.assertTrue(work['local_video']['in_emby'])
        self.assertFalse(work['review_notice'])

    def test_deleted_local_video_cannot_remain_confirmed(self):
        self.scan(); review_match(**self.payload())
        with db.get_db() as conn: conn.execute('DELETE FROM videos WHERE id=1')
        self.assertNotEqual(external_state(1, filter_by='all')['works'][0]['match_status'], 'confirmed')
        with db.get_db() as conn: self.assertEqual(conn.execute('SELECT count(*) FROM actor_external_matches').fetchone()[0], 0)

    def test_source_codes_are_ignored_but_ambiguous_titles_stay_manual(self):
        for title in ('TX1002 ' + TITLE, 'TX9999 ' + TITLE, 'TX1001 TX1002 ' + TITLE):
            state = self.scan(title)
            work = state['works'][0]
            self.assertEqual(work['match_status'], 'title_candidate')
            self.assertEqual([candidate['id'] for candidate in work['candidates']], [1, 3])
        state = self.scan(TITLE + ' 下集')
        work = state['works'][0]
        self.assertEqual(work['match_status'], 'unmatched')
        self.assertFalse(work['candidates'])

    def test_missing_pager_is_readable_not_complete_no_more_jobs(self):
        state = self.scan(pager=False)
        self.assertEqual(state['scan']['status'], 'unverified')
        self.assertEqual(state['scan']['pages_scanned'], 1)
        self.assertIsNone(state['scan']['total_pages'])
        self.assertEqual(state['works'][0]['match_status'], 'title_candidate')
        self.assertIn('完整性未确认', state['scan']['error'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM background_jobs WHERE status IN ('queued','running')").fetchone()[0], 0)
        review_match(**self.payload()) # partial inventory can still be reviewed honestly
        self.assertEqual(external_state(1, filter_by='all')['scan']['status'], 'unverified')

    def test_missing_pager_on_later_page_preserves_read_results(self):
        queue_external(1,'scan')
        with patch('app.xchina_service.fetch_page', return_value=listing(1,3,[TITLE],['one'])):
            self.assertTrue(process_one_background_job()['success'])
        soup = listing(2,3,[TITLE + ' 后记'],['two']); soup.select_one('.pager').decompose()
        with patch('app.xchina_service.fetch_page', return_value=soup):
            self.assertTrue(process_one_background_job()['success'])
        state = external_state(1, filter_by='all')
        self.assertEqual(state['scan']['status'],'unverified')
        self.assertEqual(state['scan']['pages_scanned'],2)
        self.assertEqual(state['total'],2)
        self.assertIsNone(process_one_background_job())

    def test_page_clamps_after_final_item_on_last_page_disappears(self):
        queue_external(1,'scan')
        with patch('app.xchina_service.fetch_page', return_value=listing(1,1,[TITLE]*11,[f'w{i}' for i in range(11)])):
            process_one_background_job()
        page2 = external_state(1, page=2)
        review_match(**self.payload(work=page2['works'][0]))
        self.assertEqual(external_state(1, page=2)['page'],1)

    def test_http_auth_origin_schema_and_conflicts(self):
        self.scan(); payload = self.payload(); payload.pop('actor_id')
        route = '/api/actors/1/external-match'
        with patch.dict(os.environ, {'CNMUSE_USERNAME':'tester','CNMUSE_PASSWORD':'test-long-password'}):
            clear_login_rate_limits()
            client = TestClient(app)
            try:
                self.assertEqual(client.patch(route,json=payload).status_code,401)
                token = re.search(r'name="csrf_token" value="([^"]+)"',client.get('/login').text).group(1)
                self.assertEqual(client.post('/login',data={'username':'tester','password':'test-long-password','csrf_token':token,'next':'/'},follow_redirects=False).status_code,303)
                self.assertEqual(client.patch(route,json=payload,headers={'Origin':'https://evil.test'}).status_code,403)
                self.assertEqual(client.patch(route,json={**payload,'action':'transfer'}).status_code,422)
                self.assertEqual(client.patch(route,json={**payload,'review_token':'invalid'}).status_code,422)
                self.assertEqual(client.patch(route,json={**payload,'video_id':2}).status_code,409)
                self.assertEqual(client.patch('/api/actors/999/external-match',json=payload).status_code,404)
                self.assertEqual(client.patch(route,json=payload).status_code,200)
                result = client.get('/api/actors/1/external-data?filter_by=confirmed').json()
                self.assertEqual(result['counts']['confirmed'],1)
                self.assertEqual(client.get('/api/actors/1/external-data?filter_by=unknown').status_code,200)
                self.assertEqual(client.get('/api/actors/1/external-data?filter_by=arbitrary').status_code,422)
            finally:
                client.close()


if __name__ == '__main__': unittest.main()
