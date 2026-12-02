"""Identity reads aggregate ownership without rewriting source attribution."""
import os
import tempfile
import unittest

from app import database as db
from app.actor_catalog import decorate_actor_catalog, recent_subscribed_videos
from app.subscription_scope import subscription_expected_sql
from app.workbench import list_workbench, workbench_detail


class ActorIdentityViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'identity-views.db')
        db.init_db()
        with db.get_db() as conn:
            for actor_id, name, subscribed, start, root in [
                (1, '梓怡', 0, None, None),
                (2, '梓怡学妹', 1, '2026-09-01', 1),
                (3, '配角', 1, 'all', None),
                (4, '旧艺名', 0, None, 1),
            ]:
                conn.execute('''INSERT INTO actors
                    (id,name,tag_url,is_subscribed,subscription_start_date,canonical_actor_id)
                    VALUES(?,?,?,?,?,?)''',
                    (actor_id, name, 'https://example.test/tag/' + str(actor_id), subscribed, start, root))
            for video_id, code, source_name, date, links, status, emby in [
                (1, 'root-work', '梓怡', '2026-09-21', (1,), 'success', 1),
                (2, 'alias-work', '梓怡学妹', '2026-09-22', (2,), 'pending', 0),
                (3, 'shared-work', '梓怡', '2026-09-23', (1, 2, 3), 'success', 0),
                (4, 'old-work', '梓怡学妹', '2026-08-01', (2, 3), 'pending', 0),
                (5, 'undated-work', '梓怡学妹', None, (2,), 'pending', 0),
                (6, 'legacy-work', '梓怡学妹', '2026-09-24', (), 'pending', 0),
                (7, 'outsider-work', '配角', '2026-10-01', (3,), 'pending', 0),
            ]:
                conn.execute('''INSERT INTO videos
                    (id,code,title,detail_url,actor_name,publish_time,cover_url,download_status,in_emby)
                    VALUES(?,?,?,?,?,?,?,?,?)''',
                    (video_id, code, '测试作品', 'https://example.test/video/' + code,
                     source_name, date, 'cover-' + code, status, emby))
                for actor_id in links:
                    conn.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(?,?,?)',
                                 (video_id, actor_id, int(actor_id == links[0])))

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def listing(self, **kwargs):
        return list_workbench(**dict(dict(scope='all', stage='all', q='', actor='', page=1,
                                          limit=100, sort_by='priority', reminder=''), **kwargs))

    def test_catalog_alias_and_root_share_deduplicated_totals_and_latest_work(self):
        with db.get_db() as conn:
            rows = decorate_actor_catalog(conn, [{'id': 1, 'name': '梓怡'}, {'id': 2, 'name': '梓怡学妹'}])
        for row in rows:
            self.assertEqual((row['library_video_count'], row['submitted_video_count'], row['emby_video_count']),
                             (6, 2, 1))
            self.assertEqual(row['latest_video_code'], 'legacy-work')
            self.assertEqual(row['cover_url'], 'cover-legacy-work')

    def test_catalog_uses_the_latest_source_job_without_resetting_source_history(self):
        with db.get_db() as conn:
            for name, status in [('梓怡', 'success'), ('梓怡学妹', 'running')]:
                conn.execute('''INSERT INTO background_jobs(job_type,payload,status,dedupe_key,
                    result,created_at,updated_at) VALUES('backfill_actor','{}',?,?,?,'2026-10-20','2026-10-20')''',
                    (status, 'backfill_actor:' + name, '{"source":"' + name + '"}'))
            before = conn.total_changes
            row = decorate_actor_catalog(conn, [{'id': 1, 'name': '梓怡'}])[0]
            self.assertEqual(conn.total_changes, before)
            self.assertEqual(row['history_status'], 'running')
            self.assertIn('梓怡学妹', row['history_result'])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 2)

    def test_recent_feed_uses_root_names_once_for_each_work(self):
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET is_subscribed=1 WHERE id=1")
            rows = recent_subscribed_videos(conn, limit=20)
        self.assertEqual(len(rows), 7)
        self.assertEqual(len({row['code'] for row in rows}), 7)
        shared = next(row for row in rows if row['code'] == 'shared-work')
        self.assertEqual(set(shared['followed_actor_names'].split(' · ')), {'梓怡', '配角'})
        alias = next(row for row in rows if row['code'] == 'alias-work')
        self.assertEqual(alias['followed_actor_names'], '梓怡')
        self.assertEqual(rows[0]['code'], 'outsider-work')

    def test_scope_alias_subscription_covers_root_works_but_keeps_own_dates(self):
        with db.get_db() as conn:
            predicate = subscription_expected_sql('v', selected_actor=True)
            root = {row[0] for row in conn.execute('SELECT v.code FROM videos v WHERE ' + predicate, ('梓怡',))}
            alias = {row[0] for row in conn.execute('SELECT v.code FROM videos v WHERE ' + predicate, ('梓怡学妹',))}
            other = {row[0] for row in conn.execute('SELECT v.code FROM videos v WHERE ' + predicate, ('配角',))}
        self.assertEqual(root, alias)
        self.assertEqual(root, {'root-work', 'alias-work', 'shared-work', 'undated-work', 'legacy-work'})
        self.assertEqual(other, {'shared-work', 'old-work', 'outsider-work'})

    def test_scope_unknown_actor_and_collection_are_not_expected(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET media_type='collection' WHERE code='alias-work'")
            predicate = subscription_expected_sql('v', selected_actor=True)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM videos v WHERE ' + predicate, ('不存在',)).fetchone()[0], 0)
            codes = {row[0] for row in conn.execute('SELECT v.code FROM videos v WHERE ' + predicate, ('梓怡',))}
        self.assertNotIn('alias-work', codes)

    def test_workbench_root_and_each_alias_filter_find_the_whole_identity(self):
        expected = {'root-work', 'alias-work', 'shared-work', 'old-work', 'undated-work', 'legacy-work'}
        for actor in ('梓怡', '梓怡学妹', '旧艺名'):
            self.assertEqual({row['code'] for row in self.listing(actor=actor)['items']}, expected)

    def test_workbench_alias_search_includes_root_attributed_works(self):
        rows = self.listing(q='学妹')['items']
        self.assertEqual({row['code'] for row in rows},
                         {'root-work', 'alias-work', 'shared-work', 'old-work', 'undated-work', 'legacy-work'})
        self.assertEqual(self.listing(q='%')['total'], 0)

    def test_workbench_actor_subscription_does_not_borrow_costar_window(self):
        root = self.listing(scope='subscription', actor='梓怡')
        alias = self.listing(scope='subscription', actor='梓怡学妹')
        expected = {'root-work', 'alias-work', 'shared-work', 'undated-work', 'legacy-work'}
        self.assertEqual({row['code'] for row in root['items']}, expected)
        self.assertEqual({row['code'] for row in alias['items']}, expected)
        self.assertIn('old-work', {row['code'] for row in self.listing(scope='subscription')['items']})

    def test_subscription_current_and_historical_source_names_work_without_relation_rows(self):
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET name='梓怡新标签' WHERE id=2")
            conn.execute('''INSERT INTO videos(id,code,title,detail_url,actor_name,publish_time)
                VALUES(8,'historical-old-work','历史来源旧作','https://example.test/old',
                       '梓怡学妹','2026-08-01')''')
            # A co-star's broader subscription cannot widen this person's window.
            conn.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(8,3,0)')
            predicate = subscription_expected_sql('v', selected_actor=True)
            for name in ('梓怡', '梓怡新标签', '梓怡学妹'):
                with self.subTest(name=name):
                    codes = {row[0] for row in conn.execute(
                        'SELECT v.code FROM videos v WHERE ' + predicate, (name,))}
                    self.assertIn('legacy-work', codes)
                    self.assertNotIn('historical-old-work', codes)
            other = {row[0] for row in conn.execute(
                'SELECT v.code FROM videos v WHERE ' + predicate, ('配角',))}
            self.assertIn('historical-old-work', other)
        for name in ('梓怡', '梓怡新标签', '梓怡学妹'):
            codes = {row['code'] for row in self.listing(scope='subscription', actor=name)['items']}
            self.assertIn('legacy-work', codes)
            self.assertNotIn('historical-old-work', codes)

    def test_detach_keeps_relation_free_history_with_exact_source_and_own_window(self):
        from app.actor_identity import describe_actor, detach_identity
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET name='梓怡新标签' WHERE id=2")
            group = describe_actor(conn, 1)
            detach_identity(conn, 2, group['identity_revision'])
            predicate = subscription_expected_sql('v', selected_actor=True)
            root = {row[0] for row in conn.execute(
                'SELECT v.code FROM videos v WHERE ' + predicate, ('梓怡',))}
            source = {row[0] for row in conn.execute(
                'SELECT v.code FROM videos v WHERE ' + predicate, ('梓怡学妹',))}
            renamed = {row[0] for row in conn.execute(
                'SELECT v.code FROM videos v WHERE ' + predicate, ('梓怡新标签',))}
            self.assertEqual(root, set())
            self.assertEqual(source, renamed)
            self.assertEqual(source, {'alias-work', 'shared-work', 'undated-work', 'legacy-work'})

    def test_workbench_dropdown_deduplicates_root_even_when_only_alias_is_followed(self):
        self.assertEqual(self.listing(scope='subscription')['actors'], [{'name': '梓怡'}, {'name': '配角'}])
        self.assertEqual(self.listing(scope='all')['actors'], [{'name': '梓怡'}, {'name': '配角'}])

    def test_workbench_list_and_detail_show_root_but_preserve_actual_source_names(self):
        alias = next(row for row in self.listing()['items'] if row['code'] == 'alias-work')
        self.assertEqual(alias['actor_name'], '梓怡')
        self.assertEqual(alias['source_actor_name'], '梓怡学妹')
        self.assertEqual(alias['source_actor_names'], ['梓怡学妹'])
        detail = workbench_detail('shared-work')
        self.assertEqual([actor['name'] for actor in detail['actors']], ['梓怡', '配角'])
        actor = detail['actors'][0]
        self.assertEqual(actor['source_actor_names'], ['梓怡', '梓怡学妹'])
        self.assertEqual([source['id'] for source in actor['source_actors']], [1, 2])
        self.assertEqual(detail['video']['actor_names'], ['梓怡', '配角'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT actor_name FROM videos WHERE code='alias-work'").fetchone()[0], '梓怡学妹')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM video_actors WHERE video_id=3').fetchone()[0], 3)


if __name__ == '__main__':
    unittest.main()
