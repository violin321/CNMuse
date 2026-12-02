"""A retained source relationship must not masquerade as a successful new read."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from app import database as db
from app import source_review as review
from app.cd2_client import CD2Client
from app.jobs import execute_background_job, process_one_background_job
from app.source_resources import refresh_sources, resource_snapshot, sync_source_links


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040X}'


class SourceAttemptOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.before_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'base_url': 'https://example.test'})
        with db.get_db() as conn:
            self.video_id = conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,source)
                VALUES('test1','Synthetic source','https://example.test/video/test1/',?,'source')""", (magnet(1),)).lastrowid
            sync_source_links(conn, self.video_id, [magnet(1)])
            review.record_observation(conn, 'test1', [magnet(1)])

    def tearDown(self):
        db.DB_PATH = self.before_path
        self.tmp.cleanup()

    def observe(self, links, **options):
        with db.get_db() as conn:
            return review.record_observation(conn, 'test1', links, **options)

    def last_history(self):
        with db.get_db() as conn:
            return dict(conn.execute('SELECT * FROM source_page_check_history ORDER BY id DESC LIMIT 1').fetchone())

    def business(self):
        with db.get_db() as conn:
            return {name: [tuple(row) for row in conn.execute('SELECT * FROM ' + name + ' ORDER BY rowid')]
                    for name in ('videos', 'download_tasks', 'supplement_batches', 'supplement_members')}

    @staticmethod
    def timeout_session():
        session = Mock()
        session.get.side_effect = requests.Timeout('synthetic upstream timeout must not be persisted')
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        return session

    @staticmethod
    def page_session(body):
        response = Mock(is_redirect=False, status_code=200)
        response.iter_content.return_value = [body.encode()]
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        session = Mock()
        session.get.return_value = response
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        return session

    @staticmethod
    def source_page(body):
        return ('<html><head><link rel="canonical" href="https://example.test/video/test1/"></head>'
                '<body class="single postid-101"><article class="entry post-101">'
                '<header class="entry-header"><h1>Synthetic source</h1></header>'
                f'<div class="entry-content">{body}</div></article></body></html>')

    def test_failed_attempt_keeps_verified_relationship_but_records_its_own_note_and_history(self):
        before = resource_snapshot('test1')['source_check']
        business = self.business()
        attempted_url = 'https://example.test/video/attempted/'
        failed = self.observe([], state='network_error', final_url=attempted_url)
        self.assertEqual(failed['state'], before['state'])
        self.assertEqual(failed['current_identities'], before['current_identities'])
        self.assertEqual(failed['final_url'], before['final_url'])
        self.assertEqual(failed['review_generation'], before['review_generation'])
        self.assertEqual(failed['failures'], 1)
        self.assertIn('请求失败', failed['note'])
        history = self.last_history()
        self.assertEqual(history['state'], 'network_error')
        self.assertEqual(json.loads(history['identities']), [])
        self.assertEqual(history['final_url'], attempted_url)
        self.assertIn('请求失败', history['note'])
        self.assertEqual(self.business(), business)

    def test_invalid_page_attempt_is_distinct_from_transport_failure_in_history(self):
        conflict = self.observe([magnet(2)])
        failed = self.observe([], state='invalid_page')
        self.assertEqual(failed['state'], 'magnet_conflict')
        self.assertEqual(failed['current_identities'], conflict['current_identities'])
        self.assertEqual(failed['review_generation'], conflict['review_generation'])
        self.assertIn('正文未确认', failed['note'])
        self.assertEqual(self.last_history()['state'], 'invalid_page')

    def test_verified_recovery_clears_attempt_failure_without_reopening_the_generation(self):
        checked = self.observe([magnet(1)])
        self.observe([], state='network_error')
        recovered = self.observe([magnet(1)])
        self.assertEqual(recovered['review_generation'], checked['review_generation'])
        self.assertEqual(recovered['failures'], 0)
        self.assertEqual(recovered['note'], '源页已核对')
        self.assertEqual(self.last_history()['state'], 'ok')

    def test_failed_network_read_returns_the_actual_attempt_outcome_without_old_link_count(self):
        with patch('app.source_review.requests.Session', return_value=self.timeout_session()):
            result = review.check_source_page('test1')
        self.assertFalse(result['success'])
        self.assertFalse(result['source_read_success'])
        self.assertEqual(result['source_read_state'], 'network_error')
        self.assertEqual(result['resource_count'], 0)
        self.assertTrue(result['review_required'])
        snapshot = resource_snapshot('test1')
        self.assertEqual(snapshot['resource_count'], 1)
        self.assertEqual(snapshot['source_check']['failures'], 1)

    def test_refresh_snapshot_and_worker_do_not_report_retained_history_as_freshly_read(self):
        before = self.business()
        with patch('app.source_review.requests.Session', return_value=self.timeout_session()):
            refreshed = refresh_sources('test1')
        self.assertFalse(refreshed['success'])
        self.assertFalse(refreshed['source_refresh']['source_read_success'])
        self.assertEqual(refreshed['source_refresh']['resource_count'], 0)
        self.assertEqual(refreshed['resource_count'], 1)
        with patch('app.source_review.requests.Session', return_value=self.timeout_session()):
            result = execute_background_job('refresh_source_resources', {'code': 'test1'})
        self.assertFalse(result['success'])
        self.assertEqual(result['resource_count'], 0)
        self.assertEqual(result['known_resource_count'], 1)
        self.assertTrue(result['review_required'])
        self.assertNotIn('已读取', result['message'])
        self.assertEqual(self.business(), before)

    def test_failed_refresh_job_is_terminal_without_replaying_or_marking_it_complete(self):
        queued = db.enqueue_background_job('refresh_source_resources', {'code': 'test1'}, dedupe_key='refresh_source_resources:test1')
        before = self.business()
        with patch('app.source_review.requests.Session', return_value=self.timeout_session()) as remote, patch.object(CD2Client, 'add_offline_task') as rpc:
            result = process_one_background_job()
        self.assertFalse(result['success'])
        self.assertEqual(remote.return_value.get.call_count, 1)
        rpc.assert_not_called()
        with db.get_db() as conn:
            job = conn.execute('SELECT status,attempts FROM background_jobs WHERE id=?', (queued['id'],)).fetchone()
            self.assertEqual(tuple(job), ('failed', 1))
        self.assertEqual(self.business(), before)

    def test_successful_read_reports_current_count_even_when_discoveries_keep_old_links(self):
        self.observe([magnet(1), magnet(2)])
        html = self.source_page('<a href="' + magnet(1) + '">resource</a>')
        with patch('app.source_review.requests.Session', return_value=self.page_session(html)):
            result = execute_background_job('refresh_source_resources', {'code': 'test1'})
        self.assertTrue(result['success'])
        self.assertTrue(result['source_read_success'])
        self.assertEqual(result['resource_count'], 1)
        self.assertEqual(result['known_resource_count'], 2)
        self.assertFalse(result['review_required'])
        self.assertIn('1 条当前', result['message'])

    def test_verified_empty_page_succeeds_as_missing_while_invalid_body_is_an_unsuccessful_attempt(self):
        for body, expected_success, expected_state in (
                (self.source_page('<p>No download links</p>'), True, 'missing'),
                ('<div>Unrecognized response</div>', False, 'invalid_page')):
            with self.subTest(expected_state=expected_state):
                with patch('app.source_review.requests.Session', return_value=self.page_session(body)):
                    result = review.check_source_page('test1')
                self.assertEqual(result['success'], expected_success)
                self.assertEqual(result['source_read_success'], expected_success)
                self.assertEqual(result['source_read_state'], expected_state)
                self.assertEqual(result['resource_count'], 0)
                self.assertTrue(result['review_required'])

    def test_invalid_source_url_is_an_explicit_failed_attempt_without_network_access(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET detail_url='https://untrusted.test/video/test1/'")
        with patch('app.source_review.requests.Session') as remote:
            result = review.check_source_page('test1')
        remote.assert_not_called()
        self.assertFalse(result['success'])
        self.assertFalse(result['source_read_success'])
        self.assertEqual(result['source_read_state'], 'invalid_page')
        self.assertTrue(result['review_required'])
        self.assertEqual(self.last_history()['state'], 'invalid_page')

    def test_untrusted_redirect_is_not_claimed_as_a_successful_source_read(self):
        session = self.page_session('')
        session.get.return_value.is_redirect = True
        session.get.return_value.headers = {'Location': 'https://untrusted.test/video/other/'}
        with patch('app.source_review.requests.Session', return_value=session):
            result = review.check_source_page('test1')
        self.assertEqual(session.get.call_count, 1)
        self.assertFalse(result['success'])
        self.assertFalse(result['source_read_success'])
        self.assertEqual(result['source_read_state'], 'redirect_conflict')
        self.assertTrue(result['review_required'])


if __name__ == '__main__':
    unittest.main()
