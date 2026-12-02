"""Observed lead-image srcset fixes, tested through real parser and compat engine."""
from io import BytesIO
import unittest
from PIL import Image

from app.mdc_compat import CompatibilityEngine, CompatError, taxonomy_connection
from app.source_parser import SourceParseError, parse_detail

BASE = 'https://madouqu.com'
URL = BASE + '/video/fixture-001/'
PATH = '/wp-content/uploads/2026/03/fixture-cover.jpg'
OLD = 'https://retired-images.example' + PATH
ORIGIN = BASE + PATH
SRCSET = ('https://i0.wp.com/madouqu.com' + PATH + '?w=800&ssl=1 800w, '
          'https://i0.wp.com/madouqu.com' + PATH + '?resize=300%2C169&ssl=1 300w')


def page(*, src=OLD, srcset=SRCSET, lead_class='mdqn-article-lead', extra='', og=OLD):
    return f'''<html><head><link rel="canonical" href="{URL}">
    <meta property="og:image" content="{og}"></head><body class="single postid-123">
    <article class="entry post-123 category-tx tag-1044">
    <header class="entry-header"><h1>Fixture work title</h1><div class="card-meta">
    <a data-term-id="1044" href="/video/tag/known/">Known Actor</a></div>
    <time datetime="2026-11-02T14:27:11+08:00"></time></header>
    <div class="entry-content"><img class="{lead_class}" src="{src}"
    srcset="{srcset}" width="800" height="450">{extra}</div></article></body></html>'''


def parse(html):
    return parse_detail(html, requested_url=URL, final_url=URL, base_url=BASE)


class SourceCoverSrcsetTests(unittest.TestCase):
    def test_exact_main_lead_srcset_restores_declared_source_origin(self):
        d = parse(page())
        self.assertEqual(d['cover_url'], ORIGIN)
        self.assertEqual(d['field_sources']['cover_url'], 'main-lead-srcset-origin')
        self.assertEqual((d['code'], d['post_id']), ('fixture-001', 123))
        self.assertTrue(d['identity']['verified'])

    def test_direct_cdn_origin_and_wordpress_variants(self):
        cover = 'https://img.madouqu.com' + PATH
        variants = (f'{cover} 1024w, {cover[:-4]}-300x169.jpg 300w, '
                    f'{cover[:-4]}-responsive-640x360.jpg 640w')
        detail = parse(page(src=cover, og=cover, srcset=variants))
        self.assertEqual(detail['cover_url'], cover)
        self.assertEqual(detail['field_sources']['cover_url'], 'main-lead-srcset-origin')
        from app.image_proxy import validate_cover_url
        validate_cover_url(cover)

    def test_retired_host_with_explicit_matching_direct_cdn_original(self):
        old = 'https://md.hm1225.cyou' + PATH
        cdn = 'https://img.madouqu.com' + PATH
        self.assertEqual(parse(page(src=old, og=old, srcset=cdn + ' 640w'))['cover_url'], cdn)
        with self.assertRaises(SourceParseError):
            parse(page(src=old, og=old, srcset=cdn.replace('fixture-cover', 'other') + ' 640w'))

    def test_direct_cdn_large_responsive_set_remains_bounded(self):
        cdn = 'https://img.madouqu.com' + PATH
        variants = [f'{cdn[:-4]}-responsive-{w}x100.jpg {w}w' for w in range(100, 132)]
        def srcset(count):
            return ', '.join([cdn + ' 4096w', *variants[:count]])
        self.assertEqual(parse(page(src=cdn, og=cdn, srcset=srcset(20)))['cover_url'], cdn)
        with self.assertRaises(SourceParseError):
            parse(page(src=cdn, og=cdn, srcset=srcset(32)))

    def test_direct_cdn_members_belong_to_the_same_cover(self):
        cover = 'https://img.madouqu.com' + PATH
        thumb = cover[:-4] + '-300x169.jpg'
        for variant in (thumb.replace('img.', 'other.'), thumb.replace('https:', 'http:'),
                        thumb.replace('fixture-cover', 'another'), thumb + '?w=300',
                        thumb.replace('300x169', '301x169'), thumb.replace('.jpg', '.png')):
            with self.subTest(variant=variant), self.assertRaises(SourceParseError):
                parse(page(src=cover, og=cover, srcset=f'{cover} 1024w, {variant} 300w'))
        with self.assertRaises(SourceParseError):
            parse(page(src=cover, og=cover, srcset=f'{thumb} 300w'))

    def test_missing_srcset_never_blindly_replaces_retired_host(self):
        self.assertEqual(parse(page(srcset=''))['cover_url'], OLD)

    def test_only_the_unique_owned_lead_may_promote_the_origin(self):
        for html in (
            page(lead_class='ordinary-image'),
            page(extra=f'<article class="resource-card"><img class="mdqn-article-lead" src="{OLD}" srcset="{SRCSET}" width="800"></article>', lead_class='ordinary-image'),
            page(srcset='', extra=f'<aside><img src="{OLD}" srcset="{SRCSET}"></aside>'),
        ):
            with self.subTest(html=html):
                self.assertEqual(parse(html)['cover_url'], OLD)

    def test_multiple_owned_leads_are_rejected(self):
        html = page(extra=f'<img class="mdqn-article-lead" src="{OLD}" srcset="{SRCSET}" width="800">')
        with self.assertRaises(SourceParseError):
            parse(html)

    def test_srcset_proxy_source_host_path_and_original_size_conflicts_fail_closed(self):
        bad = (
            SRCSET.replace('i0.wp.com', 'unknown-proxy.example'),
            SRCSET.replace('/madouqu.com/', '/other.example/'),
            SRCSET.replace('fixture-cover.jpg', 'another-work.jpg'),
            SRCSET + ', https://i0.wp.com/madouqu.com/wp-content/uploads/another.jpg?w=800&ssl=1 800w',
            SRCSET.replace('https://i0.wp.com', 'http://i0.wp.com'),
            SRCSET.replace('i0.wp.com/', 'user@i0.wp.com/'),
            SRCSET.replace('i0.wp.com/', 'i0.wp.com:444/'),
            SRCSET.replace('&ssl=1', '&ssl=0'),
            SRCSET.replace('?w=800&', '?w=800&w=800&'),
            SRCSET.replace('?w=800&', '?w=799&'),
            SRCSET.replace('?w=800&', '?redirect=https%3A%2F%2Fevil.example&w=800&'),
            SRCSET.replace('800w', '2x'),
        )
        for value in bad:
            with self.subTest(value=value), self.assertRaises(SourceParseError):
                parse(page(srcset=value))

    def test_og_cover_must_match_the_same_lead_src(self):
        with self.assertRaises(SourceParseError):
            parse(page(og='https://other.example/wp-content/uploads/another-work.jpg'))

    def test_cover_path_cannot_use_encoded_traversal_or_separators(self):
        for path in ('/wp-content/uploads/../secret.jpg', '/wp-content/uploads/%2e%2e/secret.jpg',
                     '/wp-content/uploads/one%2ftwo.jpg', '/wp-content/uploads/one%5ctwo.jpg'):
            with self.subTest(path=path), self.assertRaises(SourceParseError):
                parse(page(src='https://retired-images.example' + path, og='https://retired-images.example' + path,
                           srcset='https://i0.wp.com/madouqu.com'+path+'?w=800&ssl=1 800w'))

    def test_current_source_host_covers_stay_unchanged(self):
        self.assertEqual(parse(page(src=ORIGIN, og=ORIGIN))['cover_url'], ORIGIN)

    def test_requested_identity_guard_still_runs_before_cover_normalization(self):
        with self.assertRaises(SourceParseError):
            parse(page().replace('rel="canonical" href="'+URL, 'rel="canonical" href="'+BASE+'/video/another/'))

    def test_compat_fetches_only_proven_source_origin_and_keeps_image_validation(self):
        output = BytesIO(); Image.new('RGB', (800, 450), 'navy').save(output, format='JPEG')
        raw = output.getvalue()
        class Fetcher:
            def __init__(self): self.calls = []
            def fetch(self, url, *, image=False, validate_redirect=None):
                self.calls.append((url, image))
                if image:
                    if url != ORIGIN: raise CompatError('unapproved_image_host')
                    return raw, ORIGIN, 'image/jpeg'
                return page().encode(), URL, 'text/html'
        taxonomy = taxonomy_connection({'actors':[{'id':1,'name':'Known Actor','tag_url':BASE+'/video/tag/known/','wordpress_tag_id':1044}],
                                        'studios':[{'id':2,'name':'Known Studio','slug':'tx'}]})
        self.addCleanup(taxonomy.close)
        fetcher = Fetcher()
        cfg={'schema_version':1,'source_base':BASE,'image_hosts':['madouqu.com'],
             'work_mappings':[{'source_code':'fixture-001','mdc_number':'FX-001','detail_url':URL,'source_task_id':1,'source_path_sha256':'a'*64}]}
        work = CompatibilityEngine(cfg, taxonomy=taxonomy, fetcher=fetcher).work('fixture-001')
        self.assertEqual(fetcher.calls, [(URL, False), (ORIGIN, True)])
        self.assertEqual(work.image.source_url, ORIGIN)
        self.assertEqual((work.image.width, work.image.height), (800, 450))


if __name__ == '__main__':
    unittest.main()
