"""Publication import proof cannot be borrowed from the original movie entry."""
from copy import deepcopy
import unittest

from app.publication_verification import match_publication_items


class PublicationVerificationTests(unittest.TestCase):
    def setUp(self):
        self.first = '/media/Neutral movie/Neutral movie - Original.strm'
        self.second = '/media/Neutral movie/Neutral movie - Supplement.strm'

    def test_item_path_and_its_media_source_are_one_exact_match(self):
        items = [{'Id': 'movie', 'Path': self.second,
                  'MediaSources': [{'Id': 'supplement', 'Path': self.second}]}]
        before = deepcopy(items)
        self.assertEqual(match_publication_items(items, [self.second]), {
            'verified': True,
            'matches': [{'path': self.second, 'item_id': 'movie', 'media_source_id': 'supplement'}],
            'missing_paths': [], 'ambiguous_paths': [],
        })
        self.assertEqual(items, before)

    def test_multiple_versions_in_one_item_are_verified_individually_in_expected_order(self):
        items = [{'Id': 'movie', 'Path': self.first, 'MediaSources': [
            {'Id': 'original', 'Path': self.first}, {'Id': 'supplement', 'Path': self.second}]}]
        result = match_publication_items(items, [self.second, self.first])
        self.assertTrue(result['verified'])
        self.assertEqual([row['media_source_id'] for row in result['matches']], ['supplement', 'original'])

    def test_original_item_never_proves_supplement_import_by_name_or_code(self):
        items = [{'Id': 'original', 'Path': self.first, 'Name': self.second,
                  'OriginalTitle': self.second, 'ProviderIds': {'source': 'same-code'}}]
        result = match_publication_items(items, [self.second])
        self.assertFalse(result['verified'])
        self.assertEqual(result['missing_paths'], [self.second])
        self.assertEqual(result['matches'], [])

    def test_mapping_and_strm_extension_must_be_supplied_by_caller(self):
        for other in (self.second.replace('/media/', '/115/'), self.second.replace('.strm', '.mp4'),
                      self.second.upper(), '/other/' + self.second.rsplit('/', 1)[1]):
            with self.subTest(other=other):
                result = match_publication_items([{'Id': 'movie', 'Path': other}], [self.second])
                self.assertFalse(result['verified'])
                self.assertEqual(result['missing_paths'], [self.second])

    def test_every_part_must_be_present_and_unique(self):
        result = match_publication_items([{'Id': 'part-one', 'Path': self.first}], [self.second, self.first])
        self.assertFalse(result['verified'])
        self.assertEqual(result['missing_paths'], [self.second])
        self.assertEqual([row['path'] for row in result['matches']], [self.first])

    def test_two_items_claiming_the_same_exact_path_are_ambiguous(self):
        result = match_publication_items([
            {'Id': 'old', 'Path': self.second}, {'Id': 'new', 'Path': self.second},
        ], [self.second])
        self.assertFalse(result['verified'])
        self.assertEqual(result['ambiguous_paths'], [self.second])
        self.assertEqual(result['matches'], [])

    def test_two_media_sources_claiming_the_same_exact_path_are_ambiguous(self):
        result = match_publication_items([{'Id': 'movie', 'Path': self.second, 'MediaSources': [
            {'Id': 'one', 'Path': self.second}, {'Id': 'two', 'Path': self.second},
        ]}], [self.second])
        self.assertFalse(result['verified'])
        self.assertEqual(result['ambiguous_paths'], [self.second])

    def test_one_media_source_id_cannot_prove_two_distinct_expected_files(self):
        result = match_publication_items([{'Id': 'movie', 'MediaSources': [
            {'Id': 'shared', 'Path': self.first}, {'Id': 'shared', 'Path': self.second},
        ]}], [self.second, self.first])
        self.assertFalse(result['verified'])
        self.assertEqual(result['ambiguous_paths'], [self.second, self.first])
        self.assertEqual(result['matches'], [])

    def test_identical_response_duplicates_and_optional_source_id_do_not_create_ambiguity(self):
        item = {'Id': 'movie', 'Path': self.second,
                'MediaSources': [{'Path': self.second}, {'Id': 'source', 'Path': self.second}]}
        result = match_publication_items([item, deepcopy(item), {'Id': 'movie', 'Path': self.second}], [self.second])
        self.assertTrue(result['verified'])
        self.assertEqual(result['matches'][0]['media_source_id'], 'source')

    def test_item_path_without_media_source_is_a_valid_exact_match(self):
        result = match_publication_items([{'Id': 'movie', 'Path': self.second}], [self.second])
        self.assertTrue(result['verified'])
        self.assertIsNone(result['matches'][0]['media_source_id'])

    def test_malformed_or_unidentified_external_entries_are_not_evidence(self):
        items = [None, 'value', {}, {'Path': self.second}, {'Id': 'movie', 'Path': '../' + self.second},
                 {'Id': 'movie', 'MediaSources': [None, 'value', {'Path': self.second + '\n'}]},
                 {'Id': 'movie', 'Path': 'https://example.test/' + self.second}]
        result = match_publication_items(items, [self.second])
        self.assertFalse(result['verified'])
        self.assertEqual(result['missing_paths'], [self.second])

    def test_expected_paths_must_be_absolute_distinct_and_bounded(self):
        cases = [[], [self.second] * 2, [self.second, self.second.upper()], [self.second] * 51,
                 ['relative/movie.strm'], ['/media/../movie.strm'], ['/media//movie.strm'],
                 [self.second + '\x00'], [self.second + '\n'], None]
        for paths in cases:
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                match_publication_items([], paths)
        with self.assertRaises(ValueError):
            match_publication_items({}, [self.second])

    def test_windows_absolute_paths_are_supported_without_guessing_case_or_separators(self):
        path = 'D:\\Movies\\Neutral\\Supplement.strm'
        self.assertTrue(match_publication_items([{'Id': 'movie', 'Path': path}], [path])['verified'])
        self.assertFalse(match_publication_items([{'Id': 'movie', 'Path': path.replace('\\', '/')}], [path])['verified'])


if __name__ == '__main__':
    unittest.main()
