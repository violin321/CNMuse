"""Workbench must expose every incomplete film without making remote calls."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app import database as db
from app.cd2_client import CD2Client
from app.workbench import list_workbench, router, workbench_detail


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        with db.get_db() as c:
            c.execute("INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date) VALUES(1,'甲','https://example.test/a',1,'2026-09-01')")
            c.execute("INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date) VALUES(2,'乙','https://example.test/b',1,'all')")
        self.add('missing', magnet='', date='2026-09-02')
        self.add('new', date='2026-09-03')
        self.add('old', date='2026-08-01')
        self.add('undated', date='')
        self.add('conflict', download='success', mdc='metadata_conflict', emby=1)
        self.add('complete', download='success', mdc='success', emby=1)
        self.add('land', download='success', mdc='pending')
        self.add('multi', download='success', mdc='collection_review')
        self.add('collection', kind='collection')
        self.add('unfollowed', linked=False)

    def tearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def add(self, code, magnet=None, date='2026-09-12', download='pending', mdc='none', emby=0, kind='movie', linked=True):
        with db.get_db() as c:
            cursor=c.execute('''INSERT INTO videos(code,title,detail_url,actor_name,publish_time,magnet,download_status,mdc_status,in_emby,media_type)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (code, '作品 '+code, 'https://example.test/video/'+code, '甲' if linked else '未关注来源', date, ('magnet:?xt=urn:btih:'+str(sum(map(ord,code))).zfill(40)) if magnet is None else magnet,download,mdc,emby,kind))
            if linked:
                c.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(?,1,1)', (cursor.lastrowid,))

    def listing(self, **kwargs):
        return list_workbench(**dict(dict(scope='subscription',stage='pending',q='',actor='',page=1,limit=20),**kwargs))

    def candidates(self, code, states, *, task_status='success', staging='/staging/current'):
        with db.get_db() as c:
            if task_status:
                c.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder) VALUES(?,?,?,?)",
                          (code, 'magnet:?xt=urn:btih:'+'a'*40, task_status, staging))
            db.sync_collection_candidates(c, code, [
                {'path':f'candidate-{i}.mp4','name':f'candidate-{i}.mp4','size':200_000_000}
                for i in range(len(states))])
            for i, state in enumerate(states):
                c.execute('UPDATE collection_candidates SET state=? WHERE video_code=? AND candidate_path=?',
                          (state, code, f'candidate-{i}.mp4'))

    def supplement(self, code, *, state='review', decision='pending', status='success', paths=None):
        with db.get_db() as c:
            video=c.execute('SELECT id,magnet FROM videos WHERE code=?',(code,)).fetchone()
            link=c.execute("INSERT INTO video_source_links(video_id,identity,magnet,position,first_seen_at,last_seen_at) VALUES(?,?,?,1,'2026-10-19','2026-10-19')",
                           (video['id'],'extra:'+code,'magnet:?xt=urn:btih:'+'b'*40)).lastrowid
            batch=c.execute("INSERT INTO supplement_batches(video_id,root,dest_folder,state,base_identity,created_at,updated_at) VALUES(?,?,?,?,?,'2026-10-19','2026-10-19')",
                            (video['id'],'/staging/supplement/'+code,'/library/'+code,state,CD2Client.magnet_identity(video['magnet']))).lastrowid
            member=c.execute("INSERT INTO supplement_members(batch_id,link_id,identity,magnet,staging_folder,status,decision,selected_paths,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'2026-10-19','2026-10-19')",
                             (batch,link,'extra:'+code,'magnet:?xt=urn:btih:'+'b'*40,'/staging/supplement/'+code+'/resource',status,decision,json.dumps(paths or []))).lastrowid
            return batch,member

    def publication(self, code, batch, member, *, state, path='extra.mp4', job_status=None):
        with db.get_db() as c:
            video=c.execute('SELECT id FROM videos WHERE code=?',(code,)).fetchone()
            job=None
            if job_status:
                job=c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('publish_supplement',?,?,'2026-10-19','2026-10-19')",
                              (json.dumps({'code':code,'publication_id':'plan-'+code}),job_status)).lastrowid
            c.execute("INSERT INTO supplement_publications(id,video_id,batch_id,request_key,revision,kind,layout,state,manifest,job_id,created_at,updated_at) VALUES(?,?,?,?,?,'supplement','single',?,?,?,'2026-10-19','2026-10-19')",
                      ('plan-'+code,video['id'],batch,'request-'+code,'revision',state,json.dumps({'selection':[{'member_id':member,'path':path}]}),job))

    def test_supplement_review_survives_primary_library_completion(self):
        batch,member=self.supplement('complete')
        row=self.listing(q='complete',stage='attention')['items'][0]
        self.assertEqual(row['stage'],'supplement_review')
        self.assertEqual(row['supplement_pending_count'],1)
        self.assertEqual(row['supplement_resource_count'],1)
        self.assertEqual(row['supplement_review_batch_id'],batch)
        self.assertTrue(row['in_emby'])

    def test_reviewed_publishable_supplement_stays_pending_until_formally_published(self):
        batch,member=self.supplement('complete',state='reviewed',decision='parts',paths=['extra.mp4','second.mp4'])
        row=self.listing(q='complete',stage='attention')['items'][0]
        self.assertEqual(row['stage'],'supplement_publish')
        self.assertEqual(row['supplement_publishable_count'],2)
        self.assertEqual(row['supplement_publish_batch_id'],batch)
        self.publication('complete',batch,member,state='library_confirmed')
        row=self.listing(q='complete',stage='attention')['items'][0]
        self.assertEqual(row['supplement_publishable_count'],1)
        with db.get_db() as c:
            c.execute("UPDATE supplement_publications SET manifest=?",(json.dumps({'selection':[{'member_id':member,'path':'extra.mp4'},{'member_id':member,'path':'second.mp4'}]}),))
        self.assertEqual(self.listing(q='complete',stage='done')['items'][0]['stage'],'complete')

    def test_reviewed_nonpublication_decisions_do_not_reopen_completed_film(self):
        for decision in ['duplicate','collection','unrelated','deferred']:
            code='decided-'+decision
            self.add(code,download='success',mdc='success',emby=1)
            self.supplement(code,state='reviewed',decision=decision,paths=['extra.mp4'])
            row=self.listing(q=code,stage='done')['items'][0]
            self.assertEqual(row['supplement_publishable_count'],0)

    def test_publication_lifecycle_overrides_primary_done_without_replaying_jobs(self):
        for state,job_status,expected in [('queued','queued','publication_processing'),('publishing','running','publication_processing'),('needs_review','failed','publication_review'),('queued','failed','publication_review'),('files_published','success','awaiting_supplement_emby')]:
            code='pub-'+state+'-'+job_status
            self.add(code,download='success',mdc='success',emby=1)
            batch,member=self.supplement(code,state='reviewed',decision='alternative',paths=['extra.mp4'])
            self.publication(code,batch,member,state=state,job_status=job_status)
            row=self.listing(q=code,stage='pending')['items'][0]
            self.assertEqual(row['stage'],expected)

    def test_unresolved_primary_source_batch_survives_in_emby_flag(self):
        with db.get_db() as c:
            c.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,created_at) VALUES('complete','/staging/complete','/library/complete','2026-10-19')")
        row=self.listing(q='complete',stage='attention')['items'][0]
        self.assertEqual(row['stage'],'source_review')
        self.assertEqual(row['source_review_pending_count'],1)
        with db.get_db() as c:
            c.execute("UPDATE video_resource_batches SET state='resolved'")
        self.assertEqual(self.listing(q='complete',stage='done')['total'],1)

    def test_verification_pending_and_current_failure_are_visible_in_emby(self):
        with db.get_db() as c:
            c.execute("UPDATE videos SET mdc_status='verification_pending' WHERE code='complete'")
        row=self.listing(q='complete',stage='processing')['items'][0]
        self.assertEqual(row['stage'],'awaiting_metadata')
        with db.get_db() as c:
            c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('verify_mdc_result',?,'failed','2026-10-19','2026-10-19')",(json.dumps({'code':'complete'}),))
        row=self.listing(q='complete',stage='attention')['items'][0]
        self.assertEqual(row['stage'],'job_failed')
        self.assertEqual(row['failed_job_count'],1)
        with db.get_db() as c:
            c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('verify_mdc_result',?,'success','2026-10-19','2026-10-19')",(json.dumps({'code':'complete'}),))
        self.assertEqual(self.listing(q='complete',stage='processing')['items'][0]['failed_job_count'],0)
        with db.get_db() as c:
            c.execute("UPDATE videos SET mdc_status='success' WHERE code='complete'")
        self.assertEqual(self.listing(q='complete',stage='done')['total'],1)

    def test_cross_code_jobs_are_visible_and_block_unsafe_queueing(self):
        with db.get_db() as c:
            c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('publish_assigned_collection_main',?,'queued','2026-10-19','2026-10-19')",(json.dumps({'source_code':'multi','target_code':'new'}),))
        row=self.listing(q='new')['items'][0]
        self.assertEqual(row['active_job']['job_type'],'publish_assigned_collection_main')
        self.assertEqual(workbench_detail('new')['jobs'][0]['target_code'],'new')
        from app.workbench import queue_workbench, WorkbenchQueueRequest
        result=queue_workbench(WorkbenchQueueRequest(action='submit',codes=['new']))
        self.assertEqual(result['queued_count'],0)

    def test_detail_preserves_local_video_fields_for_central_actions(self):
        with db.get_db() as c:
            c.execute("UPDATE videos SET emby_item_id='example-id',mdc_parser_code='TEST-01' WHERE code='complete'")
        row=workbench_detail('complete')['video']
        self.assertEqual(row['emby_item_id'],'example-id')
        self.assertEqual(row['mdc_parser_code'],'TEST-01')
        self.assertIn('magnet',row)
        self.assertIn('detail_url',row)

    def test_active_workflow_job_keeps_in_emby_film_pending_but_auxiliary_jobs_do_not(self):
        with db.get_db() as c:
            c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('repair_mdc_code_only',?,'running','2026-10-19','2026-10-19')",(json.dumps({'code':'complete'}),))
        row=self.listing(q='complete',stage='processing')['items'][0]
        self.assertEqual(row['stage'],'background_processing')
        self.assertEqual(row['active_job_count'],1)
        with db.get_db() as c:
            c.execute("UPDATE background_jobs SET job_type='check_source_page'")
        row=self.listing(q='complete',stage='done')['items'][0]
        self.assertEqual(row['active_job_count'],0)
        self.assertEqual(row['active_job']['job_type'],'check_source_page')

    def test_queued_publication_without_live_job_requires_explicit_recovery(self):
        batch,member=self.supplement('complete',state='reviewed',decision='alternative',paths=['extra.mp4'])
        self.publication('complete',batch,member,state='queued')
        row=self.listing(q='complete',stage='attention')['items'][0]
        self.assertEqual(row['stage'],'publication_review')
        self.assertEqual(row['publication_review_count'],1)
        self.assertEqual(row['publication_pending_count'],0)

    def test_old_draft_and_consumed_selection_do_not_reopen_completed_work(self):
        batch,member=self.supplement('complete',state='reviewed',decision='parts',paths=['extra.mp4'])
        self.publication('complete',batch,member,state='library_confirmed')
        with db.get_db() as c:
            c.execute("INSERT INTO supplement_publications(id,video_id,batch_id,request_key,revision,kind,layout,state,manifest,created_at,updated_at) SELECT 'old-draft',video_id,batch_id,'old-request',revision,kind,layout,'draft',manifest,created_at,updated_at FROM supplement_publications")
        row=self.listing(q='complete',stage='done')['items'][0]
        self.assertEqual(row['supplement_publishable_count'],0)
        self.assertEqual(row['publication_review_count'],0)

    def test_historical_source_link_count_does_not_reopen_an_unchanged_source(self):
        with db.get_db() as c:
            c.execute("INSERT INTO source_page_checks(video_id,state,new_link_count,last_checked_at,next_check_at) SELECT id,'ok',4,'2026-10-18','2026-10-19' FROM videos WHERE code='complete'")
        row=self.listing(q='complete',stage='done')['items'][0]
        self.assertEqual(row['source_review_state'],'ok')
        self.assertEqual(row['source_review_pending_count'],0)
        self.assertEqual(row['source_change_pending_count'],0)

    def test_current_workflow_failure_does_not_borrow_previous_resource_generation(self):
        with db.get_db() as c:
            c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('organize_video',?,'failed','2026-10-18','2026-10-18')",(json.dumps({'code':'land'}),))
            c.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder,created_at) VALUES('land','magnet:x','success','/staging/current','2026-10-19')")
        row=self.listing(q='land',stage='processing')['items'][0]
        self.assertEqual(row['stage'],'awaiting_file')
        self.assertEqual(row['failed_job_count'],0)

    def test_mdc_waiting_is_pending_but_emby_confirmed_fallback_is_complete(self):
        for status,stage,group in [('ready_for_mdc','awaiting_mdc','processing'),('fallback_cleaned','complete','done')]:
            with db.get_db() as c:
                c.execute('UPDATE videos SET mdc_status=? WHERE code=\'complete\'',(status,))
            self.assertEqual(self.listing(q='complete',stage=group)['items'][0]['stage'],stage)

    def test_malformed_selected_path_snapshot_does_not_crash_intake_reads(self):
        batch,member=self.supplement('complete',state='reviewed',decision='alternative',paths=['extra.mp4'])
        with db.get_db() as c:
            c.execute("UPDATE supplement_members SET selected_paths='not json' WHERE id=?",(member,))
        row=self.listing(q='complete',stage='done')['items'][0]
        self.assertEqual(row['supplement_publishable_count'],0)

    def test_old_supplement_generation_is_not_offered_as_current_review_or_publication(self):
        for state,decision in [('review','pending'),('reviewed','parts')]:
            code='old-base-'+state
            self.add(code,download='success',mdc='success',emby=1)
            batch,member=self.supplement(code,state=state,decision=decision,paths=['extra.mp4'])
            with db.get_db() as c:
                c.execute("UPDATE supplement_batches SET base_identity='old-generation' WHERE id=?",(batch,))
            row=self.listing(q=code,stage='all')['items'][0]
            self.assertEqual(row['supplement_pending_count'],0)
            self.assertEqual(row['supplement_publishable_count'],0)
            self.assertEqual(row['supplement_resource_count'],1)
            self.assertEqual(row['supplement_stale_count'],1)
            self.assertEqual(row['stage'],'manual_review' if state=='review' else 'complete')

    def test_old_publication_side_effect_review_is_never_hidden_by_new_primary(self):
        batch,member=self.supplement('complete',state='reviewed',decision='parts',paths=['extra.mp4'])
        self.publication('complete',batch,member,state='needs_review',job_status='failed')
        with db.get_db() as c:
            c.execute("UPDATE supplement_batches SET base_identity='old-generation' WHERE id=?",(batch,))
        row=self.listing(q='complete',stage='attention')['items'][0]
        self.assertEqual(row['stage'],'publication_review')
        self.assertEqual(row['publication_review_count'],1)

    def test_superseded_completed_replacement_does_not_wait_for_old_emby_generation(self):
        batch,member=self.supplement('complete',state='reviewed',decision='parts',paths=['extra.mp4'])
        self.publication('complete',batch,member,state='files_published')
        with db.get_db() as c:
            c.execute("UPDATE supplement_publications SET kind='replace',created_at='2026-10-18'")
            c.execute("INSERT INTO supplement_publications(id,video_id,batch_id,request_key,revision,kind,layout,state,manifest,created_at,updated_at) SELECT 'new-replacement',video_id,batch_id,'new-request',revision,kind,layout,'library_confirmed',manifest,'2026-10-19','2026-10-19' FROM supplement_publications")
        row=self.listing(q='complete',stage='done')['items'][0]
        self.assertEqual(row['publication_awaiting_emby_count'],0)

    def test_scope_includes_never_submitted_and_missing_date(self):
        result=self.listing()
        self.assertEqual({r['code'] for r in result['items']}, {'missing','new','undated','conflict','land','multi'})
        self.assertEqual(result['summary']['all'], 7)
        self.assertEqual(result['summary']['pending'], 6)
        self.assertEqual(result['summary']['done'], 1)
        self.assertEqual(result['counts']['missing_magnet'], 1)

    def test_primary_source_name_remains_expected_without_normalized_actor_link(self):
        self.add('primary-only', linked=False)
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET actor_name='甲' WHERE code='primary-only'")
            self.assertEqual(conn.execute('''SELECT COUNT(*) FROM video_actors va
                JOIN videos v ON v.id=va.video_id WHERE v.code='primary-only' ''').fetchone()[0], 0)
        self.assertEqual({row['code'] for row in self.listing(q='primary-only')['items']}, {'primary-only'})

    def test_conflict_in_emby_is_not_complete(self):
        result=self.listing(stage='attention')
        conflict=next(r for r in result['items'] if r['code']=='conflict')
        self.assertEqual(conflict['stage'],'metadata_conflict')
        self.assertNotIn('conflict',{r['code'] for r in self.listing(stage='done')['items']})

    def test_multiple_attempts_do_not_duplicate_films(self):
        with db.get_db() as c:
            for i in range(3):
                c.execute("INSERT INTO download_tasks(video_code,magnet,status,error_message,created_at) VALUES('land','magnet:x',?,?,?)", ('success' if i==2 else 'failed', str(i), f'2026-09-0{i+1}'))
        row=next(r for r in self.listing()['items'] if r['code']=='land')
        self.assertEqual(row['attempt_count'],3)
        self.assertEqual(row['latest_task_status'],'success')
        d=workbench_detail('land')
        self.assertEqual(len(d['attempts']),3)
        self.assertEqual(d['attempts'][0]['error_message'],'2')
        self.assertIsNone(row['progress_percent'])

    def test_actor_filter_honors_own_window_not_costar(self):
        with db.get_db() as c:
            c.execute("INSERT INTO video_actors(video_id,actor_id) SELECT id,2 FROM videos WHERE code='old'")
        self.assertIn('old',{r['code'] for r in self.listing()['items']})
        self.assertNotIn('old',{r['code'] for r in self.listing(actor='甲')['items']})
        self.assertEqual([r['code'] for r in self.listing(actor='乙')['items']],['old'])

    def test_all_scope_search_pagination_and_counts(self):
        result=self.listing(scope='all',stage='all',limit=3,page=2)
        self.assertEqual(result['total'],10)
        self.assertEqual(len(result['items']),3)
        filtered=self.listing(q='land')
        self.assertEqual(filtered['total'],1)
        self.assertEqual(filtered['summary']['all'],1)
        self.assertEqual(self.listing(page=90)['page'],1)
        self.assertEqual(self.listing(q='%')['total'],0)
        self.assertEqual(self.listing(q="' OR 1=1 --")['total'],0)
        with self.assertRaises(HTTPException): self.listing(stage='sql!')

    def test_default_priority_preserves_stage_order_before_publish_date(self):
        result=self.listing()
        self.assertEqual(result['sort_by'], 'priority')
        codes=[row['code'] for row in result['items']]
        self.assertLess(codes.index('conflict'), codes.index('multi'))
        self.assertLess(codes.index('multi'), codes.index('new'))
        self.assertLess(codes.index('new'), codes.index('undated'))
        self.assertLess(codes.index('undated'), codes.index('land'))

    def test_publish_sort_crosses_stages_with_missing_dates_last_and_stable_ties(self):
        self.add('ordered-old', date='2024-01-01', mdc='metadata_conflict')
        self.add('ordered-new', date='2026-10-01')
        self.add('ordered-new-tie', date='2026-10-01', mdc='failed')
        self.add('ordered-empty', date='', download='success')
        self.add('ordered-null', date=None, download='success')
        self.add('ordered-whitespace', date='  ', download='success')
        base=dict(scope='all', q='ordered-')
        latest=self.listing(**base,sort_by='publish_time_desc')
        oldest=self.listing(**base,sort_by='publish_time_asc')
        unknown=['ordered-whitespace','ordered-null','ordered-empty']
        self.assertEqual([row['code'] for row in latest['items']],
                         ['ordered-new-tie','ordered-new','ordered-old',*unknown])
        self.assertEqual([row['code'] for row in oldest['items']],
                         ['ordered-old','ordered-new-tie','ordered-new',*unknown])
        self.assertEqual(latest['counts'], oldest['counts'])
        # Page boundaries follow the selected global order, not per-page sorting.
        second=self.listing(**base,sort_by='publish_time_desc',limit=2,page=2)
        self.assertEqual([row['code'] for row in second['items']], ['ordered-old','ordered-whitespace'])

    def test_recently_added_uses_created_time_and_code_sort_is_deterministic(self):
        for code in ['sort-B','sort-a','sort-C']:
            self.add(code)
        with db.get_db() as c:
            c.execute("UPDATE videos SET created_at='2026-01-01',updated_at='2026-12-01' WHERE code='sort-B'")
            c.execute("UPDATE videos SET created_at='2026-09-01',updated_at='2026-01-01' WHERE code IN ('sort-a','sort-C')")
        base=dict(scope='all',q='sort-')
        self.assertEqual([row['code'] for row in self.listing(**base,sort_by='created_at_desc')['items']],
                         ['sort-C','sort-a','sort-B'])
        self.assertEqual([row['code'] for row in self.listing(**base,sort_by='code_asc')['items']],
                         ['sort-a','sort-B','sort-C'])

    def test_api_rejects_unknown_sort_without_executing_user_sql(self):
        application=FastAPI()
        application.include_router(router)
        with TestClient(application) as client:
            self.assertEqual(client.get('/api/workbench').json()['sort_by'], 'priority')
            for value in ['updated_at_desc', 'publish_time DESC; DROP TABLE videos', '']:
                response=client.get('/api/workbench',params={'sort_by':value})
                self.assertEqual(response.status_code,422)
                self.assertEqual(response.json()['detail'],'未知工作台排序方式')
            response=client.get('/api/workbench',params={'sort_by':'publish_time_asc'})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json()['sort_by'],'publish_time_asc')
            self.assertEqual(response.headers['cache-control'],'no-store')
        self.assertEqual(self.listing()['total'],6)

    def test_shared_resource_normalizes_magnet_tracking_parameters(self):
        magnet='magnet:?xt=urn:btih:'+'a'*40
        self.add('shared1',magnet=magnet+'&dn=A')
        self.add('shared2',magnet=magnet+'&dn=B')
        result=self.listing(stage='shared')
        self.assertEqual({r['code'] for r in result['items']},{'shared1','shared2'})

    def test_shared_review_takes_precedence_without_consuming_remaining_candidates(self):
        magnet='magnet:?xt=urn:btih:'+'b'*40
        self.add('priority-both',magnet=magnet,download='success')
        self.add('priority-peer',magnet=magnet,linked=False)
        self.candidates('priority-both',['pending_review','assigned_pending'])
        with patch('app.cd2_client.CD2Client.__init__',side_effect=AssertionError('No remote client allowed')):
            row=self.listing(q='priority-both',stage='attention')['items'][0]
            detail=workbench_detail('priority-both')['video']
        self.assertEqual(row['stage'],'shared')
        self.assertEqual(row['label'],'共享资源待确认')
        self.assertEqual(detail['stage'],'shared')
        self.assertEqual(row['shared_review_pending_count'],1)
        self.assertEqual(row['leftover_candidate_count'],2)
        # Once sharing is resolved, the independent candidate work remains.
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet='' WHERE code='priority-peer'")
        row=self.listing(q='priority-both',stage='attention')['items'][0]
        self.assertEqual(row['stage'],'leftovers')
        self.assertEqual(row['leftover_candidate_count'],2)

    def test_priority_sort_places_shared_review_before_newer_remaining_candidates(self):
        magnet='magnet:?xt=urn:btih:'+'c'*40
        self.add('priority-shared',magnet=magnet,date='2026-09-03')
        self.add('priority-peer',magnet=magnet,linked=False)
        self.add('priority-leftovers',date='2026-10-19',download='success',mdc='success',emby=1)
        self.candidates('priority-leftovers',['pending_review'])
        result=self.listing(q='priority-',stage='attention',sort_by='priority')
        self.assertEqual([row['code'] for row in result['items']],['priority-shared','priority-leftovers'])
        stages=[stage['id'] for stage in result['stages']]
        self.assertLess(stages.index('shared'),stages.index('leftovers'))
        # Explicit date sorting still honors the user's selected sort order.
        result=self.listing(q='priority-',stage='attention',sort_by='publish_time_desc')
        self.assertEqual([row['code'] for row in result['items']],['priority-leftovers','priority-shared'])

    def test_published_primary_keeps_five_remaining_candidates_in_attention(self):
        self.add('remaining',download='success',mdc='verification_pending',emby=1)
        self.candidates('remaining',['pending_review']*5+['published_main'])
        with db.get_db() as c:
            before=tuple(c.execute("SELECT * FROM videos WHERE code='remaining'").fetchone())
        with patch('app.cd2_client.CD2Client.__init__', side_effect=AssertionError('No remote client allowed')):
            row=self.listing(q='remaining',stage='attention')['items'][0]
            detail=workbench_detail('remaining')
        self.assertEqual(row['stage'],'leftovers')
        self.assertEqual(row['leftover_candidate_count'],5)
        self.assertEqual(row['resource_count'],1)
        self.assertIn('5 个候选',row['reason'])
        self.assertEqual(detail['video']['stage'],'leftovers')
        self.assertEqual(self.listing(q='remaining',stage='done')['total'],0)
        self.assertEqual(self.listing(q='remaining',stage='pending')['total'],1)
        with db.get_db() as c:
            self.assertEqual(before,tuple(c.execute("SELECT * FROM videos WHERE code='remaining'").fetchone()))
            c.execute("UPDATE collection_candidates SET state='ignored' WHERE video_code='remaining' AND state='pending_review'")
        completed=self.listing(q='remaining',stage='processing')['items'][0]
        self.assertEqual(completed['stage'],'awaiting_metadata')
        self.assertEqual(completed['leftover_candidate_count'],0)
        self.assertEqual(completed['mdc_status'],'verification_pending')

    def test_candidate_count_keeps_saved_groups_but_not_consumed_candidates(self):
        self.add('grouped',download='success',mdc='success',emby=1)
        self.candidates('grouped',['pending_review','assigned_pending','published_main','published_part','ignored','archived'])
        row=self.listing(q='grouped',stage='leftovers')['items'][0]
        self.assertEqual(row['leftover_candidate_count'],2)
        with db.get_db() as c:
            c.execute("UPDATE videos SET mdc_status='collection_review' WHERE code='grouped'")
        row=self.listing(q='grouped',stage='review')['items'][0]
        self.assertEqual(row['leftover_candidate_count'],2)

    def test_conflicts_and_mdc_failures_keep_priority_and_candidate_count(self):
        for code,status in [('candidate-conflict','metadata_conflict'),('candidate-failed','failed')]:
            self.add(code,download='success',mdc=status,emby=1)
            self.candidates(code,['assigned_pending'])
        rows={r['code']:r for r in self.listing(q='candidate-',stage='attention')['items']}
        self.assertEqual(rows['candidate-conflict']['stage'],'metadata_conflict')
        self.assertEqual(rows['candidate-failed']['stage'],'mdc_failed')
        self.assertTrue(all(r['leftover_candidate_count']==1 for r in rows.values()))

    def test_candidate_review_requires_current_successful_staging_source(self):
        for code,task_status,staging in [('no-task',None,'/staging/current'),
                                          ('superseded-task','superseded','/staging/old'),
                                          ('blank-stage','success','  ')]:
            self.add(code,download='success',mdc='success',emby=1)
            self.candidates(code,['pending_review'],task_status=task_status,staging=staging)
            row=self.listing(q=code,stage='done')['items'][0]
            self.assertEqual(row['stage'],'complete')
            self.assertEqual(row['leftover_candidate_count'],0)
        # The same latest-successful-task rule as candidate_source: an older
        # staging folder cannot make a newer source with no staging actionable.
        self.add('new-source',download='success',mdc='success',emby=1)
        self.candidates('new-source',['pending_review'])
        with db.get_db() as c:
            c.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder) VALUES('new-source','magnet:x','success','')")
        self.assertEqual(self.listing(q='new-source',stage='done')['items'][0]['leftover_candidate_count'],0)
        for code,link in [('missing-link',''),('invalid-link','not-a-link')]:
            self.add(code,magnet=link,download='success',mdc='success',emby=1)
            self.candidates(code,['pending_review'])
            self.assertEqual(self.listing(q=code,stage='done')['items'][0]['leftover_candidate_count'],0)

    def test_retained_old_resource_does_not_reopen_current_candidate_review(self):
        self.add('replaced',download='success',mdc='success',emby=1)
        self.candidates('replaced',['pending_review'])
        with db.get_db() as c:
            replacement=c.execute("""INSERT INTO video_resource_replacements
                (video_code,old_magnet,new_magnet,expected_revision,old_snapshot,new_staging_folder,created_at)
                VALUES('replaced','old','new','revision','{}','/staging/new','2026-10-19')""").lastrowid
            from app.collection_resources import retain_candidates
            old=[dict(r) for r in c.execute("SELECT * FROM collection_candidates WHERE video_code='replaced'")]
            retain_candidates(c,replacement,{'candidates':old})
            c.execute("DELETE FROM collection_candidates WHERE video_code='replaced'")
        row=self.listing(q='replaced',stage='done')['items'][0]
        self.assertEqual(row['leftover_candidate_count'],0)
        self.assertEqual(row['stage'],'complete')

    def test_active_jobs_and_detail_are_local_and_exactly_matched(self):
        with db.get_db() as c:
            for code in ['new','new2']:
                c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('push_video',?,'queued','2026-09-01','2026-09-01')",(json.dumps({'code':code}),))
        with patch('app.cd2_client.CD2Client.__init__', side_effect=AssertionError('No remote client allowed')):
            result=self.listing()
            row=next(v for v in result['items'] if v['code']=='new')
            self.assertEqual(row['active_job']['status'],'queued')
            detail=workbench_detail('new')
            self.assertEqual(len(detail['jobs']),1)
            self.assertEqual(detail['jobs'][0]['code'],'new')
        with self.assertRaises(HTTPException): workbench_detail('missing-id')

    def test_history_limit_does_not_hide_older_still_active_task(self):
        with db.get_db() as c:
            active=c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('repair_mdc_code_only',?,'running','2026-10-18','2026-10-18')",(json.dumps({'code':'complete'}),)).lastrowid
            for _ in range(31):
                c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('check_source_page',?,'success','2026-10-19','2026-10-19')",(json.dumps({'code':'complete'}),))
        detail=workbench_detail('complete')
        self.assertEqual(len(detail['jobs']),30)
        self.assertEqual(detail['video']['active_job']['id'],active)

    def test_invalid_job_payload_is_excluded_without_breaking_read_snapshot(self):
        with db.get_db() as c:
            c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('verify_mdc_result','not json','running','2026-10-19','2026-10-19')")
        self.assertEqual(self.listing(q='complete',stage='done')['items'][0]['stage'],'complete')
        self.assertEqual(workbench_detail('complete')['jobs'],[])

    def test_reads_do_not_mutate_job_or_film_status(self):
        with db.get_db() as c:
            before=[tuple(row) for row in c.execute('SELECT * FROM videos')]
        self.listing(); workbench_detail('new')
        with db.get_db() as c:
            self.assertEqual(before,[tuple(row) for row in c.execute('SELECT * FROM videos')])

    def test_queue_rechecks_scope_and_does_not_release_protection(self):
        from app.workbench import queue_workbench, WorkbenchQueueRequest
        with patch('app.cd2_client.CD2Client.__init__', side_effect=AssertionError('enqueue only')):
            result=queue_workbench(WorkbenchQueueRequest(action='submit',codes=['new','missing','conflict','multi','land','collection']))
        self.assertEqual([j['code'] for j in result['queued']], ['new'])
        self.assertEqual(result['skipped_count'],5)
        again=queue_workbench(WorkbenchQueueRequest(action='submit',codes=['new']))
        self.assertEqual(again['queued_count'],0)
        self.assertIn('排队',again['skipped'][0]['reason'])
        with db.get_db() as c:
            self.assertEqual(c.execute("SELECT mdc_status FROM videos WHERE code='conflict'").fetchone()[0],'metadata_conflict')
        inspected=queue_workbench(WorkbenchQueueRequest(action='inspect',codes=['land','new','conflict']))
        self.assertEqual([j['code'] for j in inspected['queued']],['land'])

if __name__ == '__main__': unittest.main()
