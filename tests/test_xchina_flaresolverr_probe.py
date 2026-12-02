"""The trial must fail closed and must not leak browser cookies or claim a full scan."""
import json
import unittest
from unittest.mock import patch

from app.xchina_flaresolverr_probe import ProbeError, probe_actor, probe_page, probe_urls


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, chunk_size):
        yield self.payload


class FlareSolverrProbeTests(unittest.TestCase):
    model = 'https://xchina.co/model/id-6027d8841d9cb.html'
    endpoint = 'http://flaresolverr:8191/v1'

    def solution(self, url, html, status=200):
        return {'status': 'ok', 'solution': {'status': status, 'url': url, 'response': html,
                'cookies': [{'name': 'cf_clearance', 'value': 'secret'}]}}

    def test_only_confirmed_actor_path_is_allowed(self):
        self.assertEqual(probe_urls(self.model)[1], 'https://xchina.co/videos/model-6027d8841d9cb.html')
        for value in ('http://xchina.co/model/id-abc.html',
                      'https://xchina.co.evil.test/model/id-abc.html',
                      'https://xchina.co/model/id-abc.html?url=http://localhost',
                      'https://xchina.co/videos/model-abc.html'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                probe_urls(value)
        with self.assertRaises(ValueError):
            probe_page('http://example.test:8191/v1', self.model)

    def test_profile_and_first_list_are_diagnostic_only(self):
        profile, listing = probe_urls(self.model)
        with patch('app.xchina_flaresolverr_probe.requests.post', side_effect=[
            FakeResponse(self.solution(profile, '<title>艺人资料</title>')),
            FakeResponse(self.solution(listing, '<title>作品页</title><a href="/video/id-a.html">A</a>')),
        ]) as post:
            result = probe_actor(self.endpoint, self.model)
        self.assertTrue(result['profile']['ok'])
        self.assertTrue(result['listing']['ok'])
        self.assertEqual(result['listing']['visible_video_links'], 1)
        self.assertFalse(result['complete'])
        self.assertNotIn('cookies', str(result))
        self.assertEqual(post.call_args_list[0].kwargs['json']['cmd'], 'request.get')
        self.assertFalse(post.call_args_list[0].kwargs['allow_redirects'])

    def test_cloudflare_and_redirect_do_not_look_like_success(self):
        with patch('app.xchina_flaresolverr_probe.requests.post', return_value=FakeResponse(
            self.solution(self.model, '<title>Attention Required! | Cloudflare</title><div id="cf-wrapper"></div>'))):
            with self.assertRaises(ProbeError):
                probe_page(self.endpoint, self.model)
        with patch('app.xchina_flaresolverr_probe.requests.post', return_value=FakeResponse(
            self.solution('http://127.0.0.1/admin', '<title>redirected</title>'))):
            with self.assertRaises(ProbeError):
                probe_page(self.endpoint, self.model)
        with patch('app.xchina_flaresolverr_probe.requests.post', return_value=FakeResponse({}, status_code=302)):
            with self.assertRaises(ProbeError):
                probe_page(self.endpoint, self.model)


if __name__ == '__main__':
    unittest.main()
