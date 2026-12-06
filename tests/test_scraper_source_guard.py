"""Real parser -> isolated DB -> transfer boundary regression checks."""
import os
import tempfile
import unittest
from unittest.mock import patch

from app import database as db
from app.scraper import MadouScraper, SourcePage

BASE = 'https://madouqu.com'
URL = BASE + '/video/tx001/'
MAGNET = 'magnet:?xt=urn:btih:' + '1' * 40


def archive(*, slug='main', empty=False, page=1, last=1):
    url = f'{BASE}/video/tag/{slug}/' + (f'page/{page}/' if page > 1 else '')
    grid = '<section class="no-results">No works</section>' if empty else (
        f'<div class="resource-grid"><article class="resource-card"><h2><a href="{URL}">Work title</a></h2></article></div>')
    pager = f'<nav class="pagination"><ul class="page-numbers"><a href="{BASE}/video/tag/{slug}/page/{last}/">{last}</a></ul></nav>' if last > 1 else ''
    return f'<html><head><link rel="canonical" href="{url}"></head><body class="archive tag"><main class="listing-main">{grid}{pager}</main></body></html>'


def detail(*, canonical=URL, actors=('Main',), category=True):
    tags = ''.join(f'<a href="{BASE}/video/tag/{name.lower()}/">{name}</a>' for name in actors)
    return f'''<html><head><link rel="canonical" href="{canonical}">
      <meta property="og:image" content="https://images.example/cover.jpg"></head>
      <body class="single postid-123"><article class="entry post-123 {'category-tx' if category else ''}">
      <header class="entry-header"><h1>Actual work title</h1><div class="card-meta">{tags}
      <time datetime="2026-11-08T00:00:00+08:00"></time></div></header>
      <div class="entry-content"><a href="{MAGNET}">Main file</a></div></article>
      <div class="resource-grid"><article class="resource-card"><a href="{BASE}/video/tag/other/">Other</a>
      <a href="magnet:?xt=urn:btih:{'2'*40}">Recommended file</a></article></div></body></html>'''


class ScraperSourceGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'guard.db')
        db.init_db(); db.set_setting('request_delay', '0')
        with db.get_db() as conn:
            for actor_id, name in [(1, 'Main'), (2, 'Other'), (3, 'Hint')]:
                conn.execute("INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date) VALUES(?,?,?,1,'all')",
                             (actor_id, name, f'{BASE}/video/tag/{name.lower()}/'))
            conn.execute("INSERT INTO studios(name,slug) VALUES('Studio','tx')")

    def tearDown(self):
        db.DB_PATH = self.old; self.temp.cleanup()

    def run_source(self, pages, actor='Main', push=False, **kwargs):
        scraper = MadouScraper()
        with patch.object(scraper, '_get', side_effect=pages) as get, patch('app.scraper.CD2Client') as cd2:
            result = scraper.fetch_actor_videos(actor, max_pages=3, auto_push=push, **kwargs)
        return result, get, cd2.return_value

    def test_actual_parser_writes_only_main_actor_and_resource(self):
        result, _, cd2 = self.run_source([archive(), detail()])
        self.assertTrue(result['success']); self.assertEqual(result['discovered_new'], 1)
        with db.get_db() as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT a.name FROM video_actors v JOIN actors a ON a.id=v.actor_id')], ['Main'])
            self.assertEqual([r[0] for r in conn.execute('SELECT magnet FROM video_source_links')], [MAGNET])
            self.assertEqual(tuple(conn.execute('SELECT actor_name,category FROM videos').fetchone()), ('Main', 'Studio'))
        cd2.add_offline_task.assert_not_called()

    def test_archive_hint_alone_cannot_add_relation_or_transfer(self):
        result, _, cd2 = self.run_source([archive(slug='hint'), detail()], actor='Hint', push=True)
        self.assertTrue(result['success']); self.assertEqual(result['pushed_count'], 0)
        with db.get_db() as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT actor_id FROM video_actors')], [1])
        cd2.add_offline_task.assert_not_called()

    def test_canonical_or_final_wrong_work_writes_nothing(self):
        for html in (detail(canonical=BASE+'/video/tx002/'),
                     SourcePage(detail(), final_url=BASE+'/video/tx002/')):
            with self.subTest(kind=type(html).__name__):
                result, _, cd2 = self.run_source([archive(), html])
                self.assertTrue(result['partial']); self.assertEqual(result['failed_detail_count'], 1)
                with db.get_db() as conn:
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 0)
                    self.assertIsNone(conn.execute('SELECT last_synced_at FROM actors WHERE id=1').fetchone()[0])
                cd2.add_offline_task.assert_not_called()

    def test_unknown_empty_page_is_failure_and_known_empty_is_success(self):
        result, _, _ = self.run_source(['<html>New unknown template</html>'])
        self.assertTrue(result['partial'])
        with db.get_db() as conn:
            self.assertIsNone(conn.execute('SELECT last_synced_at FROM actors WHERE id=1').fetchone()[0])
        result, _, _ = self.run_source([archive(empty=True)])
        self.assertTrue(result['success']); self.assertEqual(result['total_found'], 0)

    def test_current_version_cache_skips_detail_but_not_archive(self):
        self.run_source([archive(), detail()])
        result, get, _ = self.run_source([archive()])
        self.assertEqual(get.call_count, 1); self.assertEqual(result['unchanged_count'], 1)
        with db.get_db() as conn:
            conn.execute("UPDATE source_detail_cache SET parser_version='old'")
        result, get, _ = self.run_source([archive(), detail()])
        self.assertEqual(get.call_count, 2); self.assertEqual(result['metadata_updated'], 1)

    def test_repeated_page_cannot_mark_sync_success(self):
        result, _, _ = self.run_source([archive(last=2), detail(), archive(page=2, last=2)])
        self.assertTrue(result['partial']); self.assertEqual(result['failed_page_count'], 1)

    def test_unknown_category_preserves_existing_category(self):
        self.run_source([archive(), detail()])
        with db.get_db() as conn:
            conn.execute("DELETE FROM source_detail_cache")
        self.run_source([archive(), detail(category=False)])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT category FROM videos').fetchone()[0], 'Studio')

    def test_true_multiple_main_actors_remain_multiple(self):
        self.run_source([archive(), detail(actors=('Main', 'Other'))])
        with db.get_db() as conn:
            self.assertEqual({r[0] for r in conn.execute('SELECT actor_id FROM video_actors')}, {1, 2})

    def test_external_detail_is_rejected_before_network(self):
        scraper = MadouScraper()
        with patch.object(scraper, '_get') as get:
            self.assertIsNone(scraper.fetch_video_detail('https://other.example/video/tx001/'))
        get.assert_not_called()

    def test_redirect_to_other_work_is_not_requested(self):
        scraper = MadouScraper()
        from unittest.mock import Mock
        response = Mock(status_code=302, headers={'Location': BASE+'/video/tx002/'})
        with patch.object(scraper.session, 'get', return_value=response) as get, \
                patch('app.scraper.urllib.request.build_opener') as fallback:
            self.assertIsNone(scraper._get(URL))
        self.assertEqual(get.call_count, 1); fallback.assert_not_called()

    def test_manual_record_is_not_overwritten_or_given_new_relations(self):
        with db.get_db() as conn:
            conn.execute('''INSERT INTO videos(code,title,detail_url,actor_name,category,magnet,source,media_type,collection_count,byte_muse_data)
                VALUES('tx001','Manual title',?,'Hint','Manual studio',?,'manual','collection',5,'manual-data')''', (URL, MAGNET))
        self.run_source([archive(), detail()], push=True)
        _, get, cd2 = self.run_source([archive()], push=True)
        self.assertEqual(get.call_count, 1)
        cd2.add_offline_task.assert_not_called()
        with db.get_db() as conn:
            self.assertEqual(tuple(conn.execute('SELECT title,actor_name,category,media_type,collection_count,byte_muse_data FROM videos').fetchone()),
                             ('Manual title', 'Hint', 'Manual studio', 'collection', 5, 'manual-data'))
            self.assertEqual(conn.execute('SELECT count(*) FROM video_actors').fetchone()[0], 0)

    def test_cached_attribution_cannot_send_different_persisted_actor(self):
        self.run_source([archive(), detail()])
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET actor_name='Hint'")
        result, get, cd2 = self.run_source([archive()], push=True)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result['pushed_count'], 0)
        cd2.add_offline_task.assert_not_called()
        from app.jobs import _history_transfer_eligible
        with db.get_db() as conn:
            self.assertEqual(_history_transfer_eligible(conn, 'Main'), [])

    def test_legacy_relation_cannot_queue_history_transfer(self):
        from app.jobs import _history_transfer_eligible
        with db.get_db() as conn:
            conn.execute('''INSERT INTO videos(id,code,title,detail_url,actor_name,magnet)
                VALUES(1,'tx001','Legacy',?,'Main',?)''', (URL, MAGNET))
            db.sync_video_actor_links(conn, 1, ['Main'])
            self.assertEqual(_history_transfer_eligible(conn, 'Main'), [])
        self.run_source([archive(), detail()])
        with db.get_db() as conn:
            self.assertEqual(_history_transfer_eligible(conn, 'Main'), ['tx001'])

    def test_verified_reparse_prunes_stale_polluted_video_actors(self):
        with db.get_db() as conn:
            conn.execute('''INSERT INTO videos(id,code,title,detail_url,actor_name,magnet)
                VALUES(1,'tx001','Legacy',?,'Main',?)''', (URL, MAGNET))
            db.sync_video_actor_links(conn, 1, ['Main', 'PollutedA', 'PollutedB'], primary_actor='Main')
            self.assertEqual(conn.execute('SELECT count(*) FROM video_actors WHERE video_id=1').fetchone()[0], 3)
        self.run_source([archive(), detail()])
        with db.get_db() as conn:
            names = [r[0] for r in conn.execute(
                'SELECT a.name FROM video_actors va JOIN actors a ON a.id=va.actor_id WHERE va.video_id=1'
            ).fetchall()]
        self.assertEqual(names, ['Main'])

    def test_parse_detail_rejects_excessive_actor_tags_and_strips_site_title_suffix(self):
        from app.source_parser import SourceParseError, parse_detail

        many_tags = ''.join(f'<a href="{BASE}/video/tag/a{i}/">Actor{i}</a>' for i in range(15))
        bad_html = f'''<html><head><link rel="canonical" href="{URL}"/></head><body>
            <article class="entry"><div class="entry-header"><h1>Title</h1>
            <div class="entry-meta">{many_tags}</div></div>
            <div class="entry-content"><p>{MAGNET}</p></div></article></body></html>'''
        with self.assertRaises(SourceParseError) as ctx:
            parse_detail(bad_html, requested_url=URL, final_url=URL, base_url=BASE)
        self.assertEqual(ctx.exception.reason, 'excessive_actor_tags')

        og_html = f'''<html><head><link rel="canonical" href="{URL}"/>
            <meta property="og:title" content="干净标题 – 麻豆区"/></head><body>
            <article class="entry"><div class="entry-header">
            <div class="entry-meta"><a href="{BASE}/video/tag/main/">Main</a></div></div>
            <div class="entry-content"><p>{MAGNET}</p></div></article></body></html>'''
        parsed = parse_detail(og_html, requested_url=URL, final_url=URL, base_url=BASE)
        self.assertEqual(parsed['title'], '干净标题')


if __name__ == '__main__':
    unittest.main()
