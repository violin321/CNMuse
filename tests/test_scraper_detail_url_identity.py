"""Subscription-loop regressions for shared detail URL identities.

Real archive/detail parsers and SQLite state are exercised; network and every
transfer entry point are replaced, so these tests cannot submit media.
"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

from app import database as db
from app.scraper import MadouScraper, SourcePage
from app.source_parser import validate_detail_url
from tests.test_scraper_source_guard import archive, detail, BASE, URL


class SubscriptionDetailIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.original_db = db.DB_PATH
        db.DB_PATH = str(Path(self.temp.name) / 'identity.db')
        self.addCleanup(setattr, db, 'DB_PATH', self.original_db)
        db.init_db()
        db.set_setting('request_delay', '0')
        db.set_setting('emby_enabled', 'false')
        with db.get_db() as conn:
            conn.execute("""INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date)
                VALUES(1,'Main',?,1,'all')""", (BASE + '/video/tag/main/',))
            conn.execute("INSERT INTO studios(name,slug) VALUES('Studio','tx')")

    def run_scan(self, source_url, *, response_url=None, full=False, detail_html=None):
        requested = validate_detail_url(source_url, base_url=BASE)['url']
        listing = archive().replace(URL, source_url)
        page = detail(canonical=response_url or requested) if detail_html is None else detail_html
        scraper = MadouScraper()
        with patch.object(scraper, '_get', side_effect=[listing, page]) as get, \
                patch('app.scraper.CD2Client') as cd2, \
                patch('app.scraper.reserve_single_transfer') as transfer:
            result = scraper.fetch_actor_videos('Main', max_pages=3, auto_push=False,
                                                reconcile_history=full)
        cd2.return_value.add_offline_task.assert_not_called()
        transfer.assert_not_called()
        return result, get, cd2

    def rows(self):
        with db.get_db() as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM videos')]

    def known_review(self, *, state='redirect', target=None, stored_url=None):
        self.run_scan(URL)
        with db.get_db() as conn:
            row = conn.execute('SELECT id FROM videos').fetchone()
            if stored_url:
                conn.execute('UPDATE videos SET detail_url=? WHERE id=?', (stored_url, row['id']))
            conn.execute("""INSERT INTO source_page_checks(video_id,state,final_url,
                review_note,last_checked_at,next_check_at)
                VALUES(?,?,?,'Keep original identifier','2026-11-12T12:00:00','2026-11-19T12:00:00')""",
                (row['id'], state, target or BASE + '/video/m164/'))
            conn.execute('DELETE FROM source_detail_cache')

    def protected_rows(self):
        with db.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table)]
                    for table in ('videos', 'source_page_checks', 'video_source_links', 'download_tasks')}

    def test_encoded_chinese_detail_is_ingested_by_real_subscription_loop(self):
        source = BASE + '/video/' + quote('测试中文作品').lower() + '/'
        result, get, _ = self.run_scan(source)
        self.assertTrue(result['success'])
        self.assertEqual(result['failed_detail_count'], 0)
        self.assertEqual(result['discovered_new'], 1)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(self.rows()[0]['code'], quote('测试中文作品').lower())
        self.assertEqual(self.rows()[0]['detail_url'], source)

    def test_decoded_chinese_href_uses_one_canonical_percent_identity(self):
        source = BASE + '/video/测试中文作品/'
        result, _, _ = self.run_scan(source)
        self.assertTrue(result['success'])
        self.assertEqual(self.rows()[0]['code'], quote('测试中文作品').lower())
        self.assertEqual(self.rows()[0]['detail_url'], BASE + '/video/' + quote('测试中文作品').lower() + '/')

    def test_percent_case_variation_reuses_existing_cache_without_duplicate_row(self):
        source = BASE + '/video/' + quote('测试中文作品').lower() + '/'
        self.run_scan(source)
        scraper = MadouScraper()
        listing = archive().replace(URL, BASE + '/video/' + quote('测试中文作品').upper() + '/')
        with patch.object(scraper, '_get', return_value=listing) as get, \
                patch('app.scraper.CD2Client') as cd2:
            result = scraper.fetch_actor_videos('Main', max_pages=1, auto_push=False)
        self.assertTrue(result['success'])
        self.assertEqual(result['unchanged_count'], 1)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(len(self.rows()), 1)
        cd2.return_value.add_offline_task.assert_not_called()

    def test_full_scan_accepts_chinese_identity_without_creating_cd2_client(self):
        source = BASE + '/video/' + quote('测试中文作品') + '/'
        result, _, cd2 = self.run_scan(source, full=True)
        self.assertTrue(result['success'])
        self.assertTrue(result['history_complete'])
        self.assertEqual(result['pushed_count'], 0)
        cd2.assert_not_called()

    def test_ascii_mixed_case_and_hyphen_suffix_identity_is_preserved(self):
        for code in ('Tx001', 'JDSY-280-2'):
            with self.subTest(code=code):
                source = BASE + '/video/' + code + '/'
                result, _, _ = self.run_scan(source)
                self.assertTrue(result['success'])
                self.assertEqual(self.rows()[-1]['code'], code)

    def test_wrong_chinese_work_canonical_keeps_scan_partial_and_writes_nothing(self):
        source = BASE + '/video/' + quote('测试中文作品') + '/'
        result, _, _ = self.run_scan(source, response_url=BASE + '/video/' + quote('另一作品') + '/')
        self.assertTrue(result['partial'])
        self.assertEqual(result['failed_detail_count'], 1)
        self.assertEqual(self.rows(), [])
        with db.get_db() as conn:
            self.assertIsNone(conn.execute('SELECT last_synced_at FROM actors WHERE id=1').fetchone()[0])

    def test_cross_work_final_redirect_remains_rejected(self):
        source = BASE + '/video/tx2485/'
        html = SourcePage(detail(canonical=source), final_url=BASE + '/video/m164/')
        result, _, _ = self.run_scan(source, detail_html=html)
        self.assertTrue(result['partial'])
        self.assertEqual(result['failed_detail_count'], 1)
        self.assertEqual(self.rows(), [])

    def test_invalid_encoded_archive_card_fails_closed_before_detail_fetch(self):
        scraper = MadouScraper()
        invalid = BASE + '/video/%e9%bad%zz/'
        with patch.object(scraper, '_get', return_value=archive().replace(URL, invalid)) as get, \
                patch('app.scraper.CD2Client') as cd2:
            result = scraper.fetch_actor_videos('Main', max_pages=1, auto_push=False)
        self.assertTrue(result['partial'])
        self.assertEqual(result['failed_page_count'], 1)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(self.rows(), [])
        cd2.return_value.add_offline_task.assert_not_called()

    def test_daily_known_cross_work_review_skips_detail_without_rewriting_source(self):
        self.known_review()
        before = self.protected_rows()
        result, get, _ = self.run_scan(URL)
        self.assertTrue(result['success'])
        self.assertFalse(result['partial'])
        self.assertEqual(result['failed_detail_count'], 0)
        self.assertEqual(result.get('skipped'), 1)
        self.assertTrue(result.get('review_required'))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(self.protected_rows(), before)

    def test_daily_known_redirect_conflict_remains_review_instead_of_network_failure(self):
        self.known_review(state='redirect_conflict')
        result, get, _ = self.run_scan(URL)
        self.assertTrue(result.get('review_required'))
        self.assertEqual(result.get('skipped'), 1)
        self.assertEqual(result['failed_detail_count'], 0)
        self.assertEqual(get.call_count, 1)

    def test_full_history_cannot_claim_complete_while_cross_work_review_remains(self):
        self.known_review()
        before = self.protected_rows()
        with self.assertRaisesRegex(RuntimeError, '待核查'):
            self.run_scan(URL, full=True)
        self.assertEqual(self.protected_rows(), before)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT history_complete FROM actors WHERE id=1').fetchone()[0], 0)

    def test_network_error_check_does_not_suppress_normal_detail_retry(self):
        self.known_review(state='network_error')
        result, get, _ = self.run_scan(URL)
        self.assertTrue(result['success'])
        self.assertEqual(result.get('skipped', 0), 0)
        self.assertFalse(result.get('review_required', False))
        self.assertEqual(get.call_count, 2)

    def test_stale_review_for_different_stored_url_does_not_skip_current_detail(self):
        self.known_review(stored_url=BASE + '/video/legacy-tx001/')
        result, get, _ = self.run_scan(URL)
        self.assertTrue(result['success'])
        self.assertEqual(result.get('skipped', 0), 0)
        self.assertEqual(get.call_count, 2)

    def test_same_work_final_url_is_not_a_cross_work_review_gate(self):
        self.known_review(target=URL)
        result, get, _ = self.run_scan(URL)
        self.assertTrue(result['success'])
        self.assertEqual(result.get('skipped', 0), 0)
        self.assertEqual(get.call_count, 2)

    def test_external_review_target_does_not_authorize_skipping_current_detail(self):
        self.known_review(target='http://127.0.0.1/private')
        result, get, _ = self.run_scan(URL)
        self.assertTrue(result['success'])
        self.assertEqual(result.get('skipped', 0), 0)
        self.assertEqual(get.call_count, 2)

    def test_subscription_summary_retains_explicit_review_count_without_false_failure(self):
        self.known_review()
        scraper = MadouScraper()
        before = self.protected_rows()
        with patch.object(scraper, '_get', return_value=archive()) as get, \
                patch('app.scraper.CD2Client') as cd2:
            result = scraper.sync_all_subscribed_actors(max_pages=3)
        self.assertTrue(result['success'])
        self.assertEqual(result['failed_detail_count'], 0)
        self.assertEqual(result['failed_page_count'], 0)
        self.assertEqual(result['skipped'], 1)
        self.assertTrue(result['review_required'])
        self.assertEqual(get.call_count, 1)
        self.assertEqual(self.protected_rows(), before)
        cd2.return_value.add_offline_task.assert_not_called()


if __name__ == '__main__':
    unittest.main()
