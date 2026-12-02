"""A failed or stale source read cannot establish that a primary disappeared."""
from datetime import datetime, timedelta
import unittest

from app.cd2_client import CD2Client
from app.source_change_review import source_review_context


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040x}'


class SourcePresenceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 19, 18)
        self.video = {'id': 1, 'code': 'test1', 'magnet': magnet(1)}
        self.check = {'state': 'ok', 'failures': 0,
                      'last_checked_at': self.now.isoformat(),
                      'current_identities': [CD2Client.magnet_identity(magnet(1))]}

    def context(self):
        return source_review_context(self.video, self.check, [], now=self.now)

    def test_failed_read_with_retained_ok_and_changed_primary_is_unknown(self):
        self.video['magnet'] = 'ed2k://|file|neutral.mp4|100|0123456789abcdef0123456789abcdef|/'
        self.check.update(failures=2, note='源页已核对')
        context = self.context()
        self.assertFalse(context['primary_in_current'])
        self.assertEqual(context['primary_presence'], 'unknown')
        self.assertNotIn('已不在', context['primary_presence_message'])
        self.assertFalse(context['can_transfer'])

    def test_failed_read_retains_old_matching_link_without_claiming_current_verification(self):
        self.check['failures'] = 1
        context = self.context()
        self.assertTrue(context['primary_in_current'])
        self.assertEqual(context['primary_presence'], 'unknown')

    def test_successful_matching_evidence_is_present(self):
        context = self.context()
        self.assertEqual(context['primary_presence'], 'present')
        self.assertEqual(context['primary_presence_message'], '')

    def test_only_verified_current_mismatch_can_be_not_listed(self):
        self.check.update(state='magnet_conflict', current_identities=[CD2Client.magnet_identity(magnet(2))])
        context = self.context()
        self.assertEqual(context['primary_presence'], 'not_listed')
        self.assertIn('链接不同', context['primary_presence_message'])
        self.assertNotIn('已不在', context['primary_presence_message'])

    def test_cross_protocol_links_require_content_review_without_assuming_equivalence(self):
        self.video['magnet'] = 'ed2k://|file|neutral.mp4|100|0123456789abcdef0123456789abcdef|/'
        self.check['state'] = 'magnet_conflict'
        context = self.context()
        self.assertEqual(context['primary_presence'], 'not_listed')
        self.assertIn('ed2k', context['primary_presence_message'])
        self.assertIn('Magnet', context['primary_presence_message'])
        self.assertIn('内容', context['primary_presence_message'])

    def test_stale_invalid_future_or_redirected_evidence_is_unknown(self):
        cases = [
            {'last_checked_at': (self.now - timedelta(hours=25)).isoformat()},
            {'last_checked_at': (self.now + timedelta(hours=1)).isoformat()},
            {'last_checked_at': 'invalid'}, {'state': 'redirect'},
            {'state': 'redirect_conflict'}, {'state': 'network_error'}, {'state': 'invalid_page'},
        ]
        for change in cases:
            with self.subTest(change=change):
                self.setUp()
                self.check.update(state='magnet_conflict', current_identities=[CD2Client.magnet_identity(magnet(2))])
                self.check.update(change)
                self.assertEqual(self.context()['primary_presence'], 'unknown')

    def test_changed_local_primary_requires_new_relationship_check(self):
        self.video['magnet'] = magnet(2)
        self.assertEqual(self.context()['primary_presence'], 'unknown')

    def test_successful_missing_links_is_not_the_same_as_failed_read(self):
        self.check.update(state='missing', current_identities=[])
        context = self.context()
        self.assertEqual(context['primary_presence'], 'not_listed')
        self.assertIn('未列出', context['primary_presence_message'])
        self.assertFalse(context['can_transfer'])

    def test_invalid_or_incoherent_empty_identity_evidence_is_unknown(self):
        for state in ('ok', 'magnet_conflict', 'missing'):
            for raw in ('broken-json', {}, [None], [''], ['not-an-identity'], ['magnet:invalid'], None):
                with self.subTest(state=state, raw=raw):
                    self.check.update(state=state, current_identities=raw)
                    self.assertEqual(self.context()['primary_presence'], 'unknown')
        for state in ('ok', 'magnet_conflict'):
            with self.subTest(state=state, raw=[]):
                self.check.update(state=state, current_identities=[])
                self.assertEqual(self.context()['primary_presence'], 'unknown')

    def test_valid_serialized_empty_missing_evidence_is_not_listed(self):
        self.check.update(state='missing', current_identities='[]')
        self.assertEqual(self.context()['primary_presence'], 'not_listed')

    def test_no_check_has_no_absence_claim(self):
        self.check = None
        self.assertEqual(self.context()['primary_presence'], 'unknown')
