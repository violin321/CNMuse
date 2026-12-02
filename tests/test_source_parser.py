"""Offline identity and DOM-boundary regressions for source HTML parsing.

Fixtures retain the observed 2026-11-09 DOM skeleton with synthetic text/URLs.
Legacy cases exercise confirmed old rules, not an archived real old template.
"""
import unittest

from app.source_parser import (PARSER_VERSION, SourceParseError, parse_archive, parse_detail,
                               validate_archive_url, validate_detail_url)


BASE = 'https://madouqu.com'
DETAIL = BASE + '/video/fixture-001/'
ARCHIVE = BASE + '/video/tag/main-actor/'


def detail(*, code='fixture-001', canonical=None, actors=('Main actor',), body=True,
           post_id=101, body_post_id=None, title='Synthetic work', recommendations=True):
    canonical = canonical or BASE + '/video/' + code + '/'
    tags = ''.join(f'<a href="/video/tag/{name.lower().replace(" ", "-")}/">{name}</a>' for name in actors)
    return f'''<html><head><link rel="canonical" href="{canonical}">
    <meta property="og:url" content="{canonical}"><meta property="og:title" content="{title}">
    <meta property="og:image" content="https://images.example/work.jpg"></head>
    <body class="single postid-{body_post_id or post_id}"><main class="wrap single-main">
    <article class="entry post-{post_id} category-tx tag-1044"><header class="entry-header">
    <h1>{title}</h1><div class="card-meta">{tags}<time datetime="2026-11-08T00:00:00+08:00"></time>
    </div></header>{'<div class="entry-content"><p>Work body</p><a href="magnet:?xt=urn:btih:123">Main resource</a></div>' if body else ''}
    </article></main>{'<aside><div class="resource-grid"><article class="resource-card"><div class="card-meta"><a href="/video/tag/recommended/">Recommended actor</a><time datetime="1999-01-01"></time></div><a href="magnet:?xt=urn:btih:456">Recommended resource</a></article></div></aside>' if recommendations else ''}
    </body></html>'''


def archive(*, page=1, canonical=None, cards=('fixture-002', 'fixture-001'), pager=True,
            empty_marker=False, outside=True, body_tag_id=1044):
    page_url = ARCHIVE if page == 1 else ARCHIVE + f'page/{page}/'
    canonical = canonical or page_url
    cards_html = ''.join(f'''<article class="resource-card post-{n+100}">
      <a class="cover-link" href="/video/{code}/">image</a><div class="card-body">
      <h2><a href="/video/{code}/">Title {code}</a></h2><div class="card-meta">
      <a href="/video/tag/main-actor/">Main actor</a></div></div></article>'''
      for n, code in enumerate(cards))
    return f'''<html><head><link rel="canonical" href="{canonical}"></head>
      <body class="archive tag tag-{body_tag_id}"><main id="main" class="wrap listing-main">
      <div class="resource-grid">{cards_html}</div>{'<section class="no-results not-found"><p>No results found.</p></section>' if empty_marker else ''}
      {f'<nav class="pagination"><ul class="page-numbers"><li><span class="current">{page}</span></li><li><a href="{ARCHIVE}page/2/">2</a></li><li><a href="{ARCHIVE}page/11/">11</a></li></ul></nav>' if pager else ''}
      </main>{'<aside><div class="resource-grid"><article class="resource-card"><h2><a href="/video/outside/">Outside</a></h2></article></div><a href="/video/tag/main-actor/page/999/">999</a></aside>' if outside else ''}
      </body></html>'''


class UrlValidationTests(unittest.TestCase):
    def test_chinese_detail_slug_remains_one_exact_encoded_identity(self):
        from urllib.parse import quote
        slug = '测试作品'
        encoded = quote(slug).lower()
        self.assertEqual(validate_detail_url('/video/' + quote(slug) + '/', base_url=BASE),
                         {'url': BASE + '/video/' + encoded + '/', 'code': encoded})
        self.assertEqual(validate_detail_url('/video/' + slug + '/', base_url=BASE)['code'], encoded)
        for unsafe in ('%252f', '%E4%B8', '%FF', '%zz', '测试%2f作品', '测试%5c作品',
                       '测试%252f作品', '测试%20作品', '测试%00作品', '测试%3fother', '测试。'):
            with self.subTest(unsafe=unsafe), self.assertRaises(SourceParseError):
                validate_detail_url('/video/' + unsafe + '/', base_url=BASE)

    def test_detail_validation_is_pure_and_preserves_punctuation(self):
        self.assertEqual(validate_detail_url('/video/Fixture-001', base_url=BASE),
                         {'url': BASE + '/video/Fixture-001/', 'code': 'Fixture-001'})
        self.assertEqual(validate_detail_url('https://www.madouqu.com/video/fixture-001/', base_url=BASE,
                                            aliases='www.madouqu.com')['url'], DETAIL)

    def test_archive_validation_returns_decoded_tag_and_page(self):
        self.assertEqual(validate_archive_url('/video/tag/%E6%B5%8B%E8%AF%95/page/2/', base_url=BASE),
                         {'url': BASE + '/video/tag/%E6%B5%8B%E8%AF%95/page/2/',
                          'tag_slug': '测试', 'page_number': 2})

    def test_both_preflight_validators_reject_external_auth_and_abnormal_port(self):
        for validator, suffix in ((validate_detail_url, '/video/work-001/'),
                                  (validate_archive_url, '/video/tag/actor/')):
            for origin in ('https://external.test', 'https://user:password@madouqu.com',
                           'https://madouqu.com:65536', 'https://madouqu.com:8080'):
                with self.subTest(origin=origin, validator=validator.__name__), self.assertRaises(SourceParseError):
                    validator(origin + suffix, base_url=BASE)

    def test_preflight_validators_reject_queries_and_wrong_path_kinds(self):
        cases = ((validate_detail_url, ['/?s=work', '/video/tag/actor/', '/video/fixture%2F001/',
                                         '/video/work/?s=other', '/wp-content/uploads/work.jpg']),
                 (validate_archive_url, ['/?s=actor', '/video/work/', '/video/tag/actor/?s=other',
                                          '/video/tag/actor/page/0/', '/video/tag/%2E%2E/']))
        for validator, urls in cases:
            for url in urls:
                with self.subTest(url=url, validator=validator.__name__), self.assertRaises(SourceParseError):
                    validator(url, base_url=BASE)


class DetailParserTests(unittest.TestCase):
    def test_nested_body_wrapper_is_one_main_scope_but_siblings_remain_ambiguous(self):
        html = detail().replace('<p>Work body</p>',
                                '<div class="entry-content"><p>Work body</p></div>')
        parsed = self.parse(html)
        self.assertIn('Main resource', parsed['body_html'])
        self.assertNotIn('Recommended resource', parsed['body_html'])
        siblings = detail().replace('</article></main>',
                                    '<div class="entry-content">second body</div></article></main>')
        with self.assertRaises(SourceParseError):
            self.parse(siblings)

    def test_chinese_slug_accepts_same_work_canonical_and_rejects_other_work(self):
        from urllib.parse import quote
        url = BASE + '/video/' + quote('测试作品') + '/'
        parsed = parse_detail(detail(code='测试作品'), requested_url=url, base_url=BASE)
        self.assertEqual(parsed['code'], quote('测试作品').lower())
        with self.assertRaises(SourceParseError):
            parse_detail(detail(code='不同作品'), requested_url=url, base_url=BASE)

    def parse(self, html, **kwargs):
        return parse_detail(html, requested_url=DETAIL, final_url=DETAIL, base_url=BASE, **kwargs)

    def test_main_article_excludes_recommendation_actors_dates_resources(self):
        result = self.parse(detail())
        self.assertEqual([x['name'] for x in result['raw_actor_tags']], ['Main actor'])
        self.assertEqual(result['publish_time'], '2026-11-08T00:00:00+08:00')
        self.assertIn('Main resource', result['body_html'])
        self.assertNotIn('Recommended resource', result['body_html'])
        self.assertEqual(result['category_slugs'], ['tx'])
        self.assertEqual(result['post_id'], 101)
        self.assertEqual(result['parser_version'], PARSER_VERSION)

    def test_real_joint_performance_preserved_in_order(self):
        result = self.parse(detail(actors=('Actor A', 'Actor B', 'Actor A')))
        self.assertEqual([x['name'] for x in result['raw_actor_tags']], ['Actor A', 'Actor B'])

    def test_different_canonical_is_rejected(self):
        with self.assertRaises(SourceParseError):
            self.parse(detail(canonical=BASE + '/video/fixture-002/'))

    def test_different_final_url_is_rejected(self):
        with self.assertRaises(SourceParseError):
            parse_detail(detail(), requested_url=DETAIL, final_url=BASE + '/video/other/', base_url=BASE)

    def test_search_results_and_unknown_template_are_rejected(self):
        for html in ('<h1>Search results</h1><article class="resource-card">Other work</article>',
                     '<div class="entry-content">body without main article</div>',
                     '<html><title>Just a moment...</title><form id="challenge-form"></form></html>'):
            with self.subTest(html=html), self.assertRaises(SourceParseError):
                self.parse(html)

    def test_missing_body_duplicate_article_and_post_identity_conflicts_rejected(self):
        cases = [detail(body=False), detail().replace('</main>', '<article class="entry"><h1>other</h1><div class="entry-content">other</div></article></main>'), detail(body_post_id=102)]
        for html in cases:
            with self.subTest(html=html), self.assertRaises(SourceParseError):
                self.parse(html)

    def test_recommended_post_ids_do_not_create_false_identity_conflict(self):
        html = detail().replace('class="resource-card"', 'class="resource-card post-9999"')
        self.assertEqual(self.parse(html)['post_id'], 101)

    def test_og_conflict_is_rejected(self):
        html = detail().replace(f'property="og:url" content="{DETAIL}"', f'property="og:url" content="{BASE}/video/other/"')
        with self.assertRaises(SourceParseError):
            self.parse(html)

    def test_number_is_not_complete_title(self):
        with self.assertRaises(SourceParseError):
            self.parse(detail(title='fixture-001'))

    def test_relative_cover_and_main_image_fallback(self):
        html = detail().replace('https://images.example/work.jpg', '/wp-content/uploads/cover.jpg')
        self.assertEqual(self.parse(html)['cover_url'], BASE + '/wp-content/uploads/cover.jpg')
        html = detail().replace('<meta property="og:image" content="https://images.example/work.jpg">', '').replace('<p>Work body</p>', '<p><img class="wp-image-1" src="/placeholder.png" data-src="/wp-content/uploads/real.jpg"></p>')
        self.assertEqual(self.parse(html)['cover_url'], BASE + '/wp-content/uploads/real.jpg')

    def test_unlabelled_body_tag_is_not_an_actor_candidate(self):
        html = detail().replace('<p>Work body</p>', '<p><a href="/video/tag/unclassified/">Unclassified tag</a></p>')
        self.assertEqual([x['name'] for x in self.parse(html)['raw_actor_tags']], ['Main actor'])

    def test_old_confirmed_rule_fixture_is_scoped(self):
        html = f'''<html><body><main id="main"><article class="post hentry post-101">
        <div class="cao_entry_header"><header><h1 class="entry-title">Legacy synthetic work</h1>
        <span class="meta-category"><a>Parent</a><a>Leaf</a></span></header></div>
        <div class="entry-content u-text-format u-clearfix"><p>女郎：<a href="/video/tag/actor/">Actor</a></p></div>
        </article></main><aside><a href="/video/tag/outside/">Outside</a></aside></body></html>'''
        result = self.parse(html)
        self.assertEqual(result['title'], 'Legacy synthetic work')
        self.assertEqual(result['studio_names'], ['Parent', 'Leaf'])
        self.assertEqual([x['name'] for x in result['raw_actor_tags']], ['Actor'])
        self.assertIn('missing_canonical', result['warnings'])

    def test_hyphens_and_leading_zeros_not_discarded(self):
        url = BASE + '/video/fixture-001/'
        self.assertEqual(self.parse(detail())['code'], 'fixture-001')
        for wrong in ('fixture001', 'fixture-1'):
            with self.assertRaises(SourceParseError):
                parse_detail(detail(code=wrong), requested_url=url, final_url=url, base_url=BASE)

    def test_empty_main_body_is_rejected(self):
        html = detail().replace('<p>Work body</p><a href="magnet:?xt=urn:btih:123">Main resource</a>', '')
        with self.assertRaises(SourceParseError):
            self.parse(html)

    def test_known_domain_alias_is_accepted(self):
        result = parse_detail(detail(canonical='https://www.madouqu.com/video/fixture-001/'), requested_url=DETAIL, final_url=DETAIL, base_url=BASE, aliases='www.madouqu.com')
        self.assertEqual(result['code'], 'fixture-001')

    def test_external_auth_invalid_port_search_query_and_encoded_path_rejected(self):
        for url in ('https://other.test/video/fixture-001/', 'https://user@madouqu.com/video/fixture-001/',
                    'https://madouqu.com:99999/video/fixture-001/', BASE + '/?s=fixture-001',
                    BASE + '/video/fixture%2F001/', BASE + '/video/fixture-001/?s=other'):
            with self.subTest(url=url), self.assertRaises(SourceParseError):
                parse_detail(detail(), requested_url=url, final_url=url, base_url=BASE)


class ArchiveParserTests(unittest.TestCase):
    def parse(self, html, **kwargs):
        return parse_archive(html, requested_url=ARCHIVE, final_url=ARCHIVE, base_url=BASE, **kwargs)

    def test_cards_preserve_title_order_and_exclude_sidebars(self):
        result = self.parse(archive())
        self.assertEqual([x['code'] for x in result['cards']], ['fixture-002', 'fixture-001'])
        self.assertEqual([x['title'] for x in result['cards']], ['Title fixture-002', 'Title fixture-001'])
        self.assertEqual(result['last_page'], 11)
        self.assertFalse(result['explicit_empty'])
        self.assertEqual(result['next_page'], 2)

    def test_duplicate_cards_and_anchors_are_deduplicated_in_place(self):
        result = self.parse(archive(cards=('fixture-002', 'fixture-002', 'fixture-001')))
        self.assertEqual([x['code'] for x in result['cards']], ['fixture-002', 'fixture-001'])

    def test_unknown_empty_is_failure_but_explicit_empty_is_valid(self):
        with self.assertRaises(SourceParseError):
            self.parse(archive(cards=(), empty_marker=False, pager=False))
        self.assertTrue(self.parse(archive(cards=(), empty_marker=True, pager=False))['explicit_empty'])

    def test_unrecognised_main_and_recommendations_only_are_rejected(self):
        for html in ('<main><p>empty tag page</p></main>', '<aside><div class="resource-grid"><article class="resource-card"><h2><a href="/video/fixture-001/">Other</a></h2></article></div></aside>'):
            with self.subTest(html=html), self.assertRaises(SourceParseError):
                self.parse(html)

    def test_cross_actor_canonical_final_and_tag_id_are_rejected(self):
        with self.assertRaises(SourceParseError):
            self.parse(archive(canonical=BASE + '/video/tag/other/'))
        with self.assertRaises(SourceParseError):
            parse_archive(archive(), requested_url=ARCHIVE, final_url=BASE + '/video/tag/other/', base_url=BASE)
        with self.assertRaises(SourceParseError):
            self.parse(archive(), actor_tag_id=999)

    def test_page_two_cannot_accept_page_one_canonical_or_current_marker(self):
        page2 = ARCHIVE + 'page/2/'
        with self.assertRaises(SourceParseError):
            parse_archive(archive(), requested_url=page2, final_url=page2, base_url=BASE)
        html = archive(canonical=page2)
        with self.assertRaises(SourceParseError):
            parse_archive(html, requested_url=page2, final_url=page2, base_url=BASE)

    def test_cross_archive_pager_and_external_card_are_rejected(self):
        html = archive().replace(ARCHIVE + 'page/11/', BASE + '/video/tag/other/page/11/')
        with self.assertRaises(SourceParseError):
            self.parse(html)
        html = archive().replace('href="/video/fixture-002/"', 'href="https://other.test/video/fixture-002/"')
        with self.assertRaises(SourceParseError):
            self.parse(html)

    def test_case_of_percent_encoding_does_not_change_actor_identity(self):
        url = BASE + '/video/tag/%E6%B5%8B%E8%AF%95/'
        html = archive(canonical=url.lower()).replace(ARCHIVE, url)
        result = parse_archive(html, requested_url=url, final_url=url, base_url=BASE)
        self.assertEqual(result['identity']['tag_slug'], '测试')

    def test_disguised_search_page_lacks_archive_identity(self):
        html = archive().replace('<link rel="canonical" href="' + ARCHIVE + '">', '').replace('class="archive tag tag-1044"', 'class="search search-results"')
        with self.assertRaises(SourceParseError):
            self.parse(html)

    def test_card_actor_tags_remain_candidates_and_case_variants_deduplicate(self):
        result = self.parse(archive(cards=('fixture-001', 'FIXTURE-001')))
        self.assertEqual(len(result['cards']), 1)
        self.assertEqual(result['cards'][0]['raw_actor_tags'][0]['name'], 'Main actor')

    def test_expected_tag_url_is_enforced(self):
        with self.assertRaises(SourceParseError):
            self.parse(archive(), expected_tag_url=BASE + '/video/tag/other/')


if __name__ == '__main__':
    unittest.main()
