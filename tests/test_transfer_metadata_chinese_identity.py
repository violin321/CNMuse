"""Transfer eligibility keeps the cache policy while accepting Chinese slugs."""
import copy
import json
import os
import tempfile
import unittest
from urllib.parse import quote

from app import database as db
from app.source_metadata import (
    load_detail_cache, resolve_detail_terms, save_detail_cache,
    transfer_metadata_matches,
)
from app.source_parser import PARSER_VERSION


class ChineseTransferMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        previous = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'source.db')
        self.addCleanup(setattr, db, 'DB_PATH', previous)
        db.init_db()
        self.slug = quote('中文作品第二部', safe='').lower()
        self.url = 'https://madouqu.com/video/' + self.slug + '/'
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url,wordpress_tag_id)VALUES(1,'Main','https://madouqu.com/video/tag/main/',101)")
            conn.execute("INSERT INTO studios(id,name,slug,wordpress_category_id)VALUES(2,'Studio','tx',720)")
            conn.execute("INSERT INTO videos(id,code,title,detail_url,actor_name,category,publish_time,cover_url,source)VALUES(1,?,'Verified title',?,'Main','Studio','2026-11-12','https://images.example/cover.jpg','madouqu')", (self.slug, self.url))

    def observation(self):
        return {'code': self.slug, 'detail_url': self.url,
                'parser_version': PARSER_VERSION, 'title': 'Verified title',
                'actor_name': 'Main', 'actor_names': ['Main'], 'verified_actor_ids': [1],
                'category': 'Studio', 'studio_names': ['Studio'], 'verified_studio_ids': [2],
                'publish_time': '2026-11-12', 'cover_url': 'https://images.example/cover.jpg',
                'identity': {'verified': True, 'code': self.slug,
                             'requested_url': self.url, 'final_url': self.url,
                             'canonical_url': self.url, 'main_article_count': 1,
                             'post_id': 201, 'template': 'entry'},
                'post_id': 201, 'wordpress_tag_ids': [101],
                'raw_actor_tags': [{'name': 'Main', 'url': 'https://madouqu.com/video/tag/main/', 'wordpress_tag_id': 101}],
                'category_slugs': ['tx'], 'warnings': []}

    def video(self, detail=None):
        return {**(detail or self.observation()), 'source': 'madouqu'}

    def test_verified_chinese_cache_reaches_transfer_eligibility(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.observation())
            save_detail_cache(conn, 1, detail)
            observed = load_detail_cache(conn, 1, self.url)
            video = dict(conn.execute('SELECT * FROM videos WHERE id=1').fetchone())
        self.assertIsNotNone(observed)
        self.assertTrue(transfer_metadata_matches(video, observed))

    def test_unicode_and_percent_case_spellings_keep_one_exact_identity(self):
        detail = self.observation()
        for code in (self.slug, self.slug.upper(), '中文作品第二部'):
            for url in (self.url, self.url.replace(self.slug, self.slug.upper()),
                        'https://www.madouqu.com/video/中文作品第二部/'):
                with self.subTest(code=code, url=url):
                    video = {**self.video(detail), 'code': code, 'detail_url': url}
                    observed = copy.deepcopy(detail)
                    observed['code'] = code
                    observed['identity']['code'] = code
                    self.assertTrue(transfer_metadata_matches(video, observed))

    def test_ascii_case_is_equivalent_but_hyphenated_identity_is_not_collapsed(self):
        for code in ('TX-16', 'tx16', 'JDSY-280-2'):
            detail = self.observation()
            detail.update(code=code, detail_url='https://madouqu.com/video/' + code + '/')
            detail['identity']['code'] = code
            self.assertTrue(transfer_metadata_matches({**self.video(detail), 'code': code.lower()}, detail))
            self.assertFalse(transfer_metadata_matches({**self.video(detail), 'code': code + '-2'}, detail))

    def test_invalid_encoded_or_different_chinese_identity_never_matches(self):
        for code in ('中文作品第三部', '%e4%b8%ad%2f文', '%e4%b8%ad%5c文', '%e4%b8', '%xx', '%25e4%25b8%25ad', '%74x4'):
            with self.subTest(code=code):
                detail = self.observation()
                detail['code'] = code
                detail['identity']['code'] = code
                self.assertFalse(transfer_metadata_matches(self.video(), detail))

    def test_matching_malformed_spellings_cannot_authorize_a_transfer(self):
        for code in ('%e4%b8%ad%2f文', '%e4%b8%ad%5c文', '%e4%b8', '%xx',
                     '%25e4%25b8%25ad', '%74x4', '中文%00作品', '中文😀作品'):
            with self.subTest(code=code):
                detail = self.observation()
                detail.update(code=code, detail_url='https://madouqu.com/video/' + code + '/')
                detail['identity']['code'] = code
                self.assertFalse(transfer_metadata_matches(self.video(detail), detail))

    def test_different_url_search_query_or_credentials_never_match(self):
        for url in ('https://madouqu.com/video/中文作品第三部/',
                    'https://madouqu.com/?s=' + self.slug,
                    self.url + '?other=1', self.url + '#fragment',
                    'https://user:password@madouqu.com/video/' + self.slug + '/',
                    'https://madouqu.com:bad/video/' + self.slug + '/'):
            with self.subTest(url=url):
                self.assertFalse(transfer_metadata_matches({**self.video(), 'detail_url': url}, self.observation()))

    def test_cache_rejects_external_or_wrong_canonical_before_transfer_check(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.observation())
            save_detail_cache(conn, 1, detail)
            for key, value in (('canonical_url', 'https://outside.test/video/' + self.slug + '/'),
                               ('final_url', 'https://madouqu.com/video/中文作品第三部/')):
                corrupt = copy.deepcopy(detail)
                corrupt['identity'][key] = value
                conn.execute('UPDATE source_detail_cache SET detail_json=?WHERE video_id=1', (json.dumps(corrupt),))
                self.assertIsNone(load_detail_cache(conn, 1, self.url))

    def test_chinese_normalization_does_not_authorize_manual_or_scalar_drift(self):
        detail = self.observation()
        for change in ({'source': 'manual'}, {'title': 'Other'}, {'actor_name': 'Other'},
                       {'category': 'Other'}, {'publish_time': '2020-01-01'},
                       {'cover_url': 'https://images.example/wrong.jpg'}):
            with self.subTest(change=change):
                self.assertFalse(transfer_metadata_matches({**self.video(detail), **change}, detail))


if __name__ == '__main__':
    unittest.main()
