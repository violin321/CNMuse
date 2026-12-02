"""Known-taxonomy resolution and version-bound source observations."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from app import database as db
from app.actor_identity import remember_source_name
from app.source_metadata import (resolve_detail_terms, load_detail_cache, save_detail_cache,
                                 transfer_metadata_matches)
from app.source_parser import PARSER_VERSION


class SourceMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'source.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url,wordpress_tag_id) VALUES(1,'Main','https://madouqu.com/video/tag/main/',101)")
            conn.execute("INSERT INTO actors(id,name,tag_url,wordpress_tag_id) VALUES(2,'Other','https://madouqu.com/video/tag/other/',102)")
            conn.execute("INSERT INTO studios(name,slug,wordpress_category_id) VALUES('Studio','tx',720)")
            conn.execute("INSERT INTO videos(id,code,title,detail_url) VALUES(1,'tx001','Existing','https://madouqu.com/video/tx001/')")

    def tearDown(self):
        db.DB_PATH = self.old
        self.temp.cleanup()

    def detail(self):
        return {'code': 'tx001', 'detail_url': 'https://madouqu.com/video/tx001/',
                'parser_version': PARSER_VERSION, 'title': 'Actual title',
                'identity': {'verified': True, 'code': 'tx001',
                             'requested_url': 'https://madouqu.com/video/tx001/',
                             'final_url': 'https://madouqu.com/video/tx001/',
                             'canonical_url': 'https://madouqu.com/video/tx001/',
                             'main_article_count': 1, 'post_id': 201, 'template': 'entry'},
                'post_id': 201, 'wordpress_tag_ids': [101],
                'raw_actor_tags': [{'name': 'Main', 'url': 'https://madouqu.com/video/tag/main/', 'wordpress_tag_id': 101},
                                   {'name': 'Unknown', 'url': 'https://madouqu.com/video/tag/unknown/'}],
                'category_slugs': ['tx'], 'studio_names': [], 'warnings': []}

    def test_only_known_matching_terms_become_relationships(self):
        with db.get_db() as conn:
            result = resolve_detail_terms(conn, self.detail())
            self.assertEqual(result['actor_names'], ['Main'])
            self.assertEqual(result['verified_actor_ids'], [1])
            self.assertEqual(result['studio_names'], ['Studio'])
            self.assertIn('unknown_actor_tag', result['warnings'])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM actors').fetchone()[0], 2)

    def test_tag_id_or_url_name_conflict_does_not_attribute(self):
        for change in ({'wordpress_tag_id': 102}, {'url': 'https://madouqu.com/video/tag/other/'}):
            with self.subTest(change=change), db.get_db() as conn:
                detail = self.detail()
                detail['raw_actor_tags'] = [{**detail['raw_actor_tags'][0], **change}]
                self.assertEqual(resolve_detail_terms(conn, detail)['actor_names'], [])

    def test_known_name_with_unknown_url_and_no_term_evidence_is_not_verified(self):
        detail = self.detail()
        detail['raw_actor_tags'] = [{'name': 'Main', 'url': 'https://madouqu.com/video/tag/unconfirmed/'}]
        detail['wordpress_tag_ids'] = []
        with db.get_db() as conn:
            result = resolve_detail_terms(conn, detail)
        self.assertEqual(result['verified_actor_ids'], [])
        self.assertIn('unverified_actor_term', result['warnings'])

    def test_page_level_known_term_id_can_confirm_renamed_tag_url(self):
        detail = self.detail()
        detail['raw_actor_tags'] = [{'name': 'Main', 'url': 'https://madouqu.com/video/tag/new-slug/'}]
        with db.get_db() as conn:
            self.assertEqual(resolve_detail_terms(conn, detail)['verified_actor_ids'], [1])

    def test_source_urls_normalize_percent_case_and_known_host_aliases(self):
        detail = self.detail()
        detail['raw_actor_tags'] = [{'name': 'Main', 'url': 'https://www.madouqu.com/video/tag/%E6%B5%8B%E8%AF%95/'}]
        detail['wordpress_tag_ids'] = []
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET tag_url='https://madouqu.com/video/tag/%e6%b5%8b%e8%af%95/' WHERE id=1")
            self.assertEqual(resolve_detail_terms(conn, detail)['verified_actor_ids'], [1])

    def test_invalid_external_tag_url_cannot_use_label_or_page_id(self):
        detail = self.detail()
        detail['raw_actor_tags'] = [{'name': 'Main', 'url': 'https://external.test/video/tag/main/', 'wordpress_tag_id': 101}]
        with db.get_db() as conn:
            self.assertEqual(resolve_detail_terms(conn, detail)['verified_actor_ids'], [])

    def test_unknown_classification_has_no_invented_name(self):
        detail = self.detail(); detail['category_slugs'] = ['missing']; detail['studio_names'] = ['Invented']
        with db.get_db() as conn:
            resolved = resolve_detail_terms(conn, detail)
        self.assertEqual(resolved['category'], '')
        self.assertEqual(resolved['studio_names'], [])

    def test_cache_bound_to_version_url_time_and_stable_actor_id(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            save_detail_cache(conn, 1, detail)
            self.assertEqual(load_detail_cache(conn, 1, detail['detail_url'])['actor_names'], ['Main'])
            remember_source_name(conn, 1, "Main")
            conn.execute("UPDATE actors SET name='Renamed' WHERE id=1")
            self.assertEqual(load_detail_cache(conn, 1, detail['detail_url'])['actor_names'], ['Renamed'])
            self.assertIsNone(load_detail_cache(conn, 1, 'https://madouqu.com/video/tx002/'))
            conn.execute("UPDATE source_detail_cache SET parser_version='old'")
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))

    def test_cache_save_rejects_different_video_binding(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            conn.execute("INSERT INTO videos(id,code,title,detail_url) VALUES(2,'tx002','Other','https://madouqu.com/video/tx002/')")
            save_detail_cache(conn, 2, detail)
            self.assertIsNone(load_detail_cache(conn, 2, detail['detail_url']))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_detail_cache').fetchone()[0], 0)

    def test_cache_save_rejects_inconsistent_identity_urls(self):
        for key, value in [('requested_url', 'https://madouqu.com/video/other/'),
                           ('final_url', 'https://madouqu.com/?s=tx001'),
                           ('canonical_url', 'https://external.test/video/tx001/')]:
            with self.subTest(key=key), db.get_db() as conn:
                detail = resolve_detail_terms(conn, self.detail())
                detail['identity'][key] = value
                save_detail_cache(conn, 1, detail)
                self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))

    def test_cache_load_rechecks_video_and_all_identity_urls(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            save_detail_cache(conn, 1, detail)
            corrupt = dict(detail)
            corrupt['identity'] = {**detail['identity'], 'final_url': 'https://madouqu.com/video/other/'}
            conn.execute('UPDATE source_detail_cache SET detail_json=?', (json.dumps(corrupt),))
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))
            save_detail_cache(conn, 1, detail)
            conn.execute("UPDATE videos SET code='other' WHERE id=1")
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))

    def test_cache_re_resolves_actor_taxonomy_and_does_not_trust_saved_ids(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            save_detail_cache(conn, 1, detail)
            conn.execute('UPDATE actors SET wordpress_tag_id=999 WHERE id=1')
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))

    def test_cache_re_resolves_studio_mapping(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            save_detail_cache(conn, 1, detail)
            conn.execute("UPDATE studios SET slug='old-tx' WHERE name='Studio'")
            conn.execute("INSERT INTO studios(name,slug,wordpress_category_id) VALUES('New studio','tx',721)")
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))

    def test_cache_keeps_unknown_non_actor_observations_without_repeated_miss(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            save_detail_cache(conn, 1, detail)
            cached = load_detail_cache(conn, 1, detail['detail_url'])
        self.assertEqual(cached['verified_actor_ids'], [1])
        self.assertEqual(len(cached['raw_actor_tags']), 2)
        self.assertIn('unknown_actor_tag', cached['warnings'])

    def test_cache_save_rejects_tampered_verified_actor_ids(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            detail['verified_actor_ids'] = [2]
            save_detail_cache(conn, 1, detail)
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))

    def test_cache_accepts_explicit_legacy_missing_canonical_evidence(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail())
            detail['identity']['canonical_url'] = ''
            detail['identity']['template'] = 'legacy-rule'
            detail['warnings'].append('missing_canonical')
            save_detail_cache(conn, 1, detail)
            self.assertIsNotNone(load_detail_cache(conn, 1, detail['detail_url']))

    def test_expired_or_malformed_cache_is_a_miss(self):
        with db.get_db() as conn:
            detail = resolve_detail_terms(conn, self.detail()); save_detail_cache(conn, 1, detail)
            conn.execute('UPDATE source_detail_cache SET observed_at=?', ((datetime.now(timezone.utc)-timedelta(days=2)).isoformat(),))
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))
            save_detail_cache(conn, 1, detail)
            conn.execute("UPDATE source_detail_cache SET detail_json='[]'")
            self.assertIsNone(load_detail_cache(conn, 1, detail['detail_url']))


class TransferMetadataMatchTests(unittest.TestCase):
    def observation(self):
        return {'parser_version': PARSER_VERSION, 'code': 'tx001',
                'detail_url': 'https://madouqu.com/video/tx001/',
                'identity': {'verified': True, 'code': 'tx001'},
                'title': 'Verified title', 'actor_name': 'Main',
                'actor_names': ['Main'], 'verified_actor_ids': [1],
                'category': 'Studio', 'studio_names': ['Studio'], 'verified_studio_ids': [2],
                'publish_time': '2026-11-08', 'cover_url': 'https://images.example/cover.jpg'}

    def video(self, detail=None):
        return {**(detail or self.observation()), 'source': 'madouqu'}

    def test_verified_matching_scalars_are_eligible(self):
        detail = self.observation()
        self.assertTrue(transfer_metadata_matches(self.video(detail), detail))

    def test_legacy_transfer_scalar_drift_blocks_even_with_verified_actor(self):
        detail = self.observation()
        for key, value in [('title', 'Old title'), ('actor_name', 'Wrong actor'),
                           ('category', 'Old studio'), ('publish_time', '2020-01-01'),
                           ('cover_url', 'https://images.example/wrong.jpg')]:
            with self.subTest(field=key):
                self.assertFalse(transfer_metadata_matches({**self.video(detail), key: value}, detail))

    def test_manual_record_is_never_automatically_authorized(self):
        detail = self.observation()
        self.assertFalse(transfer_metadata_matches({**self.video(detail), 'source': 'manual'}, detail))

    def test_unknown_studio_is_allowed_only_when_both_categories_are_empty(self):
        detail = self.observation()
        detail.update(category='', studio_names=[], verified_studio_ids=[])
        self.assertTrue(transfer_metadata_matches(self.video(detail), detail))
        self.assertFalse(transfer_metadata_matches({**self.video(detail), 'category': 'Old studio'}, detail))

    def test_empty_optional_values_match_the_values_actually_sent(self):
        detail = self.observation()
        detail.update(publish_time='', cover_url='')
        self.assertTrue(transfer_metadata_matches({**self.video(detail), 'publish_time': None, 'cover_url': None}, detail))
        self.assertFalse(transfer_metadata_matches({**self.video(detail), 'cover_url': 'https://images.example/old.jpg'}, detail))

    def test_attribution_requires_stable_ids_and_matching_primary_names(self):
        for changes in ({'verified_actor_ids': []}, {'verified_actor_ids': [True]},
                        {'verified_actor_ids': [1, 1]}, {'actor_names': ['Other']},
                        {'verified_studio_ids': []}, {'studio_names': ['Other studio']},
                        {'identity': {'verified': False, 'code': 'tx001'}},
                        {'parser_version': 'old'}):
            with self.subTest(changes=changes):
                detail = {**self.observation(), **changes}
                self.assertFalse(transfer_metadata_matches(self.video(detail), detail))

    def test_detail_url_must_name_bound_work_but_keeps_valid_alias_spelling(self):
        detail = self.observation()
        self.assertTrue(transfer_metadata_matches({**self.video(detail),
            'detail_url': 'https://www.madouqu.com/video/TX001/'}, detail))
        for value in ('https://madouqu.com/video/tx002/', 'https://madouqu.com/?s=tx001',
                      'https://madouqu.com/video/tx001/?other=tx002'):
            with self.subTest(value=value):
                self.assertFalse(transfer_metadata_matches({**self.video(detail), 'detail_url': value}, detail))


if __name__ == '__main__':
    unittest.main()
