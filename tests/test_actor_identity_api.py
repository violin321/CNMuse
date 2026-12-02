"""Person grouping changes discovery views, never source attribution or media."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import database as db
from app.api import app
from app.scraper import MadouScraper
from tests.source_fixtures import seed_cache


class ActorIdentityApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'identity-api.db')
        db.init_db()
        with db.get_db() as conn:
            for actor_id,name,sub,start in [(1,'梓怡',1,'2026-09-01'),(2,'梓怡学妹',0,None),(3,'合演者',1,'all')]:
                conn.execute('''INSERT INTO actors(id,name,tag_url,video_count,is_subscribed,
                    subscription_start_date,last_synced_at,wordpress_tag_id)
                    VALUES(?,?,?,?,?,?,?,?)''',(actor_id,name,f'https://example.test/tag/{actor_id}',9,sub,start,'2026-10-01',actor_id))
            for video_id,actor_id in [(1,1),(2,2),(3,1),(4,3)]:
                name = {1:'梓怡',2:'梓怡学妹',3:'合演者'}[actor_id]
                conn.execute('''INSERT INTO videos(id,code,title,detail_url,actor_name,publish_time,magnet)
                    VALUES(?,?,?,?,?,?,?)''',(video_id,f'tx{video_id}',f'中性作品{video_id}',f'https://example.test/video/{video_id}',name,'2026-09-03','magnet:?xt=urn:btih:'+'a'*40))
                conn.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(?,?,1)',(video_id,actor_id))
            conn.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(3,2,0)')
        self.auth = patch('app.api.authorize_control',return_value=None)
        self.auth.start()
        self.notify = patch('app.api.Notifier.send_subscription_changed')
        self.notify.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.notify.stop()
        self.auth.stop()
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def snapshot(self,table):
        with db.get_db() as conn:
            return [dict(row) for row in conn.execute('SELECT * FROM '+table+' ORDER BY rowid')]

    def merge(self):
        response = self.client.post('/api/actors/2/identity/preview',json={'target_actor_id':1})
        self.assertEqual(response.status_code,200,response.text)
        preview = response.json()['preview']
        result = self.client.post('/api/actors/2/identity/merge',json={
            'target_actor_id':1,'review_revision':preview['review_revision']})
        self.assertEqual(result.status_code,200,result.text)
        return result.json()['actor']

    def test_preview_and_merge_preserve_sources_and_deduplicate_views(self):
        videos,links,tasks = (self.snapshot(t) for t in ('videos','video_actors','background_jobs'))
        preview = self.client.post('/api/actors/2/identity/preview',json={'target_actor_id':1}).json()['preview']
        self.assertEqual((preview['source_video_count'],preview['target_video_count'],preview['overlap_video_count'],preview['merged_video_count']),(2,2,1,3))
        self.assertEqual(len(self.snapshot('actor_identity_events')),0)
        actor = self.merge()
        self.assertEqual((actor['name'],actor['aliases'],actor['source_count']),('梓怡',['梓怡学妹'],2))
        self.assertEqual(videos,self.snapshot('videos'))
        self.assertEqual(links,self.snapshot('video_actors'))
        self.assertEqual(tasks,self.snapshot('background_jobs'))
        for query in ('梓怡','梓怡学妹'):
            directory = self.client.get('/api/actors',params={'q':query}).json()
            self.assertEqual(directory['total'],1)
            self.assertEqual(directory['actors'][0]['name'],'梓怡')
            self.assertEqual(directory['actors'][0]['library_video_count'],3)
            for parameter in ('actor','q'):
                response = self.client.get('/api/videos',params={parameter:query})
                self.assertEqual(response.status_code,200,response.text)
                self.assertEqual({v['code'] for v in response.json()['videos']},{'tx1','tx2','tx3'})
        listing = self.client.get('/api/videos/actors').json()['actors']
        self.assertEqual(next(a['count'] for a in listing if a['actor_name']=='梓怡'),3)
        self.assertNotIn('梓怡学妹',[a['actor_name'] for a in listing])
        raw = self.client.get('/api/actors',params={'q':'学妹','include_aliases':True}).json()['actors'][0]
        self.assertEqual((raw['id'],raw['canonical_actor_id'],raw['canonical_name']),(2,1,'梓怡'))
        video = self.client.get('/api/videos',params={'q':'tx2'}).json()['videos'][0]
        self.assertEqual((video['actor_name'],video['source_actor_name'],video['actor_names']),('梓怡','梓怡学妹',['梓怡']))

    def test_alias_profile_and_unlink_use_current_revision_and_keep_current_policy(self):
        self.merge()
        profile = self.client.get('/api/actors/2/profile',params={'scope':'all'}).json()
        self.assertEqual((profile['actor']['id'],profile['summary']['library_total']),(1,3))
        stale = self.client.post('/api/actors/2/identity/detach',json={'review_revision':'0'*64})
        self.assertEqual(stale.status_code,409)
        identity = self.client.get('/api/actors/1/identity').json()['actor']
        removed = self.client.post('/api/actors/2/identity/detach',json={'review_revision':identity['identity_revision']})
        self.assertEqual(removed.status_code,200,removed.text)
        self.assertEqual(removed.json()['actor']['source_count'],1)
        after = {row['id']:row for row in self.snapshot('actors')}
        self.assertIsNone(after[2]['canonical_actor_id'])
        self.assertEqual((after[2]['is_subscribed'],after[2]['subscription_start_date']),(1,'2026-09-01'))
        self.assertEqual(self.client.get('/api/actors',params={'q':'梓怡'}).json()['total'],2)
        self.assertEqual(len(self.snapshot('videos')),4)
        self.assertEqual(self.snapshot('background_jobs'),[])

    def test_subscribe_from_alias_and_manual_sync_cover_every_source(self):
        self.merge()
        response = self.client.post('/api/actors/梓怡学妹/subscribe',json={
            'subscribed':True,'start_date':'all','backfill_history':False})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual((response.json()['name'],response.json()['source_count']),('梓怡',2))
        actors = self.snapshot('actors')[:2]
        self.assertEqual({(r['is_subscribed'],r['subscription_start_date']) for r in actors},{(1,'all')})
        jobs = self.snapshot('background_jobs')
        self.assertEqual({json.loads(r['payload'])['name'] for r in jobs},{'梓怡','梓怡学妹'})
        with db.get_db() as conn:
            conn.execute('DELETE FROM background_jobs')
        result = self.client.post('/api/actors/梓怡学妹/sync')
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(len(result.json()['jobs']),2)
        self.assertEqual({j['name'] for j in result.json()['jobs']},{'梓怡','梓怡学妹'})
        self.assertEqual({json.loads(r['payload'])['name'] for r in self.snapshot('background_jobs')},{'梓怡','梓怡学妹'})
        self.client.post('/api/actors/梓怡/subscribe',json={'subscribed':False})
        self.assertEqual({r['is_subscribed'] for r in self.snapshot('actors')[:2]},{0})

    def test_fanout_failure_rolls_back_subscription_and_all_jobs(self):
        self.merge()
        before = self.snapshot('actors')
        original = db.enqueue_background_job
        calls = [0]
        def enqueue(*args,**kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError('second source queue failure')
            return original(*args,**kwargs)
        with patch('app.api.enqueue_background_job',side_effect=enqueue),self.assertRaises(RuntimeError):
            self.client.post('/api/actors/梓怡/subscribe',json={'subscribed':True,'start_date':'all','backfill_history':False})
        self.assertEqual(before,self.snapshot('actors'))
        self.assertEqual(self.snapshot('background_jobs'),[])

    def test_stale_preview_and_group_deletion_fail_without_partial_changes(self):
        preview = self.client.post('/api/actors/2/identity/preview',json={'target_actor_id':1}).json()['preview']
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET subscription_start_date='all' WHERE id=1")
        result = self.client.post('/api/actors/2/identity/merge',json={'target_actor_id':1,'review_revision':preview['review_revision']})
        self.assertEqual(result.status_code,409)
        self.assertEqual(self.snapshot('actor_identity_events'),[])
        self.merge()
        before = self.snapshot('videos'),self.snapshot('video_actors'),self.snapshot('actors')
        for url in ('/api/actors/梓怡','/api/actors/梓怡学妹','/api/videos/by-actor/梓怡'):
            result = self.client.delete(url)
            self.assertEqual(result.status_code,409,result.text)
        self.assertEqual(before,(self.snapshot('videos'),self.snapshot('video_actors'),self.snapshot('actors')))

    def test_external_match_scope_uses_group_but_keeps_external_sources(self):
        self.merge()
        from app.xchina_service import _match_context
        with db.get_db() as conn:
            actor = conn.execute('SELECT * FROM actors WHERE id=1').fetchone()
            index,_ = _match_context(conn,actor)
        self.assertEqual(set(index.videos),{1,2,3})
        self.assertIn('梓怡学妹',index.aliases)
        self.assertEqual(self.snapshot('actor_external_profiles'),[])

    def test_historical_source_name_remains_searchable_after_rename(self):
        self.merge()
        # Same source identity, renamed by a later taxonomy read.
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET name='梓怡新标签' WHERE id=2")
        for query in ('梓怡学妹','梓怡新标签'):
            result = self.client.get('/api/actors',params={'q':query}).json()
            self.assertEqual(result['total'],1)
            self.assertEqual(result['actors'][0]['name'],'梓怡')
            for parameter in ('actor','q'):
                rows = self.client.get('/api/videos',params={parameter:query}).json()['videos']
                self.assertEqual({v['code'] for v in rows},{'tx1','tx2','tx3'})
            rows = self.client.get('/api/workbench',params={'scope':'all','stage':'all','actor':query}).json()['items']
            self.assertEqual({v['code'] for v in rows},{'tx1','tx2','tx3'})
            renamed = next(v for v in rows if v['code']=='tx2')
            self.assertEqual((renamed['actor_name'],renamed['source_actor_name']),('梓怡','梓怡学妹'))
            subscription_rows = self.client.get('/api/workbench',params={'scope':'subscription','stage':'all','actor':query}).json()['items']
            self.assertEqual({v['code'] for v in subscription_rows},{'tx1','tx2','tx3'})
        raw = self.client.get('/api/actors',params={'q':'学妹','include_aliases':True}).json()['actors']
        self.assertEqual((len(raw),raw[0]['id'],raw[0]['canonical_actor_id']),(1,2,1))
        with db.get_db() as conn:
            db.sync_video_actor_links(conn,2,['梓怡学妹'],primary_actor='梓怡学妹')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM actors').fetchone()[0],3)
        profile = self.client.get('/api/actors/2/profile',params={'scope':'all'}).json()
        self.assertEqual(profile['summary']['library_total'],3)
        self.assertIn('梓怡学妹',profile['actor']['aliases'])
        detail = self.client.get('/api/workbench/tx2').json()['video']
        self.assertEqual((detail['actor_name'],detail['source_actor_name']),('梓怡','梓怡学妹'))
        self.assertEqual(self.snapshot('background_jobs'),[])

    def test_historical_queue_eligibility_stays_with_renamed_source_not_other_aliases(self):
        self.merge()
        with db.get_db() as conn:
            db.set_setting('base_url', 'https://example.test')
            for actor in conn.execute('SELECT id FROM actors').fetchall():
                conn.execute('UPDATE actors SET tag_url=? WHERE id=?',
                             (f'https://example.test/video/tag/{actor["id"]}/', actor['id']))
            for video_id, actors in [(2, [('梓怡学妹','https://example.test/video/tag/2/')]),
                                     (3, [('梓怡','https://example.test/video/tag/1/'), ('梓怡学妹','https://example.test/video/tag/2/')])]:
                conn.execute('UPDATE videos SET detail_url=? WHERE id=?',
                             (f'https://example.test/video/tx{video_id}/', video_id))
                seed_cache(conn, video_id, actors)
            conn.execute("UPDATE actors SET name='梓怡新标签',history_complete=1 WHERE id=2")
            from app.jobs import _history_transfer_eligible
            eligible = _history_transfer_eligible(conn,'梓怡学妹')
            self.assertEqual(eligible, ['tx3'])  # Its primary source remains unchanged.
            conn.execute("UPDATE videos SET actor_name='梓怡新标签' WHERE id=2")
            eligible = _history_transfer_eligible(conn,'梓怡学妹')
        self.assertEqual(set(eligible), {'tx2', 'tx3'})

    def test_source_taxonomy_refresh_preserves_identity_and_per_source_progress(self):
        self.merge()
        tags = {'success':True,'complete':True,'source':'wordpress_rest','pages':1,'tags':[
            {'name':'梓怡','tag_url':'https://example.test/tag/1','count':12,'wordpress_tag_id':1},
            {'name':'梓怡学妹','tag_url':'https://example.test/tag/2','count':16,'wordpress_tag_id':2}],
            'featured_names':[]}
        with patch.object(MadouScraper,'_fetch_actor_tags_rest',return_value=tags),patch.object(MadouScraper,'_fetch_actor_tags_html',side_effect=RuntimeError('offline')):
            result = MadouScraper().fetch_all_actors()
        self.assertTrue(result['success'],result)
        sources = self.client.get('/api/actors/1/identity').json()['actor']['identity_sources']
        self.assertEqual({s['name'] for s in sources},{'梓怡','梓怡学妹'})
        self.assertEqual({s['video_count'] for s in sources},{12,16})
        self.assertEqual({s['last_synced_at'] for s in sources},{'2026-10-01'})
        self.assertEqual(self.snapshot('background_jobs'),[])
