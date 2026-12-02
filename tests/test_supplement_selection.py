"""Supplement publication manifests use only reviewed, current physical files."""
from copy import deepcopy
import unittest

from app.supplement_selection import build_selection


class SupplementSelectionTests(unittest.TestCase):
    def setUp(self):
        self.batch = {'id': 7, 'state': 'reviewed', 'root': '/115/staging/test1--supplement'}
        self.members = [
            {'id': 11, 'batch_id': 7, 'status': 'success', 'decision': 'alternative',
             'identity': 'btih:first', 'staging_folder': self.batch['root'] + '/resource-first',
             'selected_paths': '["disc/one.mp4", "disc/two.mp4"]'},
            {'id': 12, 'batch_id': 7, 'status': 'uncertain', 'decision': 'parts',
             'identity': 'ed2k:second', 'staging_folder': self.batch['root'] + '/resource-second',
             'selected_paths': ['disc/one.mp4']},
        ]
        self.candidates = {
            11: [{'path': 'disc/one.mp4', 'size': 101}, {'path': 'disc/two.mp4', 'size': 202},
                 {'path': 'unreviewed.mp4', 'size': 303}],
            12: [{'path': 'disc/one.mp4', 'size': 404}],
        }

    def build(self, selected=None, mode='single'):
        return build_selection(self.batch, self.members,
                               selected if selected is not None else [{'member_id': 11, 'path': 'disc/one.mp4'}],
                               mode, self.candidates)

    def test_single_manifest_is_server_derived_and_does_not_mutate_snapshots(self):
        before = deepcopy((self.batch, self.members, self.candidates))
        manifest = self.build([{'member_id': 11, 'path': 'disc/one.mp4',
                               'staging_folder': '/unrelated', 'size': 999}])
        self.assertEqual(manifest, [{
            'member_id': 11, 'identity': 'btih:first',
            'staging_folder': self.batch['root'] + '/resource-first',
            'path': 'disc/one.mp4', 'size': 101,
        }])
        self.assertEqual((self.batch, self.members, self.candidates), before)

    def test_cross_link_parts_preserve_explicit_order_and_same_basename(self):
        chosen = [{'member_id': 12, 'path': 'disc/one.mp4'},
                  {'member_id': 11, 'path': 'disc/two.mp4'},
                  {'member_id': 11, 'path': 'disc/one.mp4'}]
        manifest = self.build(chosen, 'parts')
        self.assertEqual([row['member_id'] for row in manifest], [12, 11, 11])
        self.assertEqual([row['size'] for row in manifest], [404, 202, 101])
        self.assertEqual([row['path'] for row in manifest], ['disc/one.mp4', 'disc/two.mp4', 'disc/one.mp4'])

    def test_only_completed_batch_is_publishable(self):
        for state in ('review', 'published', '', None):
            with self.subTest(state=state):
                self.batch['state'] = state
                with self.assertRaisesRegex(ValueError, '完成'):
                    self.build()

    def test_only_same_work_review_decisions_are_publishable(self):
        for decision in ('pending', 'duplicate', 'collection', 'unrelated', 'deferred', None):
            with self.subTest(decision=decision):
                self.members[0]['decision'] = decision
                with self.assertRaisesRegex(ValueError, '同作'):
                    self.build()

    def test_accepted_or_uncertain_submission_still_needs_landed_candidate(self):
        for status in ('pending', 'rejected', 'failed', None):
            with self.subTest(status=status):
                self.members[0]['status'] = status
                with self.assertRaisesRegex(ValueError, '落盘'):
                    self.build()
        self.members[0]['status'] = 'success'
        self.candidates[11] = []
        with self.assertRaisesRegex(ValueError, '落盘候选'):
            self.build()

    def test_unreviewed_file_and_stale_case_change_are_rejected(self):
        for path in ('unreviewed.mp4', 'disc/ONE.mp4', 'missing.mp4'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.build([{'member_id': 11, 'path': path}])

    def test_counts_and_modes_cannot_silently_deduplicate(self):
        one = [{'member_id': 11, 'path': 'disc/one.mp4'}]
        for mode, refs in [('single', []), ('single', one * 2), ('parts', one),
                           ('parts', one * 51), ('collection', one)]:
            with self.subTest(mode=mode, count=len(refs)), self.assertRaises(ValueError):
                self.build(refs, mode)
        with self.assertRaisesRegex(ValueError, '重复'):
            self.build(one * 2, 'parts')

    def test_untrusted_reference_paths_never_become_capabilities(self):
        invalid = ('/disc/one.mp4', '../one.mp4', 'disc/../one.mp4', 'disc//one.mp4',
                   'disc/./one.mp4', 'disc\\one.mp4', 'disc/one.mp4\x00',
                   'disc/one.mp4\n', 'disc/one.mp4\r', ' disc/one.mp4', 'disc/one.mp4 ')
        for path in invalid:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.build([{'member_id': 11, 'path': path}])

    def test_wrong_batch_unknown_or_ambiguous_member_is_rejected(self):
        with self.assertRaises(ValueError):
            self.build([{'member_id': 99, 'path': 'disc/one.mp4'}])
        self.members[0]['batch_id'] = 8
        with self.assertRaisesRegex(ValueError, '当前补充批次'):
            self.build()
        self.members[0]['batch_id'] = 7
        self.members.append(deepcopy(self.members[0]))
        with self.assertRaisesRegex(ValueError, '重复记录'):
            self.build()

    def test_stage_must_be_strict_descendant_of_exact_batch_root(self):
        for folder in (self.batch['root'], self.batch['root'] + '-other/resource',
                       '/115/original/test1', self.batch['root'] + '/../resource',
                       self.batch['root'] + '//resource', '115/staging/resource'):
            with self.subTest(folder=folder):
                self.members[0]['staging_folder'] = folder
                with self.assertRaises(ValueError):
                    self.build()

    def test_casefold_duplicate_physical_files_and_candidates_are_rejected(self):
        self.candidates[11].append({'path': 'disc/ONE.mp4', 'size': 101})
        with self.assertRaisesRegex(ValueError, '重名候选'):
            self.build()
        self.candidates[11].pop()
        self.members[1]['staging_folder'] = self.members[0]['staging_folder'].upper().replace('/115/STAGING/', '/115/staging/').replace('TEST1--SUPPLEMENT', 'test1--supplement')
        self.members[1]['selected_paths'] = ['DISC/ONE.mp4']
        self.candidates[12] = [{'path': 'DISC/ONE.mp4', 'size': 101}]
        with self.assertRaisesRegex(ValueError, '重复发布'):
            self.build([{'member_id': 11, 'path': 'disc/one.mp4'},
                        {'member_id': 12, 'path': 'DISC/ONE.mp4'}], 'parts')

    def test_invalid_landing_size_and_review_manifest_are_rejected(self):
        for size in (0, -1, True, '101', 101.0, None):
            with self.subTest(size=size):
                self.candidates[11][0]['size'] = size
                with self.assertRaisesRegex(ValueError, '大小'):
                    self.build()
        self.candidates[11][0]['size'] = 101
        for paths in ('invalid-json', '{}', None, ['disc/one.mp4', 'DISC/ONE.mp4']):
            with self.subTest(paths=paths):
                self.members[0]['selected_paths'] = paths
                with self.assertRaises(ValueError):
                    self.build()

    def test_invalid_ids_and_missing_snapshot_fail_locally(self):
        for member_id in (True, 0, -1, '11', None):
            with self.subTest(member_id=member_id), self.assertRaises(ValueError):
                self.build([{'member_id': member_id, 'path': 'disc/one.mp4'}])
        self.candidates.pop(11)
        with self.assertRaisesRegex(ValueError, '缺少'):
            self.build()

    def test_string_candidate_map_keys_and_trailing_server_folder_slash_are_supported(self):
        self.batch['root'] += '/'
        self.members[0]['staging_folder'] += '/'
        self.candidates['11'] = self.candidates.pop(11)
        self.assertEqual(self.build()[0]['staging_folder'], self.members[0]['staging_folder'].rstrip('/'))


if __name__ == '__main__':
    unittest.main()
