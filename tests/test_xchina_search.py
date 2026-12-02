"""Profile discovery is read-only, scoped, bounded and never identity auto-merging."""
import hashlib
import json
from pathlib import Path
import os
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import database as db
from app import xchina_search as service
from app.api import app
from app.security import clear_login_rate_limits
from app.xchina_client import XChinaError, fetch_page, normalize_search_query, parse_search, search_url


def search_page(query='测试', entries=None, more=False):
    entries = entries if entries is not None else [('测试艺人', '/model/id-a1.html')]
    cards = ''.join(f'<div class="item model"><div class="title"><a href="{url}">{name}</a></div></div>' for name, url in entries)
    extra = '<div class="more-line"><a href="/models/keyword-test.html">更多</a></div>' if more else ''
    return BeautifulSoup(f'''<div class="site-search"><div class="search-container"><input class="search-input" value="{query}"></div>
      <div class="tab-container"><div class="tab-navs"><div class="tab-nav" data-tab="models">模特/女优/摄影师 (1)</div></div>
      <div class="tab-contents"><div class="tab-content" id="models"><div class="list model-list">{cards}</div>{extra}</div>
      <div class="tab-content"><div class="video-list"><a href="/model/id-ignore.html">测试影视作品中的名字</a></div></div></div></div></div>''', 'html.parser')


class SearchParserTests(unittest.TestCase):
    def test_normalization_and_observed_comprehensive_search_route(self):
        self.assertEqual(normalize_search_query('  Ａｂ  Test '), 'Ab Test')
        self.assertEqual(search_url('Ab Test'), 'https://xchina.co/search.html?keyword=Ab%2BTest')
        self.assertIn('%E6%A2%93%E6%80%A1', search_url('梓怡'))
        for value in ('a', 'a'*31, 'https://xchina.co/a', 'a\nb', 'a\tb', 'a\u200bb', 'a&b', '*test', '..', 'a+'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_search_query(value)

    def test_scoped_deduped_and_ranked_without_video_mentions(self):
        soup = search_page(entries=[('测试艺人', '/model/id-p1.html'), ('站内别名', '/model/id-p2.html'),
                                   ('测试', '/model/id-p3.html'), ('测试', '/model/id-p3.html')])
        result = parse_search(soup, '测试')
        self.assertEqual([c['name'] for c in result['candidates']], ['测试', '测试艺人', '站内别名'])
        self.assertEqual([c['match'] for c in result['candidates']], ['exact', 'partial', 'source'])
        self.assertFalse(result['has_more'])
        self.assertNotIn('ignore', json.dumps(result))
        self.assertEqual(set(result['candidates'][0]), {'name', 'url', 'match', 'avatar_source_url'})

    def test_search_avatars_support_real_css_background_and_img(self):
        for markup in (
            '<div class="img" role="img" style="background-image:url(\'https://upload.xchina.io/model/a1.jpg\');"></div>',
            '<div class="img"><img src="https://upload.xchina.io/model/a1.jpg"></div>',
        ):
            soup = search_page()
            soup.select_one('.item.model').append(BeautifulSoup(markup, 'html.parser'))
            self.assertEqual(parse_search(soup, '测试')['candidates'][0]['avatar_source_url'],
                             'https://upload.xchina.io/model/a1.jpg')

    def test_bad_or_missing_avatar_never_discards_a_candidate(self):
        for url in ('', 'https://evil.test/a.jpg', 'https://upload.xchina.io/a.jpg?token=secret',
                    'http://upload.xchina.io/a.jpg', 'data:image/svg+xml,xxx', '/a.jpg'):
            soup = search_page()
            soup.select_one('.item.model').append(BeautifulSoup(f'<img src="{url}">', 'html.parser'))
            # Images elsewhere on the page must never leak into model candidates.
            soup.select_one('.video-list').append(BeautifulSoup('<img src="https://upload.xchina.io/other.jpg">', 'html.parser'))
            candidates = parse_search(soup, '测试')['candidates']
            self.assertEqual(len(candidates), 1)
            self.assertIsNone(candidates[0]['avatar_source_url'])

    def test_cap_and_more_indicator(self):
        soup = search_page(entries=[('测试'+str(i), '/model/id-p'+str(i)+'.html') for i in range(14)])
        result = parse_search(soup, '测试')
        self.assertEqual(len(result['candidates']), 12)
        self.assertTrue(result['has_more'])
        self.assertTrue(parse_search(search_page(more=True), '测试')['has_more'])

    def test_missing_or_ignored_query_and_malformed_model_tab_fail_closed(self):
        for soup in (search_page('另一个人'), BeautifulSoup('<div class="model-list"></div>', 'html.parser')):
            with self.assertRaises(XChinaError): parse_search(soup, '测试')
        soup = search_page(); soup.select_one('.model-list').decompose()
        with self.assertRaises(XChinaError): parse_search(soup, '测试')
        soup = search_page(); soup.select_one('.tab-nav')['data-tab'] = 'other'
        with self.assertRaises(XChinaError): parse_search(soup, '测试')
        with self.assertRaises(XChinaError): parse_search(search_page(entries=[]), '测试')
        soup = search_page(); soup.select_one('.title a').decompose()
        with self.assertRaises(XChinaError): parse_search(soup, '测试')

    def test_empty_results_and_works_only_do_not_invent_profiles(self):
        soup = BeautifulSoup('<div class="site-search"><div class="search-container"><input class="search-input" value="测试"></div><div class="hot-keywords"></div></div>', 'html.parser')
        self.assertEqual(parse_search(soup, '测试')['candidates'], [])
        soup.select_one('.hot-keywords').decompose()
        with self.assertRaises(XChinaError): parse_search(soup, '测试')
        soup = search_page(); soup.select_one('.model-list').decompose(); soup.select_one('.tab-nav').string = '视频 (1)'
        self.assertEqual(parse_search(soup, '测试')['candidates'], [])

    def test_arbitrary_links_never_become_candidates(self):
        for url in ('https://evil.test/model/id-a1.html', '//evil.test/model/id-a1.html', 'javascript:alert(1)',
                    '/video/id-a1.html', '/model/id-a1.html?token=secret', '/model/id-a1.html#x'):
            with self.subTest(url=url), self.assertRaises(XChinaError):
                parse_search(search_page(entries=[('测试', url)]), '测试')

    def test_transport_allowlist_only_expands_to_single_name_search_parameter(self):
        blocked = ['https://xchina.co/search.html', 'https://xchina.co/search.html?keyword=测试&url=http://127.0.0.1',
                   'https://xchina.co/search.html?keyword=测试&keyword=其他', 'https://xchina.co/models/keyword-test.html',
                   search_url('测试')+'#x', 'https://xchina.co/search.html?keyword=https://127.0.0.1',
                   'https://xchina.co/model/id-a1.html?keyword=test', 'https://evil.test/search.html?keyword=test']
        with patch('app.xchina_client.requests.post') as post:
            for url in blocked:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    fetch_page('http://127.0.0.1:8191/v1', url)
            post.assert_not_called()

    def test_transport_checks_final_search_query_and_challenge(self):
        url = search_url('测试')
        payload = {'status':'ok', 'solution':{'status':200, 'url':url, 'response':str(search_page())}}
        response = Mock(status_code=200)
        response.__enter__ = Mock(return_value=response); response.__exit__ = Mock(return_value=False)
        with patch('app.xchina_client.requests.post', return_value=response):
            response.iter_content.side_effect = lambda **kw: [json.dumps(payload).encode()]
            self.assertTrue(fetch_page('http://127.0.0.1:8191/v1', url).select_one('.model-list'))
            payload['solution']['url'] = search_url('其他')
            with self.assertRaises(XChinaError): fetch_page('http://127.0.0.1:8191/v1', url)
            payload['solution']['url'] = url
            payload['solution']['response'] = '<title>Just a moment...</title>'
            with self.assertRaises(XChinaError): fetch_page('http://127.0.0.1:8191/v1', url)


class SearchServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.db_patch.start(); db.init_db(); service._cache.clear()
    def tearDown(self):
        service._cache.clear(); self.db_patch.stop(); self.tmp.cleanup()

    def test_cache_is_bounded_readonly_and_normalized(self):
        with patch.object(service, 'fetch_page', return_value=search_page('AB')) as fetch, patch.object(service, 'MAX_CACHE_ENTRIES', 2):
            first = service.search_profiles('ＡＢ'); first['candidates'].clear()
            second = service.search_profiles('ab')
            self.assertEqual(len(second['candidates']), 1)
            self.assertTrue(second['cached'])
            self.assertEqual(second['query'], 'ab')
            self.assertEqual(fetch.call_count, 1)
            fetch.return_value = search_page('CD'); service.search_profiles('CD')
            fetch.return_value = search_page('EF'); service.search_profiles('EF')
            self.assertEqual(len(service._cache), 2)

    def test_expiry_failure_retry_and_slot_release(self):
        with patch.object(service, 'fetch_page', return_value=search_page()) as fetch, patch.object(service, 'monotonic', return_value=10):
            service.search_profiles('测试')
            with patch.object(service, 'monotonic', return_value=1000): service.search_profiles('测试')
            self.assertEqual(fetch.call_count, 2)
        service._cache.clear()
        with patch.object(service, 'fetch_page', side_effect=XChinaError('测试失败', retryable=True)):
            with self.assertRaises(XChinaError): service.search_profiles('测试')
        self.assertFalse(service._cache)
        with patch.object(service, 'fetch_page', return_value=search_page()):
            self.assertFalse(service.search_profiles('测试')['cached'])

    def test_concurrent_requests_fail_fast_instead_of_queuing(self):
        with patch.object(service, 'fetch_page') as fetch:
            service._search_slot.acquire()
            try:
                with self.assertRaises(service.SearchBusyError): service.search_profiles('测试')
            finally: service._search_slot.release()
            fetch.assert_not_called()


class SearchAvatarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.db_patch.start(); db.init_db(); service._cache.clear()
        self.source = 'https://upload.xchina.io/model/a1.jpg'
        self.key = hashlib.sha256(self.source.encode()).hexdigest()
        self.jpeg = b'\xff\xd8test\xff\xd9'

    def tearDown(self):
        service._cache.clear(); self.db_patch.stop(); self.tmp.cleanup()

    def search(self):
        soup = search_page()
        soup.select_one('.item.model').append(BeautifulSoup(f'<img src="{self.source}">', 'html.parser'))
        with patch.object(service, 'fetch_page', return_value=soup):
            return service.search_profiles('测试')

    def test_search_returns_private_url_without_download_then_lazy_cached_image(self):
        with patch.object(service, 'fetch_avatar', return_value=self.jpeg) as fetch:
            result = self.search()
            candidate = result['candidates'][0]
            self.assertEqual(candidate['avatar_url'], f'/api/xchina/search-avatar/{self.key}.jpg')
            self.assertNotIn('avatar_source_url', candidate)
            self.assertNotIn(self.source, json.dumps(result))
            self.assertEqual(self.search()['candidates'], result['candidates'])
            fetch.assert_not_called()
            self.assertEqual(service.search_avatar_bytes(self.key), self.jpeg)
            fetch.assert_called_once_with(self.source)
            # The persisted cache also works after the in-memory results expire/restart.
            service._cache.clear()
            self.assertEqual(service.search_avatar_bytes(self.key), self.jpeg)
            self.assertEqual(fetch.call_count, 1)

    def test_unknown_invalid_and_expired_keys_cannot_fetch(self):
        with patch.object(service, 'fetch_avatar') as fetch:
            for key in ('../a', 'g'*64, 'a'*64, 'https://upload.xchina.io/a.jpg', self.key):
                self.assertIsNone(service.search_avatar_bytes(key))
            with patch.object(service, 'monotonic', return_value=0): self.search()
            with patch.object(service, 'monotonic', return_value=service.CACHE_TTL_SECONDS+1):
                self.assertIsNone(service.search_avatar_bytes(self.key))
            fetch.assert_not_called()

    def test_failure_releases_slots_and_does_not_create_broken_cache(self):
        self.search()
        with patch.object(service, 'fetch_avatar', side_effect=XChinaError('下载失败')):
            with self.assertRaises(XChinaError): service.search_avatar_bytes(self.key)
        self.assertEqual(list(Path(self.tmp.name).rglob('*.jpg')), [])
        # All three permits must still be available after a failed request.
        slots = service._avatar_slots
        acquired = [slots.acquire(blocking=False) for _ in range(3)]
        try: self.assertTrue(all(acquired))
        finally:
            for ok in acquired:
                if ok: slots.release()
        with patch.object(service, 'fetch_avatar', return_value=self.jpeg):
            self.assertEqual(service.search_avatar_bytes(self.key), self.jpeg)

    def test_busy_is_bounded_and_each_write_enforces_separate_capacity(self):
        self.search()
        slots = Mock(); slots.acquire.return_value = False
        with patch.object(service, '_avatar_slots', slots), patch.object(service, 'fetch_avatar') as fetch:
            with self.assertRaises(service.SearchBusyError): service.search_avatar_bytes(self.key)
            slots.acquire.assert_called_once_with(timeout=5)
            fetch.assert_not_called(); slots.release.assert_not_called()
        directory = Path(self.tmp.name) / 'xchina_search_avatars'
        directory.mkdir()
        old = directory / ('b'*64 + '.jpg'); old.write_bytes(self.jpeg); os.utime(old, (1, 1))
        with patch.object(service, 'MAX_AVATAR_CACHE_BYTES', len(self.jpeg)), patch.object(service, 'fetch_avatar', return_value=self.jpeg):
            self.assertEqual(service.search_avatar_bytes(self.key), self.jpeg)
        self.assertFalse(old.exists())
        self.assertEqual(sum(p.stat().st_size for p in directory.glob('*.jpg')), len(self.jpeg))


class SearchApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH; db.DB_PATH = os.path.join(self.tmp.name, 'test.db'); db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url) VALUES(1,'测试艺人','https://example.test/tag')")
        self.env = patch.dict(os.environ, {'CNMUSE_USERNAME':'tester', 'CNMUSE_PASSWORD':'test-long-password'})
        self.env.start(); clear_login_rate_limits(); self.client = TestClient(app)

    def tearDown(self):
        self.client.close(); self.env.stop(); db.DB_PATH = self.old_path; self.tmp.cleanup()

    def login(self):
        page = self.client.get('/login')
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        self.assertEqual(self.client.post('/login', data={'username':'tester','password':'test-long-password','csrf_token':token,'next':'/'}, follow_redirects=False).status_code,303)

    def test_auth_origin_validation_and_readonly_result(self):
        route = '/api/actors/1/external-search'
        with patch.object(service, 'search_profiles', return_value={'query':'测试','candidates':[],'cached':False,'has_more':False}) as search:
            self.assertEqual(self.client.post(route,json={'query':'测试'}).status_code,401)
            self.login()
            self.assertEqual(self.client.post(route,json={'query':'测试'},headers={'Origin':'https://evil.test'}).status_code,403)
            search.assert_not_called()
            self.assertEqual(self.client.post(route,json={'query':'a'*121}).status_code,422)
            self.assertEqual(self.client.post('/api/actors/999/external-search',json={'query':'测试'}).status_code,404)
            self.assertEqual(self.client.post(route,json={'query':'测试'}).status_code,200)
            search.assert_called_once_with('测试')
        with db.get_db() as conn:
            self.assertFalse(conn.execute('SELECT xchina_url FROM actors WHERE id=1').fetchone()[0])
            for table in ('background_jobs','download_tasks','videos','actor_external_profiles'):
                self.assertEqual(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0],0)

    def test_search_image_is_authenticated_private_and_never_changes_actor_state(self):
        route = '/api/xchina/search-avatar/' + 'a'*64 + '.jpg'
        with patch.object(service, 'search_avatar_bytes', return_value=b'\xff\xd8test\xff\xd9') as fetch:
            self.assertEqual(self.client.get(route).status_code, 401)
            fetch.assert_not_called()
            self.login()
            response = self.client.get(route)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['content-type'], 'image/jpeg')
            self.assertEqual(response.headers['cache-control'], 'private, max-age=86400')
            self.assertEqual(response.headers['vary'], 'Cookie')
            fetch.assert_called_once_with('a'*64)
        with db.get_db() as conn:
            self.assertFalse(conn.execute('SELECT xchina_url FROM actors WHERE id=1').fetchone()[0])
            for table in ('background_jobs', 'download_tasks', 'videos', 'actor_external_profiles'):
                self.assertEqual(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)

    def test_avatar_errors_are_safe_and_dont_become_successful_images(self):
        self.login(); route = '/api/xchina/search-avatar/' + 'a'*64 + '.jpg'
        with patch.object(service, 'search_avatar_bytes', return_value=None):
            self.assertEqual(self.client.get(route).status_code, 404)
        for error, status in ((service.SearchBusyError('加载繁忙'), 503), (XChinaError('private details'), 502), (OSError('/private/path'), 502)):
            with patch.object(service, 'search_avatar_bytes', side_effect=error):
                response = self.client.get(route)
                self.assertEqual(response.status_code, status)
                self.assertNotIn('private', response.text)
                if status == 503: self.assertEqual(response.headers['retry-after'], '5')

    def test_save_and_refresh_requires_auth_and_same_origin_and_returns_queue_ack(self):
        route = '/api/actors/1/external-reference'
        payload = {'xchina_url':'https://xchina.co/model/id-a1.html','refresh_profile':True}
        self.assertEqual(self.client.patch(route,json=payload).status_code,401)
        self.login()
        self.assertEqual(self.client.patch(route,json=payload,headers={'Origin':'https://evil.test'}).status_code,403)
        self.assertEqual(self.client.patch('/api/actors/999/external-reference',json=payload).status_code,404)
        self.assertEqual(self.client.patch(route,json={**payload,'xchina_url':'https://evil.test/model/id-a1.html'}).status_code,422)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM background_jobs').fetchone()[0],0)
        response = self.client.patch(route,json=payload)
        self.assertEqual(response.status_code,200)
        ack = response.json()['profile_refresh']
        self.assertIsInstance(ack['job_id'],int)
        self.assertFalse(ack['duplicate'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT job_type FROM background_jobs').fetchone()[0],'xchina_profile')

    def test_clear_errors_not_successful_empty_results(self):
        self.login()
        for error, status in ((ValueError('请填写姓名'),422), (service.SearchBusyError('搜索进行中'),429), (XChinaError('配套服务不可用'),502)):
            with patch.object(service, 'search_profiles', side_effect=error):
                res = self.client.post('/api/actors/1/external-search',json={'query':'测试'})
                self.assertEqual(res.status_code,status)
                self.assertEqual(res.json()['detail'],str(error))
                if status == 429: self.assertEqual(res.headers['retry-after'],'5')


if __name__ == '__main__': unittest.main()
