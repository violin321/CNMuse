"""Safety preconditions for a reviewed recovery selection, without Docker."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest


spec = importlib.util.spec_from_file_location('mdc_expected_images', Path(__file__).resolve().parents[1] / 'scripts/mdc_expected_images.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'selection.json'
        self.value = {'schema_version': 1, 'candidates': [{'code': 'xjx-0756', 'source_task_id': 42,
                      'source_path_sha256': 'a' * 64}]}

    def arguments(self):
        self.path.write_text(json.dumps(self.value))
        return SimpleNamespace(selection=self.path,
                               confirm_selection_hash=hashlib.sha256(self.path.read_bytes()).hexdigest())

    def test_reviewed_selection_retains_exact_source_binding(self):
        requested, bindings, provenance = helper.selected_inputs(self.arguments())
        self.assertEqual(requested, ['xjx-0756'])
        self.assertEqual(bindings['xjx-0756'], {'source_task_id': 42, 'source_path_sha256': 'a' * 64})
        self.assertEqual(provenance['selected_count'], 1)

    def test_changed_selection_bytes_are_rejected(self):
        args = self.arguments()
        self.path.write_text(self.path.read_text() + '\n')
        with self.assertRaisesRegex(ValueError, 'reviewed_selection_hash_mismatch'):
            helper.selected_inputs(args)

    def test_duplicate_or_invalid_source_bindings_are_rejected(self):
        for field, value, reason in [('source_task_id', True, 'invalid_selection_source_task'),
                                    ('source_task_id', 0, 'invalid_selection_source_task'),
                                    ('source_path_sha256', 'a' * 63, 'invalid_selection_source_path_hash'),
                                    ('code', '../tx6085', 'invalid_or_duplicate_selection_code')]:
            with self.subTest(field=field, value=value):
                original = self.value['candidates'][0][field]
                self.value['candidates'][0][field] = value
                with self.assertRaisesRegex(ValueError, reason):
                    helper.selected_inputs(self.arguments())
                self.value['candidates'][0][field] = original
        self.value['candidates'].append(dict(self.value['candidates'][0]))
        with self.assertRaisesRegex(ValueError, 'invalid_or_duplicate_selection_code'):
            helper.selected_inputs(self.arguments())

    def test_explicit_code_interface_remains_bounded(self):
        requested, bindings, provenance = helper.selected_inputs(SimpleNamespace(codes='tx6085,xjx-0756'))
        self.assertEqual(requested, ['tx6085', 'xjx-0756'])
        self.assertEqual(bindings, {})
        self.assertEqual(provenance, {})
        for value in ['tx6085,tx6085', 'tx6085,', '../tx6085']:
            with self.assertRaisesRegex(ValueError, 'invalid_or_duplicate_codes'):
                helper.selected_inputs(SimpleNamespace(codes=value))


if __name__ == '__main__':
    unittest.main()
