"""Page-scoped actor queries retain legacy/shared ownership without a full scan."""
import os
import tempfile
import unittest
from unittest.mock import patch

from app import database as db
from app.actor_catalog import decorate_actor_catalog
from app.api import list_actors, list_recent_subscribed_videos


class ActorCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'catalog.db')
        db.init_db()
        with db.get_db() as c:
            for id_, name, count in [(1,'甲',9),(2,'乙',8),(3,'丙',0)]:
                c.execute('INSERT INTO actors(id,name,tag_url,video_count) VALUES(?,?,?,?)',(id_,name,f'https://example.test/{id_}',count))
            for id_,primary,published,cover,status,emby in [
                (1,'甲','2026-08-01','older','success',1),
                (2,'甲','2026-09-01','latest','pending',0),
                (3,'乙','2026-09-01','tie-winner','success',0),
                (4,'甲','2026-09-02','',None,None),
                (5,'甲',None,'undated','pending',0),
            ]:
                c.execute('INSERT INTO videos(id,code,title,detail_url,actor_name,publish_time,cover_url,download_status,in_emby) VALUES(?,?,?,?,?,?,?,?,?)',
                          (id_,f'tx{id_}','中性测试标题',f'https://example.test/video/{id_}',primary,published,cover,status,emby))
            # primary + relation must not double count; secondary links count too.
            for vid,aid in [(1,1),(1,2),(3,1),(3,2)]:
                c.execute('INSERT INTO video_actors(video_id,actor_id) VALUES(?,?)',(vid,aid))
            for kind,status in [('backfill_actor','failed'),('backfill_actor','success'),('reconcile_actor','queued')]:
                c.execute('INSERT INTO background_jobs(job_type,payload,status,dedupe_key,result,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                          (kind,'{}',status,f'{kind}:甲','{"total":5}','2026-09-22','2026-09-22'))

    def tearDown(self):
        db.DB_PATH = self.old
        self.temp.cleanup()

    def directory(self, **kwargs):
        return list_actors(**(dict(q='',subscribed_only=False,segment='all',sort='count_desc',page=1,limit=30)|kwargs))

    def test_primary_and_shared_movies_count_once_with_latest_valid_cover(self):
        rows = {a['name']:a for a in self.directory()['actors']}
        a=rows['甲'];b=rows['乙'];empty=rows['丙']
        self.assertEqual((a['library_video_count'],a['submitted_video_count'],a['emby_video_count']),(5,2,1))
        self.assertEqual((b['library_video_count'],b['submitted_video_count'],b['emby_video_count']),(2,2,1))
        self.assertEqual(a['cover_url'],'tie-winner')
        self.assertEqual((empty['library_video_count'],empty['submitted_video_count'],empty['emby_video_count'],empty['cover_url']),(0,0,0,None))
        self.assertEqual((a['history_status'],a['history_result'],a['reconcile_status']),('success','{"total":5}','queued'))
        self.assertIsNone(b['history_status'])

    def test_filter_facets_and_pagination_are_preserved(self):
        with patch('app.actor_catalog.decorate_actor_catalog',wraps=decorate_actor_catalog) as decorate:
            page=self.directory(limit=1,page=2)
        self.assertEqual([a['name'] for a in page['actors']],['乙'])
        self.assertEqual(len(decorate.call_args.args[1]),1)
        self.assertEqual(page['total'],3)
        self.assertEqual(page['facets']['active'],2)
        self.assertEqual(self.directory(q='甲')['total'],1)
        self.assertEqual(self.directory(segment='empty')['actors'][0]['name'],'丙')
        self.assertEqual(self.directory(page=100)['actors'],[])
        self.assertEqual(self.directory(subscribed_only=True)['actors'],[])

    def test_summaries_ignore_thousands_of_unrelated_rows(self):
        with db.get_db() as c:
            c.executemany('INSERT INTO actors(id,name,tag_url,video_count) VALUES(?,?,?,1)',
                          [(i,f'额外艺人{i}',f'https://example.test/{i}') for i in range(10,2340)])
            c.executemany('INSERT INTO videos(code,title,detail_url,actor_name) VALUES(?,?,?,?)',
                          [(f'x{i}','测试',f'https://example.test/x{i}',f'额外艺人{i}') for i in range(10,1010)])
            instructions=[0]
            def tick():
                instructions[0]+=1000
                return int(instructions[0]>150000)
            c.set_progress_handler(tick,1000)
            rows=decorate_actor_catalog(c,[{'id':1,'name':'甲'},{'id':2,'name':'乙'}])
            c.set_progress_handler(None,0)
            self.assertEqual(rows[0]['library_video_count'],5)
            self.assertLess(instructions[0],150000)

    def test_historical_sources_and_jobs_stay_page_scoped_with_the_same_budget(self):
        with db.get_db() as c:
            # Both a renamed root and a renamed member keep compatibility-only
            # work and job records under the names used before the rename.
            c.execute("UPDATE actors SET name='甲的新名称' WHERE id=1")
            c.execute("INSERT INTO actors(id,name,tag_url,canonical_actor_id) VALUES(4,'甲的来源','https://example.test/4',1)")
            c.execute("UPDATE actors SET name='甲的来源新名' WHERE id=4")
            c.execute("INSERT INTO videos(code,title,detail_url,actor_name) VALUES('historical','测试','https://example.test/historical','甲的来源')")
            c.execute('''INSERT INTO background_jobs(job_type,payload,status,dedupe_key,result,created_at,updated_at)
                VALUES('backfill_actor','{}','failed','backfill_actor:甲的来源','{"historical":true}','before','before')''')
            c.execute('''INSERT INTO background_jobs(job_type,payload,status,dedupe_key,created_at,updated_at)
                VALUES('reconcile_actor','{}','success','reconcile_actor:甲的来源','before','before')''')
            c.executemany('INSERT INTO actors(id,name,tag_url,video_count) VALUES(?,?,?,1)',
                          [(i,f'额外艺人{i}',f'https://example.test/{i}') for i in range(10,2340)])
            c.executemany('INSERT INTO actor_source_aliases(name,actor_id,created_at) VALUES(?,?,?)',
                          [(f'额外旧名称{i}',i,'before') for i in range(10,2340)])
            c.executemany('INSERT INTO videos(code,title,detail_url,actor_name) VALUES(?,?,?,?)',
                          [(f'x{i}','测试',f'https://example.test/x{i}',f'额外旧名称{i}') for i in range(10,1010)])
            c.executemany('''INSERT INTO background_jobs(job_type,payload,status,dedupe_key,result,created_at,updated_at)
                VALUES('backfill_actor','{}','success',?,'{}','later','later')''',
                          [(f'backfill_actor:额外旧名称{i}',) for i in range(10,2340)])
            instructions=[0]
            def tick():
                instructions[0]+=1000
                return int(instructions[0]>150000)
            c.set_progress_handler(tick,1000)
            try:
                rows=decorate_actor_catalog(c,[{'id':1,'name':'甲的新名称'},{'id':4,'name':'甲的来源新名'}])
            finally:
                c.set_progress_handler(None,0)
            for row in rows:
                self.assertEqual(row['library_video_count'],6)
                self.assertEqual(row['history_status'],'failed')
                self.assertEqual(row['history_result'],'{"historical":true}')
                self.assertEqual(row['reconcile_status'],'success')
            self.assertLess(instructions[0],150000)

    def test_latest_work_uses_publication_not_stale_tag_teaser_or_cover(self):
        with db.get_db() as c:
            c.execute("UPDATE actors SET latest_video_title='旧摘要', latest_video_url='https://example.test/video/tx4844/' WHERE id=1")
            c.execute("INSERT INTO videos(code,title,detail_url,actor_name,publish_time,cover_url) VALUES(?,?,?,?,?,?)",
                      ('tx4938','最新测试作品','https://example.test/video/tx4938/','甲','2026-09-22T16:16:44+08:00',''))
            # Later insertion and lexically higher, but invalid publication dates
            # cannot displace a dated work.
            c.execute("INSERT INTO videos(code,title,detail_url,actor_name,publish_time) VALUES(?,?,?,?,?)",
                      ('tx9999','缺日期作品','https://example.test/video/tx9999/','甲','unknown'))
        actor = self.directory(q='甲')['actors'][0]
        self.assertEqual(actor['latest_video_code'], 'tx4938')
        self.assertEqual(actor['latest_video_title'], '最新测试作品')
        self.assertEqual(actor['latest_video_url'], 'https://example.test/video/tx4938/')
        self.assertEqual(actor['latest_video_publish_time'], '2026-09-22T16:16:44+08:00')
        self.assertEqual(actor['cover_url'], 'tie-winner')

    def test_latest_can_be_shared_and_source_teaser_is_fallback_only(self):
        with db.get_db() as c:
            c.execute("INSERT INTO video_actors(video_id,actor_id) VALUES(4,2)")
            c.execute("UPDATE actors SET latest_video_title='源站未收录作品', latest_video_url='https://example.test/source/' WHERE id=3")
        rows = {a['name']:a for a in self.directory()['actors']}
        self.assertEqual(rows['乙']['latest_video_code'], 'tx4')
        self.assertEqual(rows['乙']['latest_video_publish_time'], '2026-09-02')
        self.assertEqual(rows['丙']['latest_video_title'], '源站未收录作品')
        self.assertIsNone(rows['丙']['latest_video_publish_time'])
        self.assertIsNone(rows['丙']['latest_video_id'])

    def test_latest_and_recent_compare_timezone_dates_chronologically(self):
        with db.get_db() as c:
            c.execute("UPDATE actors SET is_subscribed=1 WHERE id=1")
            # Same calendar day; offset makes the lower ID the newer instant.
            c.execute("UPDATE videos SET publish_time='2026-09-22T10:00:00Z' WHERE id=1")
            c.execute("UPDATE videos SET publish_time='2026-09-22T16:00:00+08:00' WHERE id=4")
        self.assertEqual(self.directory(q='甲')['actors'][0]['latest_video_code'], 'tx1')
        self.assertEqual(list_recent_subscribed_videos(limit=3)['videos'][0]['code'], 'tx1')

    def test_recent_followed_works_are_deduplicated_and_ignore_sync_order(self):
        with db.get_db() as c:
            c.execute("UPDATE actors SET is_subscribed=1, last_synced_at='2026-09-01' WHERE id=1")
            c.execute("UPDATE actors SET is_subscribed=1, last_synced_at='2026-09-23' WHERE id=2")
            c.execute("INSERT INTO videos(code,title,detail_url,actor_name,publish_time) VALUES(?,?,?,?,?)",
                      ('unfollowed','未关注','https://example.test/unfollowed','丙','2026-09-24'))
        rows = list_recent_subscribed_videos(limit=3)['videos']
        self.assertEqual([r['code'] for r in rows], ['tx4','tx3','tx2'])
        self.assertEqual(set(rows[1]['followed_actor_names'].split(' · ')), {'甲','乙'})
        self.assertEqual(len(list_recent_subscribed_videos(limit=10)['videos']), 5)
        self.assertEqual(len(list_recent_subscribed_videos(limit=1)['videos']), 1)

    def test_recent_empty_and_unknown_dates_never_use_sync_dates(self):
        self.assertEqual(list_recent_subscribed_videos(limit=3)['videos'], [])
        with db.get_db() as c:
            c.execute("UPDATE actors SET is_subscribed=1, last_synced_at='2026-09-23' WHERE id=1")
        rows = list_recent_subscribed_videos(limit=10)['videos']
        self.assertEqual(rows[-1]['code'], 'tx5')
        self.assertIsNone(rows[-1]['publish_time'])

    def test_invalid_publication_is_reported_unknown_not_a_sync_timestamp(self):
        with db.get_db() as c:
            c.execute("UPDATE actors SET is_subscribed=1 WHERE id=1")
            c.execute("UPDATE videos SET publish_time='unknown'")
        actor = self.directory(q='甲')['actors'][0]
        self.assertIsNone(actor['latest_video_publish_time'])
        self.assertTrue(all(v['publish_time'] is None for v in list_recent_subscribed_videos(limit=10)['videos']))

    def test_actor_directory_supports_latest_video_and_local_count_sorts(self):
        with db.get_db() as c:
            c.execute("UPDATE actors SET video_count=100 WHERE name='丙'")
            c.execute("UPDATE actors SET video_count=20 WHERE name='甲'")
            c.execute("UPDATE actors SET video_count=10 WHERE name='乙'")
            c.execute(
                "INSERT INTO videos(code,title,detail_url,actor_name,publish_time) VALUES(?,?,?,?,?)",
                ('tx_newest', '最新作品', 'https://example.test/tx_newest', '乙', '2026-10-01'),
            )
            vid = c.execute("SELECT id FROM videos WHERE code='tx_newest'").fetchone()[0]
            aid = c.execute("SELECT id FROM actors WHERE name='乙'").fetchone()[0]
            c.execute("INSERT INTO video_actors(video_id, actor_id) VALUES(?, ?)", (vid, aid))
        by_count = [a['name'] for a in self.directory(sort='count_desc')['actors']]
        by_local = [a['name'] for a in self.directory(sort='local_count_desc')['actors']]
        by_latest = [a['name'] for a in self.directory(sort='latest_video_desc')['actors']]
        self.assertEqual(by_count[0], '丙')
        self.assertEqual(by_local[0], '甲')
        self.assertEqual(by_latest[0], '乙')
