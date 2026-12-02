"""Auxiliary data must never imply full coverage or mutate the transfer pipeline."""
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from PIL import Image

from app import database as db
from app import xchina_service
from app.api import (ActorExternalReferenceModel, update_actor_external_reference,
                     actor_external_data, queue_actor_external, list_actors, actor_profile)
from app.jobs import process_one_background_job
from app.xchina_client import (XChinaError, explicit_code, normalize_code, parse_listing,
                               parse_profile, validate_avatar_url, listing_url, fetch_page)
from app.xchina_service import (queue_external, external_state, select_avatar, avatar_bytes,
                               refresh_profile, scan_page, avatar_path, decorate_actor_portraits)

URL = 'https://xchina.co/model/id-abc123.html'


def listing(page=1, total=2, titles=None, ids=None):
    titles = titles or ['[TX-1001] 测试作品']
    ids = ids or [f'p{page}v{i}' for i in range(len(titles))]
    cards = ''.join(f'<div class="item video"><div class="title"><a href="/video/id-{id_}.html">{title}</a></div></div>' for id_, title in zip(ids, titles))
    pager = ''.join(f'<a class="pager-num {"current" if p == page else ""}" href="/videos/model-abc123/{p}.html">{p}</a>' for p in sorted({1, page, total}))
    return BeautifulSoup(f'<h1 class="hero-title-item">模特：测试艺人</h1>{cards}<div class="pager">{pager}</div>', 'html.parser')


class ParserTests(unittest.TestCase):
    def test_explicit_code_only_no_title_guessing(self):
        for title, expected in [('[TX-1001] 测试', 'tx1001'), ('M70 测试', 'm70'),
                                ('TX1001 TX1002 合集', None), ('普通作品 2026 1080p H264', None),
                                ('tx001 H265', 'tx001'), ('作者xTX1001suffix', None)]:
            self.assertEqual(explicit_code(title), expected)
        self.assertEqual(normalize_code('TX-0100'), 'tx0100')
        self.assertNotEqual(normalize_code('tx0100'), normalize_code('tx100'))

    def test_profile_is_plain_text_and_avatar_is_restricted(self):
        html = '<h1>测试艺人</h1><div class="object-card"><div class="object-avatar"><img src="https://upload.xchina.io/a.jpg"></div><div class="object-info"><div class="description"><b>简介</b></div></div></div>'
        profile = parse_profile(BeautifulSoup(html, 'html.parser'), URL)
        self.assertEqual(profile['description'], '简介')
        for url in ('http://upload.xchina.io/a', 'https://evil.test/a', 'https://upload.xchina.io@127.0.0.1/a', 'https://upload.xchina.io/a?token=secret'):
            with self.assertRaises(XChinaError): validate_avatar_url(url)

    def test_missing_profile_structure_is_not_success(self):
        with self.assertRaises(XChinaError):
            parse_profile(BeautifulSoup('<h1>Sign in</h1>', 'html.parser'), URL)

    def test_current_and_total_pages_are_validated(self):
        parsed = parse_listing(listing(2, 21), URL, 2)
        self.assertEqual(parsed['total_pages'], 21)
        with self.assertRaises(XChinaError): parse_listing(listing(1, 21), URL, 2)
        with self.assertRaises(XChinaError): parse_listing(listing(1, 501), URL, 1)
        with self.assertRaises(XChinaError): listing_url(URL, 501)

    def test_unrelated_or_unconfirmed_pagination_is_not_complete(self):
        soup = listing(1, 1)
        soup.h1.string = '搜索结果'
        with self.assertRaises(XChinaError): parse_listing(soup, URL, 1)
        soup = listing(1, 1)
        soup.select_one('.pager').decompose()
        parsed = parse_listing(soup, URL, 1)
        self.assertIsNone(parsed['total_pages'])
        self.assertFalse(parsed['pagination_confirmed'])
        self.assertEqual(len(parsed['works']), 1)
        soup = listing(1, 1)
        soup.select_one('.pager').clear()
        with self.assertRaises(XChinaError): parse_listing(soup, URL, 1)

    def test_explicit_single_page_listing_can_complete(self):
        parsed = parse_listing(listing(1, 1), URL, 1)
        self.assertEqual(parsed['total_pages'], 1)
        self.assertEqual(len(parsed['works']), 1)

    def test_empty_or_incomplete_cards_fail_closed(self):
        with self.assertRaises(XChinaError): parse_listing(BeautifulSoup('<h1>模特：测试</h1>', 'html.parser'), URL, 1)
        soup = listing(); soup.select_one('.title a').decompose()
        with self.assertRaises(XChinaError): parse_listing(soup, URL, 1)
        soup = listing(); soup.select_one('.title a')['href'] = 'https://evil.test/video/id-a.html'
        with self.assertRaises(XChinaError): parse_listing(soup, URL, 1)

    def test_reader_cannot_be_used_as_open_proxy(self):
        with patch('app.xchina_client.requests.post') as request:
            with self.assertRaises(ValueError): fetch_page('http://127.0.0.1:8191/v1', 'http://127.0.0.1/admin')
            with self.assertRaises(ValueError): fetch_page('http://evil.test:8191/v1', URL)
            request.assert_not_called()


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'test.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url,xchina_url,is_subscribed,video_count) VALUES(1,'测试艺人','https://example.test/tag',?,1,25)", (URL,))
            conn.execute("INSERT INTO videos(code,title,actor_name,in_emby,detail_url) VALUES('tx1001','本地作品','测试艺人',1,'https://example.test/tx1001')")

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def run_page(self, page=1, total=2, titles=None, ids=None):
        with patch('app.xchina_service.fetch_page', return_value=listing(page, total, titles, ids)):
            return process_one_background_job()

    def test_save_and_refresh_is_async_deduplicated_and_updates_only_metadata(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO actor_external_profiles(actor_id,source_url,profile_json,avatar_selected) VALUES(1,?,?,1)",
                         (URL, json.dumps({'name':'外部名称', 'description':'旧简介'})))
        payload = ActorExternalReferenceModel(xchina_url=URL, aliases=['站内别名'], refresh_profile=True)
        with patch('app.xchina_service.fetch_page') as fetch:
            first = update_actor_external_reference(1, payload)
            second = update_actor_external_reference(1, payload)
            fetch.assert_not_called()  # HTTP save never waits for the external browser.
        self.assertTrue(first['success'])
        self.assertFalse(first['profile_refresh']['duplicate'])
        self.assertTrue(second['profile_refresh']['duplicate'])
        self.assertEqual(first['profile_refresh']['job_id'], second['profile_refresh']['job_id'])
        self.assertEqual(queue_external(1, 'profile')['job_id'], first['profile_refresh']['job_id'])
        state = external_state(1)['profile']
        self.assertEqual(state['job_status'], 'queued')
        self.assertEqual(state['description'], '旧简介')
        self.assertTrue(state['avatar_selected'])
        with patch('app.xchina_service.fetch_page'), patch('app.xchina_service.parse_profile', return_value={
                'name':'外部名称', 'description':'新简介', 'tags':[], 'avatar_source_url':None}):
            self.assertTrue(process_one_background_job()['success'])
        state = external_state(1)['profile']
        self.assertEqual(state['job_status'], 'success')
        self.assertEqual(state['description'], '新简介')
        self.assertTrue(state['avatar_selected'])
        with db.get_db() as conn:
            jobs = conn.execute('SELECT job_type,payload FROM background_jobs').fetchall()
            self.assertEqual([j['job_type'] for j in jobs], ['xchina_profile'])
            self.assertEqual(json.loads(jobs[0]['payload'])['source_url'], URL)
            self.assertEqual(tuple(conn.execute('SELECT name,is_subscribed,video_count FROM actors').fetchone()), ('测试艺人',1,25))
            self.assertEqual(conn.execute('SELECT count(*) FROM videos').fetchone()[0],1)
            self.assertEqual(conn.execute('SELECT count(*) FROM actor_external_scans').fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT count(*) FROM download_tasks').fetchone()[0],0)

    def run_profile_with_avatar(self, *, during_fetch=None, avatar_error=None, has_avatar=True):
        image = io.BytesIO()
        Image.new('RGB', (12, 12), '#9baabb').save(image, format='JPEG')
        def fetch_image(_url):
            if during_fetch:
                during_fetch()
            if avatar_error:
                raise avatar_error
            return image.getvalue()
        profile = {'name': '外部测试艺人', 'description': '新简介', 'tags': [],
                   'avatar_source_url': 'https://upload.xchina.io/test/avatar.jpg' if has_avatar else None}
        with patch('app.xchina_service.fetch_page'), patch('app.xchina_service.parse_profile', return_value=profile), \
                patch('app.xchina_service.fetch_avatar', side_effect=fetch_image):
            return process_one_background_job()

    def test_save_and_refresh_defaults_to_valid_external_portrait_on_all_surfaces(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET cover_url='https://example.test/cover.jpg'")
        update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL, refresh_profile=True))
        self.assertFalse(external_state(1)['profile']['avatar_selected'])
        self.assertTrue(self.run_profile_with_avatar()['success'])
        state = external_state(1)['profile']
        self.assertTrue(state['avatar_selected'])
        self.assertTrue(avatar_bytes(1))
        for actor in self.portrait_surfaces():
            self.assertTrue(actor['avatar_selected'])
            self.assertEqual(actor['external_avatar_url'], state['avatar_url'])
            self.assertEqual(actor['cover_url'], 'https://example.test/cover.jpg')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT avatar_auto_select FROM actor_external_profiles').fetchone()[0], 0)
            self.assertEqual([r[0] for r in conn.execute('SELECT job_type FROM background_jobs')], ['xchina_profile'])
            self.assertEqual(conn.execute('SELECT count(*) FROM download_tasks').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT count(*) FROM actor_external_scans').fetchone()[0], 0)

    def test_normal_refresh_preserves_manual_cover_preference(self):
        self.seed_portrait()
        select_avatar(1, False)
        queue_external(1, 'profile')
        self.assertTrue(self.run_profile_with_avatar()['success'])
        self.assertFalse(external_state(1)['profile']['avatar_selected'])

    def test_manual_choice_during_refresh_cancels_default_switch(self):
        self.seed_portrait()
        update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL, refresh_profile=True))
        self.assertTrue(self.run_profile_with_avatar(during_fetch=lambda: select_avatar(1, False))['success'])
        self.assertFalse(external_state(1)['profile']['avatar_selected'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT avatar_auto_select FROM actor_external_profiles').fetchone()[0], 0)

    def test_save_deduplicates_running_refresh_and_updates_avatar_intent(self):
        first = queue_external(1, 'profile')
        def save_while_running():
            saved = update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL, refresh_profile=True))
            self.assertTrue(saved['profile_refresh']['duplicate'])
            self.assertEqual(saved['profile_refresh']['job_id'], first['job_id'])
        self.assertTrue(self.run_profile_with_avatar(during_fetch=save_while_running)['success'])
        self.assertTrue(external_state(1)['profile']['avatar_selected'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM background_jobs').fetchone()[0], 1)

    def test_missing_avatar_does_not_select_a_broken_portrait(self):
        update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL, refresh_profile=True))
        self.assertTrue(self.run_profile_with_avatar(has_avatar=False)['success'])
        state = external_state(1)['profile']
        self.assertFalse(state['avatar_selected'])
        self.assertIsNone(state['avatar_url'])
        self.assertEqual(state['description'], '新简介')

    def test_failed_avatar_preserves_portrait_and_can_retry_default_selection(self):
        self.seed_portrait()
        update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL, refresh_profile=True))
        self.assertTrue(self.run_profile_with_avatar(avatar_error=XChinaError('头像下载失败'))['success'])
        state = external_state(1)['profile']
        self.assertFalse(state['avatar_selected'])
        self.assertEqual(state['error'], '头像下载失败')
        self.assertTrue(avatar_bytes(1))
        queue_external(1, 'profile')
        self.assertTrue(self.run_profile_with_avatar()['success'])
        self.assertTrue(external_state(1)['profile']['avatar_selected'])

    def test_changed_link_cannot_receive_old_default_portrait(self):
        update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL, refresh_profile=True))
        def relink():
            update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url='https://xchina.co/model/id-new.html'))
        result = self.run_profile_with_avatar(during_fetch=relink)
        self.assertTrue(result['success'])
        self.assertTrue(result['result']['skipped'])
        self.assertIsNone(external_state(1)['profile'])
        self.assertFalse(actor_profile(1, scope='all', stage='all', page=1, limit=12)['actor']['avatar_selected'])

    def test_profile_migration_preserves_existing_user_selection(self):
        self.seed_portrait()
        select_avatar(1, True)
        with db.get_db() as conn:
            conn.execute('ALTER TABLE actor_external_profiles DROP COLUMN avatar_auto_select')
        db.init_db()
        db.init_db()  # Restarting again must be idempotent.
        self.assertTrue(external_state(1)['profile']['avatar_selected'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT avatar_auto_select FROM actor_external_profiles').fetchone()[0], 0)

    def test_save_and_refresh_rolls_back_association_clears_and_job_on_enqueue_failure(self):
        queue_external(1, 'profile'); queue_external(1, 'scan')
        def snapshot():
            with db.get_db() as conn:
                return {t:[tuple(r) for r in conn.execute('SELECT * FROM '+t)] for t in
                        ('actors','actor_external_profiles','actor_external_scans','background_jobs')}
        before = snapshot()
        original = xchina_service.queue_profile_refresh
        def fail_after_insert(conn, actor_id, **kwargs):
            original(conn, actor_id, **kwargs)
            raise RuntimeError('故障注入：无法完成排队')
        with patch('app.xchina_service.queue_profile_refresh', side_effect=fail_after_insert):
            with self.assertRaises(RuntimeError):
                update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url='https://xchina.co/model/id-new.html',refresh_profile=True))
        self.assertEqual(snapshot(), before)

    def test_unlink_and_legacy_save_do_not_start_refresh(self):
        result = update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL))
        self.assertIsNone(result['profile_refresh'])
        result = update_actor_external_reference(1, ActorExternalReferenceModel(refresh_profile=True))
        self.assertIsNone(result['profile_refresh'])
        self.assertEqual(result['xchina_url'],'')
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM background_jobs').fetchone()[0],0)

    def test_refresh_failure_keeps_saved_link_and_old_profile_for_manual_retry(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO actor_external_profiles(actor_id,source_url,profile_json) VALUES(1,?,?)", (URL,json.dumps({'description':'旧简介'})))
        result = update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url=URL,refresh_profile=True))
        with patch('app.xchina_service.fetch_page',side_effect=XChinaError('源站暂不可用')):
            self.assertFalse(process_one_background_job()['success'])
        state = external_state(1)
        self.assertTrue(state['linked'])
        self.assertEqual(state['profile']['source_url'],URL)
        self.assertEqual(state['profile']['description'],'旧简介')
        self.assertEqual(state['profile']['error'],'源站暂不可用')
        self.assertEqual(state['profile']['job_status'],'failed')
        retry = queue_external(1,'profile')
        self.assertNotEqual(retry['job_id'],result['profile_refresh']['job_id'])
        self.assertFalse(retry['duplicate'])

    def test_async_idempotent_queue_and_paging_yields(self):
        first = queue_external(1, 'scan')
        self.assertTrue(queue_external(1, 'scan')['duplicate'])
        unrelated = db.enqueue_background_job('emby_sync', dedupe_key='test-other')
        self.assertTrue(self.run_page()['success'])
        state = external_state(1)
        self.assertEqual(state['scan']['pages_scanned'], 1)
        self.assertNotEqual(state['scan']['status'], 'complete')
        # Existing work wins over the next external page, rather than waiting for an entire scan.
        job = db.claim_background_job()
        self.assertEqual(job['id'], unrelated['id'])
        db.finish_background_job(job['id'], True)
        self.assertTrue(self.run_page(2, 2, ['TX1002 测试作品', '编号缺失的测试作品'])['success'])
        state = external_state(1)
        self.assertEqual(state['scan']['status'], 'complete')
        self.assertEqual(state['counts'], {'confirmed': 0, 'title_candidate': 0, 'unmatched': 3, 'review': 3})
        self.assertEqual(len(state['works']), 3)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT video_count FROM actors').fetchone()[0], 25)

    def test_failure_preserves_partial_and_never_claims_complete(self):
        queue_external(1, 'scan'); self.run_page()
        with patch('app.xchina_service.fetch_page', side_effect=XChinaError('仍被 Cloudflare 拦截')):
            failed = process_one_background_job()
        self.assertFalse(failed['success'])
        state = external_state(1)
        self.assertEqual(state['scan']['status'], 'incomplete')
        self.assertEqual(state['scan']['pages_scanned'], 1)
        self.assertEqual(state['counts']['unmatched'], 1)
        self.assertFalse(queue_external(1, 'scan')['duplicate'])

    def test_interrupted_task_is_not_reported_running_forever(self):
        queue_external(1, 'scan'); db.claim_background_job(); db.recover_stale_background_jobs()
        self.assertEqual(external_state(1)['scan']['status'], 'incomplete')
        self.assertFalse(queue_external(1, 'scan')['duplicate'])

    def test_repeated_pages_and_changed_pagination_fail(self):
        queue_external(1, 'scan'); self.run_page(ids=['same'])
        self.assertFalse(self.run_page(2, 2, ids=['same'])['success'])
        self.assertEqual(external_state(1)['scan']['status'], 'incomplete')
        queue_external(1, 'scan'); self.run_page()
        self.assertFalse(self.run_page(2, 3)['success'])

    def test_relink_discards_stale_data_and_queued_jobs(self):
        queue_external(1, 'scan')
        update_actor_external_reference(1, ActorExternalReferenceModel(xchina_url='https://xchina.co/model/id-new.html'))
        with patch('app.xchina_service.fetch_page') as request:
            self.assertTrue(process_one_background_job()['result']['skipped'])
            request.assert_not_called()
        self.assertIsNone(external_state(1)['scan'])

    def test_relink_during_network_request_cannot_commit_stale_results(self):
        queue_external(1, 'scan')
        def response(*_):
            update_actor_external_reference(1, ActorExternalReferenceModel())
            return listing()
        with patch('app.xchina_service.fetch_page', side_effect=response):
            self.assertTrue(process_one_background_job()['result']['skipped'])
        self.assertIsNone(external_state(1)['scan'])

    def test_avatar_requires_explicit_confirmation_and_can_revert(self):
        image = io.BytesIO(); Image.new('RGB', (8,8), '#cccccc').save(image, format='JPEG')
        profile = {'name':'外站名称','description':'简介','tags':[], 'avatar_source_url':'https://upload.xchina.io/test.jpg'}
        queue_external(1, 'profile')
        with patch('app.xchina_service.fetch_page'), patch('app.xchina_service.parse_profile', return_value=profile), patch('app.xchina_service.fetch_avatar', return_value=image.getvalue()):
            self.assertTrue(process_one_background_job()['success'])
        self.assertFalse(external_state(1)['profile']['avatar_selected'])
        self.assertEqual(external_state(1)['profile']['source_url'], URL)
        self.assertEqual(external_state(1)['profile']['description'], '简介')
        self.assertEqual(avatar_bytes(1), image.getvalue())
        select_avatar(1, True)
        self.assertTrue(external_state(1)['profile']['avatar_selected'])
        select_avatar(1, False)
        self.assertFalse(external_state(1)['profile']['avatar_selected'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT name FROM actors').fetchone()[0], '测试艺人')

    def test_avatar_failure_does_not_lose_profile_and_cannot_be_selected(self):
        profile = {'name':'外站名称','description':'简介','tags':[], 'avatar_source_url':'https://upload.xchina.io/test.jpg'}
        queue_external(1, 'profile')
        with patch('app.xchina_service.fetch_page'), patch('app.xchina_service.parse_profile', return_value=profile), patch('app.xchina_service.fetch_avatar', side_effect=XChinaError('头像下载失败')):
            self.assertTrue(process_one_background_job()['success'])
        self.assertEqual(external_state(1)['profile']['error'], '头像下载失败')
        with self.assertRaises(ValueError): select_avatar(1, True)

    def test_unknown_link_and_missing_actor_rejected(self):
        with self.assertRaises(LookupError): queue_external(999, 'scan')
        update_actor_external_reference(1, ActorExternalReferenceModel())
        with self.assertRaises(ValueError): queue_external(1, 'scan')

    def test_normalized_local_collisions_require_manual_review(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos(code,title,detail_url) VALUES('TX-1001','编号相似的另一记录','https://example.test/other')")
        queue_external(1, 'scan'); self.run_page(1, 1)
        state = external_state(1)
        self.assertEqual(state['counts']['unmatched'], 1)

    def test_new_scan_does_not_replay_old_failed_page(self):
        first = queue_external(1, 'scan')
        with patch('app.xchina_service.fetch_page', side_effect=XChinaError('测试失败')):
            process_one_background_job()
        queue_external(1, 'scan')
        db.retry_background_job(first['job_id'])
        with patch('app.xchina_service.fetch_page') as request:
            self.assertTrue(process_one_background_job()['result']['skipped'])
            request.assert_not_called()


    def seed_portrait(self):
        import hashlib
        from app.cover_cache import write_cached_cover
        image = io.BytesIO()
        Image.new('RGB', (8, 8), '#9baabb').save(image, format='JPEG')
        filename = hashlib.sha256(image.getvalue()).hexdigest() + '.jpg'
        write_cached_cover(avatar_path(filename), image.getvalue())
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET cover_url='https://example.test/cover.jpg'")
            conn.execute("INSERT INTO actor_external_profiles(actor_id,source_url,avatar_file) VALUES(1,?,?)", (URL, filename))
        return filename

    def portrait_surfaces(self):
        directory = list_actors(q=None, subscribed_only=False, segment='all', sort='count_desc', page=1, limit=50)['actors'][0]
        recent = list_actors(q=None, subscribed_only=True, segment='all', sort='synced_desc', page=1, limit=3)['actors'][0]
        profile = actor_profile(1, scope='all', stage='all', page=1, limit=12)['actor']
        return [directory, recent, profile]

    def test_portrait_selection_is_consistent_across_surfaces_and_keeps_video_cover(self):
        self.seed_portrait()
        self.assertTrue(all(not a['avatar_selected'] for a in self.portrait_surfaces()))
        selected = select_avatar(1, True)
        for actor in self.portrait_surfaces():
            self.assertTrue(actor['avatar_selected'])
            self.assertEqual(actor['external_avatar_url'], selected['avatar_url'])
            self.assertEqual(actor['cover_url'], 'https://example.test/cover.jpg')
        select_avatar(1, False)
        for actor in self.portrait_surfaces():
            self.assertFalse(actor['avatar_selected'])
            self.assertTrue(actor['external_avatar_url'])  # Choice is reversible without another fetch.
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT cover_url FROM videos').fetchone()[0], 'https://example.test/cover.jpg')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0], 0)

    def test_missing_cached_avatar_and_unlink_fall_back_on_every_surface(self):
        filename = self.seed_portrait()
        select_avatar(1, True)
        avatar_path(filename).unlink()
        for actor in self.portrait_surfaces():
            self.assertIsNone(actor['external_avatar_url'])
            self.assertEqual(actor['cover_url'], 'https://example.test/cover.jpg')
        with self.assertRaises(ValueError):
            select_avatar(1, True)
        update_actor_external_reference(1, ActorExternalReferenceModel())
        for actor in self.portrait_surfaces():
            self.assertFalse(actor['avatar_selected'])
            self.assertIsNone(actor['external_avatar_url'])
        self.assertFalse(select_avatar(1, False)['avatar_selected'])

    def test_portraits_are_loaded_in_one_batch_and_ignore_stale_associations(self):
        self.seed_portrait()
        select_avatar(1, True)
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url) VALUES(2,'另一个艺人','https://example.test/second')")
            actors = [dict(row) for row in conn.execute('SELECT * FROM actors')]
            queries = []
            conn.set_trace_callback(queries.append)
            decorate_actor_portraits(conn, actors)
            conn.set_trace_callback(None)
            self.assertEqual(len(queries), 1)
            self.assertTrue(actors[0]['avatar_selected'])
            self.assertFalse(actors[1]['avatar_selected'])
            conn.execute("UPDATE actors SET xchina_url='https://xchina.co/model/id-other.html' WHERE id=1")
            decorate_actor_portraits(conn, actors)
            self.assertFalse(actors[0]['avatar_selected'])
            self.assertIsNone(actors[0]['external_avatar_url'])

if __name__ == '__main__':
    unittest.main()
