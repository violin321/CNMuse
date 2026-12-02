"""SQLite-only registrar acceptance/negative cases; no network or publisher."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import sqlite3
import unittest

from app.mdc_compat import WorkMapping
from app.source_metadata import resolve_detail_terms, save_detail_cache
from app.source_parser import PARSER_VERSION
from scripts.mdc_mapping_registration_poc import (
    CandidateRegistry, RegistrationError, RegistrationPolicy, cache_digest,
    canonical, path_sha, reservation_digest, resolve_mapping, taxonomy_digest,
    wait_for_mapping,
)


class RegistrationPoCTests(unittest.TestCase):
    def setUp(self):
        self.cn = sqlite3.connect(':memory:')
        self.mdc = sqlite3.connect(':memory:')
        self.cn.row_factory = self.mdc.row_factory = sqlite3.Row
        self.cn.executescript('''
            CREATE TABLE videos(id INTEGER PRIMARY KEY,code,detail_url,source,title,actor_name,category,publish_time,cover_url,download_status,mdc_status,resource_staging_folder);
            CREATE TABLE download_tasks(id INTEGER PRIMARY KEY,video_id,video_code,status,staging_folder,dest_folder,external_task_id,updated_at);
            CREATE TABLE source_detail_cache(video_id INTEGER PRIMARY KEY,parser_version,observed_at,detail_url,detail_json);
            CREATE TABLE actors(id INTEGER PRIMARY KEY,name,tag_url,wordpress_tag_id,canonical_actor_id);
            CREATE TABLE actor_source_aliases(name,actor_id);
            CREATE TABLE studios(id INTEGER PRIMARY KEY,name,slug,source_url,wordpress_category_id);
            CREATE TABLE system_settings(key PRIMARY KEY,value);
            INSERT INTO system_settings VALUES('base_url','https://madouqu.com');
            INSERT INTO system_settings VALUES('source_url_aliases','www.madouqu.com');
            INSERT INTO actors VALUES(1,'Known Actor','https://madouqu.com/video/tag/known/',101,NULL);
            INSERT INTO studios VALUES(2,'Known Studio','tx',NULL,201);
            INSERT INTO videos VALUES(11,'tx900001','https://madouqu.com/video/tx900001/','madouqu','Actual title','Known Actor','Known Studio','2026-11-10T00:00:00+00:00','https://images.example/cover.jpg','success','ready_for_mdc','/staging/tx900001');
            INSERT INTO download_tasks VALUES(41,11,'tx900001','success','/staging/tx900001','/media/cn/actor/tx900001','external-123','generation-1');
        ''')
        self.mdc.execute('CREATE TABLE task(id INTEGER PRIMARY KEY,source_path,number,status,stage,parse_result,started_at)')
        self.now = datetime.now(timezone.utc)
        self.source = '/watch/cn/actor/tx900001/a-name-with-no-code.mp4'
        self.detail = {'code': 'tx900001', 'detail_url': 'https://madouqu.com/video/tx900001/',
            'parser_version': PARSER_VERSION, 'title': 'Actual title',
            'publish_time': '2026-11-10T00:00:00+00:00', 'cover_url': 'https://images.example/cover.jpg',
            'identity': {'verified': True, 'code': 'tx900001', 'requested_url': 'https://madouqu.com/video/tx900001/',
                         'final_url': 'https://madouqu.com/video/tx900001/', 'canonical_url': 'https://madouqu.com/video/tx900001/',
                         'main_article_count': 1, 'post_id': 555, 'template': 'entry'},
            'post_id': 555, 'wordpress_tag_ids': [101],
            'raw_actor_tags': [{'name': 'Known Actor', 'url': 'https://madouqu.com/video/tag/known/', 'wordpress_tag_id': 101}],
            'category_slugs': ['tx'], 'studio_names': [], 'warnings': []}
        save_detail_cache(self.cn, 11, resolve_detail_terms(self.cn, self.detail))
        self.parsed = {'id': 'UNRELATED-123', 'category': 'CN', 'file_path': self.source}
        self.mdc.execute('INSERT INTO task VALUES(71,?,?,1,200,?,?)',
            (self.source, 'UNRELATED-123', json.dumps(self.parsed), self.now.isoformat()))
        self.policy = RegistrationPolicy('/watch/cn', '/media/cn', 'f' * 64)
        self.key = b'test-only-publication-key-not-production'
        reservation = dict(self.cn.execute('SELECT * FROM download_tasks').fetchone())
        self.claim = {'schema_version': 1, 'claim_id': '1' * 32, 'video_id': 11, 'source_code': 'tx900001',
            'detail_url': self.detail['detail_url'], 'reservation_task_id': 41,
            'reservation_digest': reservation_digest(reservation), 'resource_staging_folder': '/staging/tx900001',
            'published_source_path': self.source, 'source_path_sha256': path_sha(self.source),
            'file_size': 200 * 1024 * 1024, 'file_generation': 'e' * 64,
            'publication_state': 'published', 'unique_main_file': True, 'readback_confirmed': True,
            'published_at': (self.now-timedelta(seconds=1)).isoformat(), 'readback_at': self.now.isoformat(),
            'expires_at': (self.now+timedelta(seconds=30)).isoformat(),
            'cache_digest': cache_digest(self.cn, 11), 'taxonomy_digest': taxonomy_digest(self.cn),
            'parser_version': PARSER_VERSION, 'watcher_config_revision': 'f' * 64}
        self.cn.commit(); self.mdc.commit()
        self.cn.execute('PRAGMA query_only=ON'); self.mdc.execute('PRAGMA query_only=ON')

    def tearDown(self):
        self.cn.close(); self.mdc.close()

    def envelope(self, claim=None):
        claim = deepcopy(claim or self.claim)
        return {'claim': claim, 'mac': hmac.new(self.key, canonical(claim), hashlib.sha256).hexdigest()}

    def resolve(self, *, claim=None, number='UNRELATED-123', envelope=None):
        return resolve_mapping(self.cn, self.mdc, envelope or self.envelope(claim), number,
                               policy=self.policy, publication_key=self.key, now=self.now)

    def mutate(self, conn, sql, args=()):
        conn.execute('PRAGMA query_only=OFF'); conn.execute(sql, args); conn.commit(); conn.execute('PRAGMA query_only=ON')

    def rejected(self, reason, **kwargs):
        with self.assertRaisesRegex(RegistrationError, reason):
            self.resolve(**kwargs)

    def test_actual_parse_id_is_used_without_guessing_source_alias_or_basename(self):
        before = (self.cn.total_changes, self.mdc.total_changes)
        result = self.resolve()
        self.assertEqual(result.mapping, WorkMapping('tx900001', 'UNRELATED-123', self.detail['detail_url'], 71, path_sha(self.source)))
        self.assertEqual((self.cn.total_changes, self.mdc.total_changes), before)
        registry = CandidateRegistry()
        self.assertEqual(registry.activate(result, revalidate=self.resolve)['source_task_id'], 71)
        self.assertEqual(registry.activate(result, revalidate=self.resolve)['mdc_number'], 'UNRELATED-123')

    def test_request_number_is_not_normalized_or_guessed(self):
        for number in ('tx900001', 'UNRELATED123', 'unrelated-123', 'UNRELATED-0123', None):
            with self.subTest(number=number):
                self.rejected('request_parse_identity_conflict|invalid_request_number', number=number)

    def test_wrong_exact_path_and_other_filename_cannot_register(self):
        for path in ('/watch/cn/actor/tx900001/other.mp4', '/watch/cn/other/a-name-with-no-code.mp4'):
            with self.subTest(path=path):
                claim = {**self.claim, 'published_source_path': path, 'source_path_sha256': path_sha(path)}
                self.rejected('active_task_path_conflict|unconfirmed_publication_target', claim=claim)

    def test_duplicate_active_task_and_queued_same_path_are_ambiguous(self):
        self.mutate(self.mdc, 'INSERT INTO task SELECT 72,source_path,number,0,0,parse_result,started_at FROM task')
        self.rejected('ambiguous_active_task')

    def test_same_number_on_another_active_path_refuses(self):
        self.mutate(self.mdc, "INSERT INTO task SELECT 72,'/another/movie.mp4',number,1,200,parse_result,started_at FROM task")
        self.rejected('ambiguous_active_task')

    def test_wrong_stage_failed_task_wrong_category_and_parse_path_refuse(self):
        for sql, args, reason in (
            ('UPDATE task SET stage=100', (), 'wrong_active_task_stage'),
            ('UPDATE task SET status=-1', (), 'missing_active_task'),
            ('UPDATE task SET parse_result=?', (json.dumps({**self.parsed, 'category': 'JAV'}),), 'request_parse_identity_conflict'),
            ('UPDATE task SET parse_result=?', (json.dumps({**self.parsed, 'file_path': '/other/file.mp4'}),), 'request_parse_identity_conflict'),
            ('UPDATE task SET parse_result=NULL', (), 'missing_parse_result'),
            ('UPDATE task SET started_at=?', ((self.now-timedelta(minutes=3)).isoformat(),), 'task_outside_publication_window')):
            with self.subTest(sql=sql, args=args):
                self.mutate(self.mdc, sql, args)
                self.rejected(reason)
                self.mutate(self.mdc, 'UPDATE task SET status=1,stage=200,parse_result=?,started_at=?', (json.dumps(self.parsed), self.now.isoformat()))

    def test_old_cache_refuses_even_with_new_valid_receipt_digest(self):
        self.mutate(self.cn, 'UPDATE source_detail_cache SET observed_at=?', ((self.now-timedelta(days=2)).isoformat(),))
        claim = {**self.claim, 'cache_digest': cache_digest(self.cn, 11)}
        self.rejected('stale_or_rejected_cache', claim=claim)

    def test_cache_and_taxonomy_drift_refuse(self):
        self.mutate(self.cn, "UPDATE source_detail_cache SET detail_json=detail_json||' '")
        self.rejected('source_cache_changed')
        claim = {**self.claim, 'cache_digest': cache_digest(self.cn, 11)}
        self.mutate(self.cn, "UPDATE actors SET tag_url='https://madouqu.com/video/tag/changed/'")
        self.rejected('taxonomy_revision_changed', claim=claim)

    def test_unknown_taxonomy_refuses_even_if_scoped_snapshot_is_authenticated(self):
        self.mutate(self.cn, "UPDATE actors SET name='Different Actor'")
        self.rejected('stale_or_rejected_cache', claim={**self.claim, 'taxonomy_digest': taxonomy_digest(self.cn)})

    def test_unpublished_ambiguous_and_uncertain_reservation_refuse(self):
        for change in ({'publication_state': 'pending'}, {'publication_state': 'uncertain'},
                       {'unique_main_file': False}, {'readback_confirmed': False}):
            with self.subTest(change=change):
                self.rejected('unpublished_or_ambiguous', claim={**self.claim, **change})
        self.mutate(self.cn, "UPDATE download_tasks SET status='pending'")
        claim = {**self.claim, 'reservation_digest': reservation_digest(dict(self.cn.execute('SELECT * FROM download_tasks').fetchone()))}
        self.rejected('reservation_unconfirmed_or_changed', claim=claim)

    def test_video_state_generation_and_target_drift_refuse(self):
        self.mutate(self.cn, "UPDATE videos SET mdc_status='pending'")
        self.rejected('unpublished_video')
        self.mutate(self.cn, "UPDATE videos SET mdc_status='ready_for_mdc',resource_staging_folder='/other-generation'")
        self.rejected('reservation_unconfirmed_or_changed')
        self.mutate(self.cn, "UPDATE videos SET resource_staging_folder='/staging/tx900001'")
        self.mutate(self.cn, "UPDATE download_tasks SET dest_folder='/media/cn/other'")
        claim = {**self.claim, 'reservation_digest': reservation_digest(dict(self.cn.execute('SELECT * FROM download_tasks').fetchone()))}
        self.rejected('unconfirmed_publication_target', claim=claim)

    def test_unauthenticated_receipt_and_expired_claim_refuse(self):
        envelope = self.envelope(); envelope['claim']['published_source_path'] = '/watch/cn/random.mp4'
        self.rejected('unauthenticated_publication', envelope=envelope)
        self.rejected('stale_publication_claim', claim={**self.claim, 'expires_at': (self.now-timedelta(seconds=1)).isoformat()})

    def test_unrelated_database_scope_and_non_readonly_connections_refuse(self):
        self.mutate(self.cn, 'CREATE TABLE secrets(value)')
        self.rejected('single_work_cn_scope_required')
        self.cn.execute('PRAGMA query_only=OFF')
        self.rejected('readonly_row_connection_required')

    def test_registry_collision_and_changed_evidence_at_activation_refuse(self):
        decision = self.resolve()
        other = WorkMapping('different', decision.mapping.mdc_number, 'https://madouqu.com/video/different/', 99, 'a' * 64)
        with self.assertRaisesRegex(RegistrationError, 'immutable_mapping_collision'):
            CandidateRegistry([other]).activate(decision, revalidate=self.resolve)
        self.mutate(self.mdc, 'UPDATE task SET status=-1')
        with self.assertRaisesRegex(RegistrationError, 'missing_active_task'):
            CandidateRegistry().activate(decision, revalidate=self.resolve)

    def test_wait_only_handles_not_yet_visible_row_and_is_bounded(self):
        result = self.resolve()
        ticks = [0.0]
        calls = [0]
        def sleep(seconds):
            ticks[0] += seconds
        def visible_later():
            calls[0] += 1
            if calls[0] < 3:
                raise RegistrationError('missing_active_task')
            return result
        self.assertIs(wait_for_mapping(visible_later, clock=lambda: ticks[0], sleep=sleep), result)
        self.assertEqual(calls[0], 3)
        def missing():
            raise RegistrationError('missing_active_task')
        with self.assertRaisesRegex(RegistrationError, 'missing_active_task'):
            wait_for_mapping(missing, timeout_seconds=0.1, clock=lambda: ticks[0], sleep=sleep)
        def collision():
            raise RegistrationError('ambiguous_active_task')
        before = ticks[0]
        with self.assertRaisesRegex(RegistrationError, 'ambiguous_active_task'):
            wait_for_mapping(collision, clock=lambda: ticks[0], sleep=sleep)
        self.assertEqual(ticks[0], before)


if __name__ == '__main__':
    unittest.main()
