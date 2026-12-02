"""Expose source evidence age without relaxing supplemental transfer approval."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone, tzinfo
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app import source_review
from app import supplemental_resources as supplements
from app.api import app
from app.cd2_client import CD2Client
from app.security import SESSION_COOKIE_NAME, create_control_session
from app.source_change_review import assert_source_transfer, source_review_context
from app.source_resources import sync_source_links


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040X}'


class SourceTransferFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 19, 20, 0)
        self.video = {'id': 1, 'code': 'test1', 'magnet': magnet(1)}
        self.links = [{'id': number, 'identity': CD2Client.magnet_identity(magnet(number)),
                       'magnet': magnet(number)} for number in (1, 2)]
        self.check = {'state': 'ok', 'current_identities': [row['identity'] for row in self.links],
                      'last_checked_at': self.now.isoformat(), 'failures': 0, 'review_generation': 1,
                      'note': '源页已核对', 'final_url': 'https://example.test/video/test1/'}

    def context(self):
        return source_review_context(self.video, self.check, self.links, now=self.now)

    def test_fresh_evidence_exposes_exact_expiry_and_no_transfer_block(self):
        current = self.context()
        self.assertEqual(current.get('source_freshness'), {
            'status': 'fresh', 'last_checked_at': self.now.isoformat(),
            'expires_at': (self.now + timedelta(hours=24)).isoformat(), 'ttl_hours': 24,
        })
        self.assertEqual(current.get('transfer_blocked_code'), '')
        self.assertTrue(current['can_transfer'])

    def test_expired_ok_record_exposes_current_age_instead_of_only_historical_ok_note(self):
        checked = self.now - timedelta(hours=93, minutes=38)
        self.check['last_checked_at'] = checked.isoformat()
        self.check['next_check_at'] = (checked + timedelta(days=7)).isoformat()
        current = self.context()
        self.assertEqual(current.get('source_freshness'), {
            'status': 'expired', 'last_checked_at': checked.isoformat(),
            'expires_at': (checked + timedelta(hours=24)).isoformat(), 'ttl_hours': 24,
        })
        self.assertEqual(current.get('transfer_blocked_code'), 'source_evidence_expired')
        self.assertIn('过期', current['blocked_reason'])
        self.assertFalse(current['can_transfer'])
        with self.assertRaisesRegex(ValueError, '过期'):
            assert_source_transfer(self.video, self.check, self.links,
                                   source_revision=current['source_revision'], now=self.now)

    def test_expiry_boundary_retains_existing_strict_24_hour_rule(self):
        for age, expected in ((timedelta(hours=24), 'fresh'),
                              (timedelta(hours=24, microseconds=1), 'expired')):
            with self.subTest(age=age):
                self.check['last_checked_at'] = (self.now - age).isoformat()
                self.assertEqual(self.context().get('source_freshness', {}).get('status'), expected)

    def test_missing_and_invalid_check_times_are_distinct(self):
        missing = source_review_context(self.video, None, self.links, now=self.now)
        self.assertEqual(missing.get('source_freshness'), {
            'status': 'missing', 'last_checked_at': None, 'expires_at': None, 'ttl_hours': 24,
        })
        self.assertEqual(missing.get('transfer_blocked_code'), 'source_check_missing')
        for value in ('', 'invalid', (self.now + timedelta(minutes=5, microseconds=1)).isoformat()):
            with self.subTest(value=value):
                self.check['last_checked_at'] = value
                current = self.context()
                self.assertEqual(current.get('source_freshness', {}).get('status'), 'invalid_time')
                self.assertIsNone(current.get('source_freshness', {}).get('expires_at'))
                self.assertEqual(current.get('transfer_blocked_code'), 'source_check_time_invalid')
                self.assertFalse(current['can_transfer'])

    def test_timezone_aware_expiry_keeps_the_evidence_time_zone(self):
        self.now = self.now.replace(tzinfo=timezone(timedelta(hours=8)))
        self.check['last_checked_at'] = self.now.isoformat()
        current = self.context()
        self.assertEqual(current.get('source_freshness', {}).get('expires_at'),
                         (self.now + timedelta(hours=24)).isoformat())

    def test_unrepresentable_expiry_and_invalid_timezone_fail_closed(self):
        class InvalidTimezone(tzinfo):
            def utcoffset(self, _value):
                return timedelta(days=2)

        cases = ((datetime.max.isoformat(), datetime.max),
                 (self.now.replace(tzinfo=timezone.utc).isoformat(),
                  self.now.replace(tzinfo=InvalidTimezone())))
        for checked, now in cases:
            with self.subTest(checked=checked):
                self.check['last_checked_at'] = checked
                current = source_review_context(self.video, self.check, self.links, now=now)
                self.assertEqual(current.get('source_freshness', {}).get('status'), 'invalid_time')
                self.assertIsNone(current.get('source_freshness', {}).get('expires_at'))
                self.assertEqual(current.get('transfer_blocked_code'), 'source_check_time_invalid')
                with self.assertRaisesRegex(ValueError, '时间无效'):
                    assert_source_transfer(self.video, self.check, self.links, now=now)

    def test_failed_latest_attempt_does_not_look_usable_when_retained_state_is_ok(self):
        self.check['failures'] = 1
        current = self.context()
        self.assertEqual(current.get('source_freshness', {}).get('status'), 'fresh')
        self.assertEqual(current.get('transfer_blocked_code'), 'source_read_failed')
        self.assertIn('请求失败', current['blocked_reason'])
        self.assertFalse(current['can_transfer'])

    def test_transfer_block_codes_preserve_existing_evidence_priority(self):
        cases = [
            ({'failures': 1, 'last_checked_at': 'invalid'}, 'source_read_failed'),
            ({'state': 'redirect'}, 'source_redirect'),
            ({'state': 'redirect_conflict'}, 'source_redirect'),
            ({'state': 'network_error'}, 'source_read_failed'),
            ({'state': 'invalid_page'}, 'source_read_failed'),
            ({'current_identities': []}, 'source_links_missing'),
            ({'state': 'pending'}, 'source_state_unverified'),
            ({'current_identities': [self.links[1]['identity']]}, 'source_relation_changed'),
            ({'state': 'magnet_conflict'}, 'source_relation_changed'),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                check = {**self.check, **fields}
                current = source_review_context(self.video, check, self.links, now=self.now)
                self.assertEqual(current.get('transfer_blocked_code'), expected)
                self.assertFalse(current['can_transfer'])
        self.video['magnet'] = ''
        self.assertEqual(self.context().get('transfer_blocked_code'), 'primary_unverifiable')

    def test_business_confirmation_is_separate_from_evidence_age(self):
        self.check.update(state='magnet_conflict', current_identities=[self.links[1]['identity']])
        current = self.context()
        self.assertEqual(current.get('source_freshness', {}).get('status'), 'fresh')
        self.assertEqual(current.get('transfer_blocked_code'), 'source_change_confirmation_required')
        self.assertEqual(current['blocked_reason'], '')
        self.assertTrue(current['can_confirm_source_change'])
        assert_source_transfer(self.video, self.check, self.links, confirm_source_change=True,
                               source_revision=current['source_revision'], now=self.now)
        self.links[1]['magnet'] += '&dn=changed'
        with self.assertRaisesRegex(ValueError, '变化'):
            assert_source_transfer(self.video, self.check, self.links, confirm_source_change=True,
                                   source_revision=current['source_revision'], now=self.now)

    def test_clock_progress_updates_age_without_rewriting_the_reviewed_revision(self):
        before = deepcopy([self.video, self.check, self.links])
        fresh = self.context()
        self.now += timedelta(hours=25)
        expired = self.context()
        self.assertEqual(fresh['source_revision'], expired['source_revision'])
        self.assertEqual(expired.get('source_freshness', {}).get('status'), 'expired')
        self.assertEqual([self.video, self.check, self.links], before)


class SourceFreshnessReadOnlyApiTests(unittest.TestCase):
    def test_opening_stale_source_resources_never_refreshes_or_submits(self):
        with tempfile.TemporaryDirectory() as directory:
            old_path = db.DB_PATH
            db.DB_PATH = os.path.join(directory, 'test.db')
            try:
                db.init_db()
                with db.get_db() as conn:
                    video_id = conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,source)
                        VALUES('test1','Neutral title','https://example.test/video/test1/',?,'source')""",
                                            (magnet(1),)).lastrowid
                    sync_source_links(conn, video_id, [magnet(1), magnet(2)])
                    source_review.record_observation(conn, 'test1', [magnet(1), magnet(2)],
                                                     now=datetime.now() - timedelta(hours=94))

                def facts():
                    with db.get_db() as conn:
                        return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                                for table in ('videos', 'source_page_checks', 'source_page_check_history',
                                              'source_change_decisions', 'supplement_batches', 'supplement_members',
                                              'background_jobs')}

                before = facts()
                with patch.dict(os.environ, {'CNMUSE_USERNAME': 'freshness-test', 'CNMUSE_PASSWORD': 'test-only-password'}):
                    with patch('app.api.start_scheduler'), patch('app.source_review.check_source_page') as refresh, \
                            patch.object(CD2Client, 'add_offline_task') as rpc, TestClient(app) as client:
                        client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
                        for endpoint in ('source-resources', 'source-resources/supplements'):
                            response = client.get('/api/videos/test1/' + endpoint)
                            self.assertEqual(response.status_code, 200, response.text)
                            self.assertEqual(response.json()['source_review'].get('source_freshness', {}).get('status'),
                                             'expired')
                        refresh.assert_not_called()
                        rpc.assert_not_called()
                self.assertEqual(facts(), before)
            finally:
                db.DB_PATH = old_path


class SourceFreshnessSupplementReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'base_url': 'https://example.test', 'cd2_staging_folder': '/115/staging/{code}',
                            'cd2_dest_folder': '/115/library/{code}', 'scheduler_enabled': 'true',
                            'mdcng_enabled': 'true', 'mdcng_auto_trigger': 'true'})
        with db.get_db() as conn:
            video_id = conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,source,in_emby,mdc_status)
                VALUES('test1','Neutral title','https://example.test/video/test1/',?,'source',1,'success')""",
                                    (magnet(1),)).lastrowid
            sync_source_links(conn, video_id, [magnet(1), magnet(2)])
            source_review.record_observation(conn, 'test1', [magnet(1), magnet(2)])
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}):
            self.assertEqual(supplements.submit('test1')['submitted_count'], 1)

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def finish_existing_review(self, expected_code):
        landing = {'success': True, 'candidates': [{'path': 'video.mp4', 'name': 'video.mp4',
                                                  'size': 200 * 1024**2}]}
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=landing), \
                patch.object(CD2Client, 'add_offline_task') as rpc:
            current = supplements.snapshot('test1', inspect=True)
            self.assertEqual(current['source_review']['transfer_blocked_code'], expected_code)
            self.assertFalse(current['source_review']['can_transfer'])
            with self.assertRaises(ValueError):
                supplements.submit('test1', source_revision=current['source_review']['source_revision'])
            member = current['resources'][0]
            decided = supplements.decide('test1', member['id'], revision=current['revision'],
                                         decision='alternative', selected_paths=['video.mp4'])
            finished = supplements.finish('test1', decided['revision'])
            self.assertEqual(finished['batch']['state'], 'reviewed')
            self.assertEqual(finished['resources'][0]['decision'], 'alternative')
            rpc.assert_not_called()
        with db.get_db() as conn:
            video = dict(conn.execute("SELECT * FROM videos WHERE code='test1'").fetchone())
            self.assertEqual(video['magnet'], magnet(1))
            self.assertEqual(video['in_emby'], 1)
            self.assertEqual(video['mdc_status'], 'success')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM supplement_members').fetchone()[0], 1)

    def test_expired_source_blocks_new_transfer_but_allows_landed_supplement_review(self):
        with db.get_db() as conn:
            conn.execute('UPDATE source_page_checks SET last_checked_at=?',
                         ((datetime.now() - timedelta(hours=94)).isoformat(),))
        self.finish_existing_review('source_evidence_expired')

    def test_failed_source_blocks_new_transfer_but_allows_landed_supplement_review(self):
        with db.get_db() as conn:
            source_review.record_observation(conn, 'test1', [], state='network_error')
        self.finish_existing_review('source_read_failed')


if __name__ == '__main__':
    unittest.main()
