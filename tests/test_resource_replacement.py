"""Replacement never deletes files or lets prior resource jobs own a new torrent."""
import concurrent.futures
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from app import database as db
from app.api import (ResourceReplacementModel, replace_video_resource,
                     push_video_download, retry_task, get_resource_replacement)
from app.jobs import process_one_background_job
from app.resource_replacement import replace_resource, replacement_context
from tests.source_fixtures import archive_html, detail_html

A = 'magnet:?xt=urn:btih:' + 'A' * 40
B = 'magnet:?xt=urn:btih:' + 'B' * 40
C = 'magnet:?xt=urn:btih:' + 'C' * 40


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'cd2_staging_folder': '/115/staging/{code}',
                            'cd2_dest_folder': '/115/library/{actor}',
                            'scheduler_enabled': 'true', 'mdcng_enabled': 'true',
                            'mdcng_auto_trigger': 'true'})
        with db.get_db() as c:
            c.execute("""INSERT INTO videos(code,title,detail_url,actor_name,magnet,source,download_status,mdc_status)
                VALUES('test1','测试影片','https://example.test/test1','甲',?,'source','success','collection_review')""", (A,))
            self.task = c.execute("""INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder)
                VALUES('test1',?,'success','/115/staging/test1','/115/library/甲')""", (A,)).lastrowid
            db.sync_collection_candidates(c, 'test1', [{'path': 'main.mp4', 'size': 100, 'name': 'main.mp4'}])

    def tearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def change(self, magnet=B, revision=None):
        return replace_resource('test1', magnet=magnet, revision=revision or replacement_context('test1')['revision'], confirmed=True)

    def assert_mutation_blocked(self, mutate, status=409):
        with db.get_db() as c:
            c.execute(mutate)
        with self.assertRaises(HTTPException) as raised:
            self.change()
        self.assertEqual(raised.exception.status_code, status)
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_resource_replacements').fetchone()[0], 0)

    def test_atomic_replace_archives_and_enqueues_only_once(self):
        revision = replacement_context('test1')['revision']
        with patch('app.cd2_client.CD2Client.add_offline_task') as remote:
            result = self.change(revision=revision)
            duplicate = self.change(revision=revision)
            remote.assert_not_called()
        self.assertEqual(result['job_id'], duplicate['job_id'])
        self.assertTrue(duplicate['duplicate'])
        with db.get_db() as c:
            v = c.execute("SELECT * FROM videos WHERE code='test1'").fetchone()
            audit = c.execute('SELECT * FROM video_resource_replacements').fetchone()
            task = c.execute('SELECT * FROM download_tasks').fetchone()
            self.assertEqual((v['magnet'], v['download_status'], v['mdc_status'], v['source']), (B,'pending','none','manual'))
            self.assertTrue(v['resource_staging_folder'].startswith('/115/staging/test1--resource-'))
            self.assertNotEqual(v['resource_staging_folder'], task['staging_folder'])
            self.assertEqual(task['status'], 'superseded')
            old = json.loads(audit['old_snapshot'])
            self.assertEqual(old['tasks'][0]['status'], 'success')
            self.assertEqual(old['candidates'][0]['candidate_path'], 'main.mp4')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM collection_candidates').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 1)
            # A matching relative filename in a different torrent is a NEW candidate.
            db.sync_collection_candidates(c, 'test1', [{'path':'main.mp4','size':200}])
            self.assertEqual(c.execute('SELECT size,state FROM collection_candidates').fetchone()[:], (200,'pending_review'))

    def test_invalid_same_hash_and_confirmation(self):
        rev = replacement_context('test1')['revision']
        for value in (A.lower()+'&dn=different', 'http://example.test', 'magnet:?xt=urn:btih:no', B+'\nmore'):
            with self.subTest(value=value), self.assertRaises(HTTPException) as e:
                self.change(value, rev)
            self.assertEqual(e.exception.status_code, 422)
        with self.assertRaises(HTTPException):
            replace_resource('test1', magnet=B, revision=rev, confirmed=False)

    def test_stale_snapshot_rejected(self):
        rev = replacement_context('test1')['revision']
        with db.get_db() as c:
            c.execute("UPDATE collection_candidates SET size=777")
        with self.assertRaises(HTTPException) as e:
            self.change(revision=rev)
        self.assertEqual(e.exception.status_code,409)

    def test_protects_assigned_consumed_and_legacy_resources(self):
        cases = ["UPDATE collection_candidates SET assigned_code='other', state='assigned_pending'",
                 "UPDATE collection_candidates SET state='published'",
                 "UPDATE videos SET in_emby=1", "UPDATE videos SET mdc_status='ready_for_mdc'",
                 "UPDATE download_tasks SET staging_folder=NULL",
                 "UPDATE download_tasks SET staging_folder='/115/library/甲/inside'",
                 "UPDATE mdc_publish_gate SET owner_code='test1'",
                 "UPDATE videos SET mdc_override_saved_at='2026-10-15'",
                 "UPDATE download_tasks SET status='pending'"]
        for sql in cases:
            with self.subTest(sql=sql):
                # Isolate each mutation without rebuilding fixtures.
                with db.get_db() as c:
                    c.execute('SAVEPOINT test')
                    c.execute(sql)
                    # _eligible reads the same on-disk DB, so commit before context check.
                try:
                    with self.assertRaises(HTTPException): self.change()
                finally:
                    self.tearDown(); self.setUp()

    def test_rejects_new_shared_or_preserved_hash(self):
        for status in ('success','pending','superseded'):
            with db.get_db() as c:
                c.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('other',?,?)", (B.lower()+'&dn=x',status))
            with self.assertRaises(HTTPException): self.change()
            with db.get_db() as c: c.execute("DELETE FROM download_tasks WHERE video_code='other'")
        self.assert_mutation_blocked("INSERT INTO videos(code,title,detail_url,magnet) VALUES('other','乙','https://example.test/other','"+B+"')")

    def test_old_shared_video_and_candidate_associations_are_protected(self):
        with db.get_db() as c:
            c.execute("INSERT INTO videos(code,title,detail_url,magnet) VALUES('other','乙','https://example.test/other',?)", (A,))
            before = tuple(c.execute("SELECT * FROM videos WHERE code='other'").fetchone())
        result = self.change()
        self.assertTrue(result['success'])
        from app.api import get_shared_resource
        shared = get_shared_resource('other')
        self.assertEqual(len(shared['candidates']), 1)
        self.assertTrue(shared['candidates'][0]['resource_id'])
        with db.get_db() as c:
            self.assertEqual(tuple(c.execute("SELECT * FROM videos WHERE code='other'").fetchone()),before)

    def test_active_jobs_and_workers_are_not_interrupted(self):
        db.enqueue_background_job('resolve_collection_parts', {'code':'test1'})
        with self.assertRaises(HTTPException): self.change()
        with db.get_db() as c: c.execute('DELETE FROM background_jobs')
        from app.jobs import _PROCESS_LOCK
        from app.scheduler import _bridge_lock
        for lock in (_PROCESS_LOCK,_bridge_lock):
            lock.acquire()
            try:
                rev = replacement_context('test1')['revision']
                with self.assertRaises(HTTPException): self.change(revision=rev)
            finally: lock.release()

    def test_old_job_retry_and_old_download_retry_are_rejected(self):
        job = db.enqueue_background_job('resolve_collection_main_video', {'code':'test1','candidate_path':'main.mp4'})
        with db.get_db() as c: c.execute("UPDATE background_jobs SET status='failed'")
        self.change()
        with self.assertRaises(ValueError): db.retry_background_job(job['id'])
        with patch('app.cd2_client.CD2Client.add_offline_task') as remote:
            with self.assertRaises(HTTPException): retry_task(self.task)
            remote.assert_not_called()

    def test_worker_uses_new_isolated_directory_and_success_task(self):
        self.change()
        def accept(**kw):
            self.assertEqual(kw['magnet'], B)
            self.assertTrue(kw['staging_override'].startswith('/115/staging/test1--resource-'))
            return {'success':True,'status':'success','dest_folder':'/115/library/甲','staging_folder':kw['staging_override']}
        with patch('app.cd2_client.CD2Client.add_offline_task', side_effect=accept) as remote, patch('app.notifier.Notifier.send_download_accepted'):
            outcome = process_one_background_job()
        self.assertTrue(outcome['success'])
        self.assertEqual(remote.call_count,1)
        with db.get_db() as c:
            v = c.execute('SELECT download_status,mdc_status FROM videos').fetchone()
            self.assertEqual(tuple(v), ('success','pending'))
            self.assertEqual([r[0] for r in c.execute('SELECT status FROM download_tasks ORDER BY id')], ['superseded','success'])

    def test_late_manifest_cannot_repopulate_old_candidates(self):
        self.change()
        with db.get_db() as c:
            with self.assertRaises(ValueError):
                db.sync_collection_candidates(c,'test1',[{'path':'stale.mp4'}],expected_task_id=self.task)

    def test_concurrent_clicks_are_idempotent_or_retryable_not_duplicate(self):
        rev = replacement_context('test1')['revision']
        def call(_):
            try: return self.change(revision=rev)
            except HTTPException as e: return {'status':e.status_code}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(call, range(2)))
        self.assertTrue(any(r.get('success') for r in results))
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_resource_replacements').fetchone()[0],1)

    def test_new_failed_task_retry_keeps_new_staging(self):
        self.change()
        with patch('app.cd2_client.CD2Client.add_offline_task', return_value={'success':False,'status':'failed','error':'offline'}):
            process_one_background_job()
        with patch('app.cd2_client.CD2Client.add_offline_task', return_value={'success':False,'status':'failed'}) as remote:
            push_video_download('test1')
        self.assertTrue(remote.call_args.kwargs['staging_override'].startswith('/115/staging/test1--resource-'))

    def test_additive_migration_is_idempotent(self):
        self.change(); db.init_db(); db.init_db()
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_resource_replacements').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT source FROM videos').fetchone()[0],'manual')

    def test_source_refresh_cannot_restore_wrong_magnet_or_submit_it(self):
        from app.scraper import MadouScraper
        self.change()
        db.set_setting('base_url', 'https://example.test')
        db.set_setting('request_delay', '0')
        tag = 'https://example.test/video/tag/a/'
        url = 'https://example.test/video/test1/'
        pages = lambda requested: archive_html(tag, url) if '/tag/' in requested else detail_html(url, [('甲', tag)], A)
        with db.get_db() as c:
            c.execute("INSERT INTO actors(name,tag_url,is_subscribed) VALUES('甲',?,1)", (tag,))
        with patch.object(MadouScraper, '_get', side_effect=pages), patch('app.cd2_client.CD2Client.add_offline_task') as remote:
            MadouScraper().fetch_actor_videos('甲',max_pages=1,auto_push=True)
            remote.assert_not_called()
        with db.get_db() as c:
            self.assertEqual(tuple(c.execute('SELECT magnet,source,download_status FROM videos').fetchone()), (B,'manual','pending'))

    def test_retry_reserves_and_cannot_reuse_old_default_staging(self):
        self.change()
        with db.get_db() as c:
            task_id=c.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder) VALUES('test1',?,'failed','/115/library/甲')",(B,)).lastrowid
        def rpc(**kw):
            self.assertTrue(kw['staging_override'].startswith('/115/staging/test1--resource-'))
            self.assertFalse(kw['force_direct'])
            with db.get_db() as c:
                self.assertEqual(c.execute('SELECT status FROM download_tasks WHERE id=?',(task_id,)).fetchone()[0],'pending')
            return {'success':False,'status':'failed','staging_folder':kw['staging_override']}
        with patch('app.cd2_client.CD2Client.add_offline_task', side_effect=rpc): retry_task(task_id)

    def test_obsolete_job_is_also_rejected_at_execution(self):
        j=db.enqueue_background_job('organize_video', {'code':'test1'})
        with db.get_db() as c: c.execute("UPDATE background_jobs SET status='failed'")
        self.change()
        with db.get_db() as c: c.execute("UPDATE background_jobs SET status='queued' WHERE id=?",(j['id'],))
        with patch('app.cd2_client.CD2Client.prepare_main_video_for_mdc') as remote:
            result=process_one_background_job();remote.assert_not_called()
        self.assertFalse(result['success'])
        self.assertIn('资源已经更换',result['error'])

    def test_http_requires_auth_origin_and_confirmation_and_records_history(self):
        from fastapi.testclient import TestClient
        from app.api import app
        from app.security import create_control_session, SESSION_COOKIE_NAME
        with patch.dict(os.environ, {'CNMUSE_USERNAME':'tester','CNMUSE_PASSWORD':'long-test-password-only'}):
            client=TestClient(app)
            url='/api/videos/test1/resource-replacement'
            self.assertEqual(client.get(url).status_code,401)
            client.cookies.set(SESSION_COOKIE_NAME,create_control_session())
            context=client.get(url).json();self.assertIn('revision',context)
            payload={'magnet':B,'revision':context['revision'],'confirmed':True}
            self.assertEqual(client.post(url,json=payload,headers={'Origin':'https://untrusted.test'}).status_code,403)
            self.assertEqual(client.post(url,json={**payload,'confirmed':False}).status_code,422)
            result=client.post(url,json=payload);self.assertEqual(result.status_code,200)
            replay=client.post(url,json=payload);self.assertEqual(result.json()['job_id'],replay.json()['job_id'])
            history=client.get(url+'/history').json()['replacements']
            self.assertEqual(len(history),1);self.assertEqual(history[0]['old_snapshot']['candidates'][0]['candidate_path'],'main.mp4')
            self.assertEqual(client.get('/api/tasks?status=superseded').json()['total'],1)
            client.close()

    def test_preserved_task_cannot_be_deleted_to_bypass_history_protection(self):
        from app.api import delete_tasks_batch, TaskBatchModel
        self.change()
        with self.assertRaises(HTTPException): delete_tasks_batch(TaskBatchModel(ids=[self.task]))

    def test_unpublished_replacement_ignores_legacy_callback(self):
        from fastapi.testclient import TestClient
        from app.api import app
        self.change()
        with patch.dict(os.environ, {'CNMUSE_WEBHOOK_TOKEN':'test-only-callback-token'}):
            client=TestClient(app)
            result=client.post('/api/webhook/mdcng',json={'code':'test1','status':'success'},headers={'X-CNMuse-Webhook-Token':'test-only-callback-token'})
            self.assertEqual(result.status_code,200,result.text)
            self.assertTrue(result.json()['ignored'])
            client.close()
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT mdc_status FROM videos').fetchone()[0],'none')

    def add_shared_target(self, code='other', magnet=A):
        with db.get_db() as c:
            c.execute("INSERT INTO videos(code,title,detail_url,magnet) VALUES(?,?,?,?)", (code,'共享测试影片','https://example.test/'+code,magnet))

    def finish_new_submission(self):
        def accepted(**kw):
            return {'success':True,'status':'success','dest_folder':'/115/library/甲','staging_folder':kw['staging_override']}
        with patch('app.cd2_client.CD2Client.add_offline_task',side_effect=accepted), patch('app.notifier.Notifier.send_download_accepted'):
            self.assertTrue(process_one_background_job()['success'])

    def test_retained_http_group_publish_uses_old_directory_not_corrected_film(self):
        from fastapi.testclient import TestClient
        from app.api import app
        from app.security import create_control_session, SESSION_COOKIE_NAME
        self.add_shared_target()
        self.change(); self.finish_new_submission()
        with db.get_db() as c:
            corrected_before = tuple(c.execute("SELECT * FROM videos WHERE code='test1'").fetchone())
            db.sync_collection_candidates(c,'test1',[{'path':'main.mp4','size':999}])
        with patch.dict(os.environ,{'CNMUSE_USERNAME':'tester','CNMUSE_PASSWORD':'test-password-only'}):
            client=TestClient(app);client.cookies.set(SESSION_COOKIE_NAME,create_control_session())
            shared=client.get('/api/videos/other/shared-resource').json()
            rid=shared['candidates'][0]['resource_id']
            base='/api/videos/test1/collection-leftovers'
            with patch('app.cd2_client.CD2Client.inspect_main_video_candidates',return_value={'success':True,'candidates':[{'path':'main.mp4','size':100}]}) as read:
                old=client.post(base+'/refresh',params={'resource_id':rid}).json()
            read.assert_called_once_with('/115/staging/test1')
            cid=old['candidates'][0]['id']
            payload={'candidate_ids':[cid],'target_code':'other'}
            self.assertEqual(client.post(base+'/assign',params={'resource_id':rid},json=payload).status_code,200)
            with patch('app.cd2_client.CD2Client.get_file_preview_url',return_value='https://example.test/neutral-file') as preview:
                r=client.get(base+'/preview',params={'resource_id':rid,'path':'main.mp4'},follow_redirects=False)
                self.assertEqual(r.status_code,307)
                preview.assert_called_once_with('/115/staging/test1/main.mp4')
            queued=client.post(base+'/publish-assigned',params={'resource_id':rid},json=payload)
            self.assertEqual(queued.status_code,200,queued.text)
            with patch('app.cd2_client.CD2Client.add_offline_task') as add, patch('app.cd2_client.CD2Client.publish_staged_video',return_value={'success':True}) as publish:
                self.assertTrue(process_one_background_job()['success'])
                add.assert_not_called()
                self.assertEqual(publish.call_args.args[0],'/115/staging/test1')
                self.assertEqual(publish.call_args.args[2],'other')
            client.close()
        with db.get_db() as c:
            self.assertEqual(tuple(c.execute("SELECT * FROM videos WHERE code='test1'").fetchone()),corrected_before)
            self.assertEqual(tuple(c.execute("SELECT state,size FROM collection_candidates WHERE video_code='test1'").fetchone()),('pending_review',999))
            self.assertEqual(c.execute('SELECT state FROM retained_resource_candidates').fetchone()[0],'published_main')
            self.assertEqual(c.execute("SELECT mdc_status FROM videos WHERE code='other'").fetchone()[0],'ready_for_mdc')

    def test_unscanned_shared_source_keeps_an_entry_and_can_discover_candidates(self):
        from app.api import get_shared_resource,refresh_collection_leftovers
        self.add_shared_target()
        with db.get_db() as c: c.execute('DELETE FROM collection_candidates')
        self.change()
        shared=get_shared_resource('other')
        old=next(v for v in shared['related_videos'] if v.get('resource_id'))
        self.assertTrue(old['has_staging']); self.assertEqual(shared['candidates'],[])
        with patch('app.cd2_client.CD2Client.inspect_main_video_candidates',return_value={'success':True,'candidates':[{'path':'found.mp4','size':77}]}):
            found=refresh_collection_leftovers('test1',old['resource_id'])
        self.assertEqual(found['candidates'][0]['candidate_path'],'found.mp4')
        with db.get_db() as c: self.assertEqual(c.execute('SELECT COUNT(*) FROM collection_candidates').fetchone()[0],0)

    def test_retained_get_reads_saved_manifest_without_remote_scan_or_write(self):
        from app.api import get_collection_leftovers
        self.add_shared_target(); self.change()
        with db.get_db() as c:
            before = [tuple(row) for row in c.execute('SELECT * FROM retained_resource_candidates')]
            resource_id = c.execute('SELECT resource_id FROM retained_resource_candidates').fetchone()[0]
        with patch('app.cd2_client.CD2Client.inspect_main_video_candidates') as scan:
            data = get_collection_leftovers('test1', resource_id)
        scan.assert_not_called()
        self.assertEqual(data['pending_count'], 1)
        with db.get_db() as c:
            self.assertEqual(before, [tuple(row) for row in c.execute('SELECT * FROM retained_resource_candidates')])

    def test_retained_refresh_rejects_generation_change_during_scan(self):
        from app.api import refresh_collection_leftovers
        self.add_shared_target(); self.change()
        with db.get_db() as c:
            before = [tuple(row) for row in c.execute('SELECT * FROM retained_resource_candidates')]
            resource_id = c.execute('SELECT resource_id FROM retained_resource_candidates').fetchone()[0]
        def moved(_folder):
            with db.get_db() as c:
                c.execute("UPDATE download_tasks SET staging_folder='/115/staging/changed' WHERE id=?", (self.task,))
            return {'success':True, 'candidates':[{'path':'stale.mp4','size':70}]}
        with patch('app.cd2_client.CD2Client.inspect_main_video_candidates', side_effect=moved):
            with self.assertRaises(HTTPException) as blocked:
                refresh_collection_leftovers('test1', resource_id)
        self.assertEqual(blocked.exception.status_code, 409)
        with db.get_db() as c:
            self.assertEqual(before, [tuple(row) for row in c.execute('SELECT * FROM retained_resource_candidates')])

    def test_saved_group_for_other_film_survives_detach_and_new_scan(self):
        from app.api import get_shared_resource,refresh_collection_leftovers
        self.add_shared_target()
        with db.get_db() as c: c.execute("UPDATE collection_candidates SET state='assigned_pending',assigned_code='other'")
        self.change()
        old=get_shared_resource('other')['candidates'][0]
        self.assertEqual((old['assigned_code'],old['state']),('other','assigned_pending'))
        with patch('app.cd2_client.CD2Client.inspect_main_video_candidates',return_value={'success':True,'candidates':[{'path':'main.mp4','size':100}]}):
            manifest=refresh_collection_leftovers('test1',old['resource_id'])
        self.assertEqual(manifest['candidates'][0]['state'],'assigned_pending')

    def test_retained_scope_and_corrected_target_are_validated(self):
        from app.api import assign_collection_leftovers,CollectionCandidateAssignModel,get_collection_leftovers
        self.add_shared_target();self.change()
        with db.get_db() as c: old=dict(c.execute('SELECT * FROM retained_resource_candidates').fetchone())
        with self.assertRaises(HTTPException):get_collection_leftovers('other',old['resource_id'])
        with self.assertRaises(HTTPException):
            assign_collection_leftovers('test1',CollectionCandidateAssignModel(candidate_ids=[old['id']],target_code='test1'),old['resource_id'])
        with db.get_db() as c:c.execute("UPDATE download_tasks SET staging_folder='/115/changed' WHERE id=?",(self.task,))
        with self.assertRaises(HTTPException):get_collection_leftovers('test1',old['resource_id'])

    def test_repeated_replacements_keep_each_generation_and_old_publish_retry(self):
        from app.api import assign_collection_leftovers,CollectionCandidateAssignModel,publish_assigned_collection_leftovers,CollectionCandidatePublishModel,get_shared_resource
        self.add_shared_target();self.change();self.finish_new_submission()
        old=get_shared_resource('other')['candidates'][0];rid=old['resource_id']
        assign_collection_leftovers('test1',CollectionCandidateAssignModel(candidate_ids=[old['id']],target_code='other'),rid)
        job=publish_assigned_collection_leftovers('test1',CollectionCandidatePublishModel(candidate_ids=[old['id']],target_code='other'),rid)
        with db.get_db() as c:
            c.execute("UPDATE background_jobs SET status='failed' WHERE id=?",(job['job_id'],))
            c.execute("UPDATE videos SET mdc_status='collection_review' WHERE code='test1'")
            db.sync_collection_candidates(c,'test1',[{'path':'main.mp4','size':200}])
        self.change(C);self.finish_new_submission()
        db.retry_background_job(job['job_id'])
        with patch('app.cd2_client.CD2Client.publish_staged_video',return_value={'success':True}) as publish:
            self.assertTrue(process_one_background_job()['success'])
            self.assertEqual(publish.call_args.args[0],'/115/staging/test1')
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(DISTINCT resource_id) FROM retained_resource_candidates').fetchone()[0],2)
            self.assertEqual(c.execute("SELECT magnet FROM videos WHERE code='test1'").fetchone()[0],C)

    def test_queued_retained_publish_rechecks_target_magnet(self):
        from app.api import assign_collection_leftovers,CollectionCandidateAssignModel,publish_assigned_collection_leftovers,CollectionCandidatePublishModel,update_video_magnet,VideoMagnetUpdateModel
        self.add_shared_target();self.change();self.finish_new_submission()
        with db.get_db() as c:old=dict(c.execute('SELECT * FROM retained_resource_candidates').fetchone())
        assign_collection_leftovers('test1',CollectionCandidateAssignModel(candidate_ids=[old['id']],target_code='other'),old['resource_id'])
        publish_assigned_collection_leftovers('test1',CollectionCandidatePublishModel(candidate_ids=[old['id']],target_code='other'),old['resource_id'])
        with self.assertRaises(HTTPException):update_video_magnet('other',VideoMagnetUpdateModel(magnet=C))
        with db.get_db() as c:c.execute("UPDATE videos SET magnet=? WHERE code='other'",(C,))
        with patch('app.cd2_client.CD2Client.publish_staged_video') as publish:
            self.assertFalse(process_one_background_job()['success']);publish.assert_not_called()

    def test_existing_shared_directory_is_still_protected(self):
        self.add_shared_target()
        self.assert_mutation_blocked("INSERT INTO download_tasks(video_code,magnet,status,staging_folder) VALUES('other','"+A+"','success','/115/staging/test1')")

    def test_retention_is_atomic_and_upgrade_backfills_once(self):
        with patch('app.collection_resources.retain_candidates',side_effect=RuntimeError('test interruption')):
            with self.assertRaises(RuntimeError):self.change()
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_resource_replacements').fetchone()[0],0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM collection_candidates').fetchone()[0],1)
        self.change()
        with db.get_db() as c:c.execute('DROP TABLE retained_resource_candidates')
        db.init_db()
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM retained_resource_candidates').fetchone()[0],1)
            c.execute("UPDATE retained_resource_candidates SET state='ignored'")
        db.init_db()
        with db.get_db() as c:self.assertEqual(c.execute('SELECT state FROM retained_resource_candidates').fetchone()[0],'ignored')
