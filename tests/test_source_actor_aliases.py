"""A source tag rename must retain historical names and exact source ownership."""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app import actor_identity as identity
from app import database as db
from app.scraper import MadouScraper


class SourceActorAliasTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'source-alias.db')
        db.init_db()
        db.set_setting('request_delay', '0')
        with db.get_db() as conn:
            for actor_id, name, wp_id in ((1, '主名称', 101), (2, '原来源名', 102), (3, '其他演员', 103)):
                conn.execute('''INSERT INTO actors(id,name,tag_url,wordpress_tag_id,is_subscribed,
                    subscription_start_date,history_next_page,history_complete,last_synced_at)
                    VALUES(?,?,?,?,1,'all',7,1,'source-progress')''',
                    (actor_id, name, f'https://madouqu.com/video/tag/{wp_id}/', wp_id))
            conn.execute('''INSERT INTO videos(id,code,title,detail_url,actor_name)
                VALUES(1,'legacy','来源影片','https://madouqu.com/video/legacy/','原来源名')''')
            plan = identity.identity_preview(conn, 2, 1)
            identity.merge_identity(conn, 2, 1, plan['review_revision'])

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def refresh(self, name='新来源名', wp_id=102, source='wordpress_rest'):
        scraper = MadouScraper()
        payload = {'source': source, 'pages': 1, 'tags': [{'name': name,
            'wordpress_tag_id': wp_id, 'tag_url': 'https://madouqu.com/video/tag/current/',
            'count': 2, 'tag_slug': 'current'}]}
        with patch.object(scraper, '_fetch_actor_tags_rest', return_value=payload), \
             patch.object(scraper, '_fetch_actor_tags_html', return_value={'tags': []}):
            return scraper.fetch_all_actors()

    def test_wordpress_rename_keeps_history_legacy_video_and_source_progress(self):
        with db.get_db() as conn:
            before_revision = identity.describe_actor(conn, 1)['identity_revision']
            self.assertEqual(identity.group_video_ids(conn, 1), [1])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM video_actors').fetchone()[0], 0)
        self.refresh()
        with db.get_db() as conn:
            source = identity.resolve_source_actor(conn, name='原来源名')
            person = identity.resolve_actor(conn, name='原来源名')
            self.assertEqual(source['id'], 2)
            self.assertEqual(source['name'], '新来源名')
            self.assertEqual(person['id'], 1)
            self.assertEqual(identity.source_actor_names(conn, 2), ['新来源名', '原来源名'])
            self.assertEqual(identity.group_video_ids(conn, 1), [1])
            self.assertEqual(conn.execute('SELECT actor_name FROM videos WHERE id=1').fetchone()[0], '原来源名')
            self.assertEqual(tuple(conn.execute('SELECT video_id,actor_id,is_primary FROM video_actors').fetchone()), (1, 2, 1))
            description = identity.describe_actor(conn, 1)
            self.assertEqual(description['aliases'], ['新来源名', '原来源名'])
            self.assertEqual(description['identity_sources'][1]['source_aliases'], ['原来源名'])
            self.assertNotEqual(description['identity_revision'], before_revision)
            self.assertEqual(source['history_next_page'], 7)
            self.assertEqual(source['history_complete'], 1)
            self.assertEqual(source['last_synced_at'], 'source-progress')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM actors').fetchone()[0], 3)

    def test_old_name_relation_sync_uses_original_source_and_does_not_split_identity(self):
        self.refresh()
        with db.get_db() as conn:
            conn.execute('''INSERT INTO videos(id,code,title,detail_url,actor_name)
                VALUES(2,'later','后续影片','https://madouqu.com/video/later/','原来源名')''')
            result = db.sync_video_actor_links(conn, 2, ['原来源名'], primary_actor='原来源名')
            self.assertEqual(result, ['原来源名'])
            self.assertEqual(tuple(conn.execute('SELECT actor_id,is_primary FROM video_actors WHERE video_id=2').fetchone()), (2, 1))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM actors').fetchone()[0], 3)
            self.assertEqual(identity.group_video_ids(conn, 1), [1, 2])

    def test_queued_old_name_scan_uses_current_source_tag_and_preserves_group(self):
        self.refresh()
        scraper = MadouScraper()
        archive = '<html><head><link rel="canonical" href="https://madouqu.com/video/tag/current/"></head><body class="archive tag tag-102"><main class="listing-main"><div class="no-results">当前艺人暂无作品</div></main></body></html>'
        with patch.object(scraper, '_get', return_value=archive) as fetch:
            result = scraper.fetch_actor_videos('原来源名', max_pages=1, auto_push=False)
        self.assertEqual(fetch.call_args_list[0].args[0], 'https://madouqu.com/video/tag/current/')
        self.assertEqual(result['actor_name'], '新来源名')
        self.assertTrue(result['success'])
        with db.get_db() as conn:
            self.assertEqual(identity.resolve_actor(conn, name='原来源名')['id'], 1)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM actors').fetchone()[0], 3)

    def test_repeat_rename_and_historical_html_refresh_do_not_create_an_actor(self):
        self.refresh()
        self.refresh('再次改名')
        # No stable id in a fallback/old source page: historical name still locates source 2.
        self.refresh('原来源名', wp_id=None)
        with db.get_db() as conn:
            source = identity.resolve_source_actor(conn, name='再次改名')
            self.assertEqual(source['id'], 2)
            self.assertEqual(source['name'], '原来源名')
            self.assertEqual(set(identity.source_actor_names(conn, 2)), {'原来源名', '新来源名', '再次改名'})
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM actors').fetchone()[0], 3)
            self.assertEqual(identity.group_video_ids(conn, 1), [1])

    def test_current_or_historical_name_collision_never_steals_other_actor(self):
        self.refresh()
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET name='其他新名' WHERE id=3")
        self.refresh('其他演员')  # Historical name owned by source 3.
        with db.get_db() as conn:
            self.assertEqual(identity.resolve_source_actor(conn, actor_id=2)['name'], '新来源名')
            self.assertEqual(identity.resolve_source_actor(conn, name='其他演员')['id'], 3)
            self.assertEqual(identity.resolve_actor(conn, name='其他演员')['id'], 3)
            self.assertEqual(identity.group_video_ids(conn, 1), [1])
        # A brand new WordPress id reusing a historical name is not auto-attributed.
        self.refresh('原来源名', wp_id=999)
        with db.get_db() as conn:
            self.assertEqual(identity.resolve_source_actor(conn, name='原来源名')['wordpress_tag_id'], 102)
            self.assertIsNone(conn.execute('SELECT id FROM actors WHERE wordpress_tag_id=999').fetchone())

    def test_schema_rejects_cross_actor_alias_or_name_takeover(self):
        self.refresh()
        with db.get_db() as conn:
            for statement in (
                "INSERT INTO actor_source_aliases(name,actor_id,created_at) VALUES('其他演员',2,'now')",
                "UPDATE actor_source_aliases SET actor_id=3 WHERE name='原来源名'",
                "UPDATE actor_source_aliases SET name='不应覆盖原名' WHERE name='原来源名'",
                "UPDATE actors SET name='原来源名' WHERE id=3",
                "INSERT INTO actors(id,name,tag_url) VALUES(9,'原来源名','url')",
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)
            with self.assertRaises(ValueError):
                identity.remember_source_name(conn, 2, '其他演员')
            self.assertEqual(identity.resolve_source_actor(conn, name='原来源名')['id'], 2)

    def test_alias_change_invalidates_merge_preview_and_detach_keeps_source_names(self):
        with db.get_db() as conn:
            plan = identity.identity_preview(conn, 1, 3)
            identity.remember_source_name(conn, 2, '历史来源名')
            with self.assertRaises(ValueError):
                identity.merge_identity(conn, 1, 3, plan['review_revision'])
            current = identity.describe_actor(conn, 1)
            identity.detach_identity(conn, 2, current['identity_revision'])
            self.assertEqual(identity.resolve_actor(conn, name='历史来源名')['id'], 2)
            self.assertEqual(identity.group_video_ids(conn, 2), [1])

    def test_migration_backfills_legacy_alias_relations_idempotently(self):
        self.refresh()
        with db.get_db() as conn:
            conn.execute('DELETE FROM video_actors')
            self.assertEqual(identity.group_video_ids(conn, 1), [1])
        db.init_db()
        db.init_db()
        with db.get_db() as conn:
            self.assertEqual([tuple(row) for row in conn.execute('SELECT video_id,actor_id FROM video_actors')], [(1, 2)])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM actor_source_aliases').fetchone()[0], 1)

    def test_sql_source_match_includes_history_and_rejects_untrusted_alias(self):
        self.refresh()
        with db.get_db() as conn:
            sql = identity.source_name_matches_sql('v', 'a')
            rows = conn.execute(f'SELECT a.id FROM actors a JOIN videos v ON {sql} WHERE v.id=1').fetchall()
            self.assertEqual([row[0] for row in rows], [2])
        with self.assertRaises(ValueError):
            identity.source_name_matches_sql('v;DROP TABLE videos', 'a')

    def test_source_history_status_uses_current_and_old_names_beyond_latest_twenty_jobs(self):
        self.refresh()
        with db.get_db() as conn:
            before = identity.describe_actor(conn, 1)['identity_revision']
            def job(kind, name, status, result=None):
                conn.execute('''INSERT INTO background_jobs(job_type,payload,status,dedupe_key,result,created_at,updated_at)
                    VALUES(?,'{}',?,?,?,?,?)''',
                    (kind,status,f'{kind}:{name}',result,'before','before'))
            job('backfill_actor','原来源名','failed','{"source":"old","partial":true}')
            job('backfill_actor','新来源名','success','{"source":"current","complete":true}')
            job('reconcile_actor','新来源名','success')
            job('reconcile_actor','原来源名','failed')
            job('backfill_actor','主名称','failed','{"source":"root"}')
            job('reconcile_actor','主名称','queued')
            for index in range(25):
                job('backfill_actor',f'无关来源{index}','success','{"unrelated":true}')
            description = identity.describe_actor(conn, 1)
            sources = {source['id']:source for source in description['identity_sources']}
            self.assertEqual(sources[1]['history_status'], 'failed')
            self.assertEqual(sources[1]['history_result'], '{"source":"root"}')
            self.assertEqual(sources[1]['reconcile_status'], 'queued')
            self.assertEqual(sources[2]['history_status'], 'success')
            self.assertEqual(sources[2]['history_result'], '{"source":"current","complete":true}')
            self.assertEqual(sources[2]['reconcile_status'], 'failed')
            self.assertEqual(description['identity_revision'], before)


if __name__ == '__main__':
    unittest.main()
