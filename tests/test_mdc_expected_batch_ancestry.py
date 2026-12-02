"""Prevent already completed watcher work from re-entering a recovery batch."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import unittest


BASE = Path(__file__).resolve().parents[1]
path = BASE / 'output/implementation/mdc-prefix-selector-20261110/batch52_expected.py'
if not path.is_file():
    raise unittest.SkipTest('Private batch recovery profile is not present in this checkout')
spec = importlib.util.spec_from_file_location('batch52_profile', path)
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)


class BatchAncestryTests(unittest.TestCase):
    def selection(self):
        original = json.loads(profile.batch.ANCESTOR_SELECTION.read_text())
        return {'schema_version': 1, 'candidates': [row for row in original['candidates']
                if row['code'] not in profile.batch.EXCLUDED_NATIVE_SUCCESS]}

    def test_exact_52_are_unchanged_descendants_of_original_63(self):
        selected = self.selection()
        self.assertEqual(len(selected['candidates']), 52)
        ancestry = profile.batch.selection_ancestry(selected)
        self.assertEqual(ancestry['ancestor_selected_count'], 63)
        self.assertEqual(len(ancestry['excluded_native_successful_codes']), 11)
        self.assertFalse({row['code'] for row in selected['candidates']} & profile.batch.SUCCESS8)

    def test_reselected_success_or_missing_work_is_rejected(self):
        original = json.loads(profile.batch.ANCESTOR_SELECTION.read_text())
        with self.assertRaisesRegex(ValueError, 'selection_not_exact_remaining_52'):
            profile.batch.selection_ancestry(original)
        selected = self.selection()
        selected['candidates'].pop()
        with self.assertRaisesRegex(ValueError, 'selection_not_exact_remaining_52'):
            profile.batch.selection_ancestry(selected)

    def test_changed_task_or_path_binding_is_rejected(self):
        for key, value in [('source_task_id', 99999), ('source_path_sha256', 'f' * 64)]:
            with self.subTest(key=key):
                selected = self.selection()
                selected['candidates'][0][key] = value
                with self.assertRaisesRegex(ValueError, 'ancestor_binding_changed'):
                    profile.batch.selection_ancestry(selected)


if __name__ == '__main__':
    unittest.main()
