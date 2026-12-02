"""One exact source segment; no aliases for unsafe or unrelated paths."""
import unittest
from urllib.parse import quote

from app.source_identity import normalize_detail_slug, detail_slug_path


class SourceIdentityTests(unittest.TestCase):
    def test_ascii_preserves_separators_and_casefolds(self):
        self.assertEqual(normalize_detail_slug('TX-001_a'), 'tx-001_a')

    def test_chinese_unicode_and_utf8_encoding_have_one_exact_identity(self):
        slug = '测试作品TX-1'
        expected = quote(slug.casefold(), safe='-_').lower()
        for value in (slug, quote(slug), quote(slug).lower()):
            with self.subTest(value=value):
                self.assertEqual(normalize_detail_slug(value), expected)
                self.assertEqual(detail_slug_path(value), expected)

    def test_rejects_nonsegment_ambiguous_or_invalid_encoding(self):
        for value in ('', '.', '..', 'tag', 'PAGE', '%74x001', '测试%54X1', '%e6%b5%8b%e8%af%95%54x1', '%252f', '%E4%B8', '%FF', '%zz',
                      '测试/作品', '测试%2f作品', '测试%5c作品', '测试%252f作品', '测试 作品',
                      '测试%20作品', '测试%00作品', '测试\n作品', '测试?x=1', '测试#other',
                      '测试%3fother', 'https://madouqu.com/video/测试/', 'café', '测试。'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_detail_slug(value)
