from copy import deepcopy
import hashlib
from io import BytesIO
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

from bs4 import BeautifulSoup
from PIL import Image

from app.mdc_compat import (CompatibilityEngine, CompatError, BoundedFetcher, image_path,
                            render_detail, render_search, taxonomy_connection, validate_image)
from app.mdc_compat_http import CompatibilityServer

BASE = 'https://madouqu.com'
URL = BASE + '/video/tx6085/'
COVER = 'https://images.example.test/cover.png'


def png():
    stream = BytesIO()
    Image.new('RGB', (900, 1200), (40, 90, 150)).save(stream, format='PNG')
    return stream.getvalue()


def source(*, canonical=URL, actor='Known Actor', actor_url=BASE+'/video/tag/known/', category='tx'):
    return f'''<html><head><link rel="canonical" href="{canonical}">
    <meta property="og:image" content="{COVER}"></head><body class="single postid-123">
    <article id="post-123" class="entry post-123 category-{category} tag-1044">
    <header class="entry-header"><h1>Verified title &amp; test</h1>
    <div class="card-meta"><a data-term-id="1044" href="{actor_url}">{actor}</a></div>
    <time datetime="2026-11-02T14:27:11+08:00"></time></header>
    <div class="entry-content"><p>Verified main body</p><img src="{COVER}"></div>
    </article><aside><a href="/video/tag/unrelated/">Unrelated Actor</a></aside></body></html>'''


def config():
    return {'schema_version': 1, 'source_base': BASE, 'source_aliases': 'www.madouqu.com',
            'image_hosts': ['images.example.test'], 'work_mappings': [
                {'source_code': 'tx6085', 'mdc_number': 'TX-6085', 'detail_url': URL,
                 'source_task_id': 12345, 'source_path_sha256': 'a' * 64}]}


def taxonomy():
    return taxonomy_connection({'actors': [{'id': 1, 'name': 'Known Actor',
        'tag_url': BASE+'/video/tag/known/', 'wordpress_tag_id': 1044}],
        'studios': [{'id': 2, 'name': 'Known Studio', 'slug': 'tx'}]})


class FakeFetcher:
    def __init__(self, html=None, picture=None, final=URL):
        self.html, self.picture, self.final = html or source(), picture if picture is not None else png(), final
        self.requests = []

    def fetch(self, url, *, image=False, validate_redirect=None):
        self.requests.append(url)
        if image:
            return self.picture, COVER, 'image/png'
        if self.final != url and validate_redirect:
            validate_redirect(self.final)
        return self.html.encode(), self.final, 'text/html; charset=utf-8'


class CompatibilityTests(unittest.TestCase):
    def engine(self, fetcher=None, cfg=None):
        conn = taxonomy()
        self.addCleanup(conn.close)
        return CompatibilityEngine(cfg or config(), taxonomy=conn, fetcher=fetcher or FakeFetcher())

    def test_uses_verified_main_work_and_actual_image(self):
        fetcher = FakeFetcher()
        work = self.engine(fetcher).work('tx6085')
        self.assertEqual(work.actors, ('Known Actor',))
        self.assertEqual(work.studios, ('Known Studio',))
        self.assertEqual(work.release, '2026-11-02')
        self.assertEqual(work.image.sha256, hashlib.sha256(png()).hexdigest())
        self.assertEqual(fetcher.requests, [URL, COVER])
        self.assertNotIn('title', work.evidence())
        soup = BeautifulSoup(render_detail(work, 'http://compat:8080'), 'html.parser')
        self.assertEqual(soup.select_one('.cao_entry_header header h1').get_text(), 'Verified title & test')
        self.assertEqual(soup.select_one('.meta-category').get_text(), 'Known Studio')
        self.assertIn('番號：TX-6085', soup.get_text())
        self.assertIn('女郎：Known Actor', soup.get_text())
        self.assertNotIn('Unrelated Actor', str(soup))
        self.assertIn('/video/tx6085/', render_search(work, 'http://compat:8080'))
        self.assertNotIn('cao_entry_header', render_search(work, 'http://compat:8080'))

    def test_search_requires_explicit_number_without_punctuation_guess(self):
        engine = self.engine()
        self.assertEqual(engine.mapping_for_number('tx-6085').source_code, 'tx6085')
        for unknown in ['TX6085', 'TX-06085', 'TX-6086', 'TX 6085']:
            with self.assertRaisesRegex(CompatError, 'unmapped_number'):
                engine.mapping_for_number(unknown)

    def test_legacy_search_selects_exact_dashed_detail_with_number_alt(self):
        # MDC's fallback discovers links through this legacy selector and
        # compares the nested image alt with the requested number. The source
        # slug must retain its verified punctuation when the link is followed.
        for code, number in [('tx6085', 'TX-6085'), ('xjx-0756', 'XJX-0756'),
                             ('jdsy-615', 'JDSY-615'), ('xjx-0789', 'XJX-0789'),
                             ('xjx-0775', 'XJX-0775')]:
            with self.subTest(code=code):
                url = BASE + '/video/' + code + '/'
                cfg = config()
                cfg['work_mappings'][0].update(source_code=code, mdc_number=number, detail_url=url)
                engine = self.engine(FakeFetcher(html=source(canonical=url), final=url), cfg)
                work = engine.work(code)
                rendered = BeautifulSoup(render_search(work, 'http://compat:8080'), 'html.parser')
                links = rendered.select('div.entry-media div a')
                self.assertEqual(len(links), 1)
                self.assertEqual(links[0]['href'], 'http://compat:8080/video/' + code + '/')
                self.assertEqual(links[0].select_one('img')['alt'], number)
                self.assertEqual(links[0].select_one('img')['src'], 'http://compat:8080' + image_path(work))
                with self.assertRaisesRegex(CompatError, 'unmapped_number'):
                    engine.mapping_for_number(number.replace('-', ''))

    def test_mapping_identity_and_unique_number(self):
        cfg = config();cfg['work_mappings'][0]['detail_url'] = BASE+'/video/tx6091/'
        with self.assertRaisesRegex(CompatError, 'mapping_detail_identity_conflict'):
            self.engine(cfg=cfg)
        cfg = config();cfg['work_mappings'].append(deepcopy(cfg['work_mappings'][0]))
        with self.assertRaisesRegex(CompatError, 'ambiguous_explicit_mapping'):
            self.engine(cfg=cfg)

    def test_wrong_canonical_and_unknown_template_stop_before_image(self):
        for text, reason in [(source(canonical=BASE+'/video/tx6091/'), 'detail_identity_conflict'),
                             ('<html><body><h1>unknown</h1></body></html>', 'unrecognized_detail_template')]:
            fetcher = FakeFetcher(html=text)
            with self.assertRaisesRegex(CompatError, reason):
                self.engine(fetcher).work('tx6085')
            self.assertEqual(fetcher.requests, [URL])

    def test_cross_work_redirect_is_rejected_before_target_fetch(self):
        fetcher = FakeFetcher(final=BASE+'/video/tx6091/')
        with self.assertRaisesRegex(CompatError, 'detail_identity_conflict'):
            self.engine(fetcher).work('tx6085')
        self.assertEqual(fetcher.requests, [URL])

    def test_unknown_actor_and_studio_are_not_rendered(self):
        for text, reason in [(source(actor='Unknown Actor'), 'unknown_actor_tag'),
                             (source(category='unknown'), 'unknown_studio_term')]:
            fetcher = FakeFetcher(html=text)
            with self.assertRaisesRegex(CompatError, reason):
                self.engine(fetcher).work('tx6085')
            self.assertEqual(fetcher.requests, [URL])

    def test_invalid_or_tiny_cover_is_rejected(self):
        for raw in [b'<html>not image</html>', b'']:
            with self.assertRaisesRegex(CompatError, 'invalid_image_bytes'):
                self.engine(FakeFetcher(picture=raw)).work('tx6085')
        output = BytesIO();Image.new('RGB', (1, 1)).save(output, format='PNG')
        with self.assertRaisesRegex(CompatError, 'invalid_image_dimensions'):
            validate_image(output.getvalue(), source_url=COVER, content_type='image/png')

    def test_no_stale_result_after_validation_failure(self):
        now = [0];fetcher = FakeFetcher()
        engine = CompatibilityEngine(config(), taxonomy=taxonomy(), fetcher=fetcher, clock=lambda: now[0])
        self.addCleanup(engine.taxonomy.close)
        good = engine.work('tx6085')
        self.assertIs(good, engine.work('tx6085'))
        now[0] = 301;fetcher.html = source(canonical=BASE+'/video/tx6091/')
        with self.assertRaisesRegex(CompatError, 'detail_identity_conflict'):
            engine.work('tx6085')

    def test_private_image_and_nonallowlisted_hosts_blocked(self):
        fetcher = BoundedFetcher(image_hosts=['127.0.0.1'])
        with self.assertRaisesRegex(CompatError, 'unapproved_image_host'):
            fetcher._url('https://other.example/cover.jpg', image=True)
        with self.assertRaisesRegex(CompatError, 'nonpublic_fetch_address'):
            fetcher._url('https://127.0.0.1/cover.jpg', image=True)

    def test_solver_preserves_final_url_and_checks_identity(self):
        class Response:
            status_code = 200
            headers = {}
            def iter_content(self, _): yield json.dumps(self.payload).encode()
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def json(self): return self.payload
        class Solver:
            trust_env = True
            def __init__(self, payload): self.payload, self.calls = payload, []
            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                response = Response();response.payload = self.payload;return response
        payload = {'status': 'ok', 'solution': {'status': 200, 'url': URL, 'response': source()}}
        solver = Solver(payload)
        fetcher = BoundedFetcher(image_hosts=[], flaresolverr_url='http://solver:8191', solver_session=solver)
        fetcher._url = lambda *args, **kwargs: None
        fetcher._direct = lambda *args, **kwargs: (_ for _ in ()).throw(CompatError('source_http_403'))
        observed = []
        raw, final, content_type = fetcher.fetch(URL, validate_redirect=observed.append)
        self.assertEqual(final, URL);self.assertEqual(observed, [URL]);self.assertIn(b'Verified', raw)
        self.assertEqual(solver.calls[0][0], 'http://solver:8191/v1')
        self.assertEqual(solver.calls[0][1]['json']['url'], URL)
        def reject(url):
            if url != URL: raise CompatError('detail_identity_conflict')
        payload['solution']['url'] = BASE+'/video/tx6091/'
        with self.assertRaisesRegex(CompatError, 'detail_identity_conflict'):
            fetcher.fetch(URL, validate_redirect=reject)
        self.assertFalse(solver.trust_env)

    def test_http_serves_only_work_bound_image_and_rejects_ambiguous_search(self):
        engine = self.engine()
        server = CompatibilityServer(('127.0.0.1', 0), engine=engine, public_base='http://compat:8080')
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
        try:
            base = f'http://127.0.0.1:{server.server_port}'
            for path, status in [('/?s=TX6085', 404), ('/?s=TX-6085&s=TX-6091', 422),
                                  ('/video/tx6091/', 404), ('/video/tx6085/?other=1', 404)]:
                with self.assertRaises(HTTPError) as caught:
                    urlopen(base+path, timeout=3)
                self.assertEqual(caught.exception.code, status);caught.exception.close()
            with urlopen(base+'/?s=TX-6085', timeout=3) as response:
                self.assertIn(b'/video/tx6085/', response.read())
            path = image_path(engine.work('tx6085'))
            with urlopen(base+path, timeout=3) as response:
                self.assertEqual(response.read(), png())
        finally:
            server.shutdown();server.server_close();thread.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
