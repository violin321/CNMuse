"""Real state and worker seams; no remote I/O or production state."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from app import database as db
from app.jobs import execute_background_job
from app.workbench import list_workbench


class RetiredXChinaJobRegression(unittest.TestCase):
    def test_retired_xchina_jobs_skip_safely(self):
        for job_type in ("xchina_profile", "xchina_screenshot", "cache_xchina_screenshots"):
            with self.subTest(job_type=job_type):
                result = execute_background_job(job_type, {})
                self.assertTrue(result["success"])
                self.assertTrue(result["skipped"])


class StateRegression(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.old=db.DB_PATH;db.DB_PATH=str(self.base/'cnmuse.db')
        self.addCleanup(setattr,db,'DB_PATH',self.old);db.init_db()
        self.taskdb=self.base/'mdc.db'
        with sqlite3.connect(self.taskdb) as c:
            c.execute('CREATE TABLE task(id INTEGER PRIMARY KEY,number TEXT,status INTEGER,source_path TEXT,target_path TEXT,created_at TEXT,started_at TEXT,end_at TEXT,error_message TEXT)')
        self.env=patch.dict(os.environ,{'CNMUSE_MDC_TASK_DB':str(self.taskdb)});self.env.start();self.addCleanup(self.env.stop)
        self.now=datetime.now().astimezone();self.oldtime=(self.now-timedelta(hours=2)).isoformat()

    def video(self,code='hkd69',state='ready_for_mdc',emby=0):
        with db.get_db() as c:
            c.execute('INSERT INTO videos(code,title,detail_url,download_status,mdc_status,in_emby,updated_at) VALUES(?,?,?,\'success\',?,?,?)', (code,'test','https://example.test/video/'+code,state,emby,self.oldtime))

    def task(self,code='hkd69',status=-1,number=None,ended=None,source=None):
        with sqlite3.connect(self.taskdb) as c:
            c.execute('INSERT INTO task(number,status,source_path,target_path,created_at,started_at,end_at,error_message) VALUES(?,?,?,?,?,?,?,?)',
                (number or code,status,source or '/watch/Actor/['+code+']/'+code+'.mp4','/output/'+(number or code)+'.mp4',self.now.isoformat(),self.now.isoformat(),ended or self.now.isoformat(),'元数据校验失败，缺少番号'))

    def state(self,code):
        with db.get_db() as c:return c.execute('SELECT mdc_status FROM videos WHERE code=?',(code,)).fetchone()[0]

    def test_fallback_cleanup_is_not_scrape_success(self):
        self.video(state='fallback_cleaned')
        rows=list_workbench(scope='all',stage='all',q='',actor='',page=1,limit=20)['items']
        self.assertEqual(rows[0]['stage'],'mdc_failed')

    def test_completed_emby_cleanup_keeps_final_completion(self):
        self.video(state='fallback_cleaned',emby=1)
        rows=list_workbench(scope='all',stage='all',q='',actor='',page=1,limit=20)['items']
        self.assertEqual(rows[0]['stage'],'complete')

    def test_real_failed_result_reconciles_stale_waiting_without_media_jobs(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        self.video();self.task()
        with patch('app.cd2_client.CD2Client',side_effect=AssertionError('no media RPC')):
            result=reconcile_mdc_states()
        self.assertEqual(result['mdc_reconciled'],1);self.assertEqual(self.state('hkd69'),'failed')
        with db.get_db() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0],0)

    def test_dry_run_and_existing_protections_unchanged(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        for code,state,emby in [('hkd69','ready_for_mdc',0),('tx1','metadata_conflict',0),('tx2','collection_review',0),('tx3','success',1)]:
            self.video(code,state,emby);self.task(code)
        self.assertEqual(reconcile_mdc_states(dry_run=True)['mdc_reconciled'],0)
        self.assertEqual(self.state('hkd69'),'ready_for_mdc')
        reconcile_mdc_states()
        self.assertEqual(self.state('tx1'),'metadata_conflict');self.assertEqual(self.state('tx2'),'collection_review');self.assertEqual(self.state('tx3'),'success')

    def test_active_publication_and_newer_submission_block_old_failure(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        self.video();self.task()
        with db.get_db() as c:
            c.execute('INSERT OR REPLACE INTO mdc_publish_gate(id,owner_code,acquired_at,updated_at) VALUES(1,\'hkd69\',?,?)',(self.now.isoformat(),self.now.isoformat()))
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)
        with db.get_db() as c:
            c.execute('UPDATE mdc_publish_gate SET owner_code=NULL,acquired_at=NULL WHERE id=1')
            c.execute('INSERT INTO download_tasks(video_code,status,magnet,created_at) VALUES(\'hkd69\',\'success\',\'test\',?)',((self.now+timedelta(minutes=2)).isoformat(),))
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)

    def test_no_prefix_match_or_success_promotion(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        self.video('tx9');self.task('tx90');self.video('hkd69');self.task('hkd69',status=2)
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)
        self.assertEqual(self.state('hkd69'),'ready_for_mdc')

    def test_new_output_wrong_number_is_protected_not_accepted(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        self.video('xjx-0237');self.task('xjx-0237',status=2,number='XJX-0567')
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],1)
        self.assertEqual(self.state('xjx-0237'),'metadata_conflict')

    def test_shared_collection_and_active_jobs_unchanged(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        for code in ['tx11','tx12','tx13','tx14']:
            self.video(code);self.task(code)
        with db.get_db() as c:
            c.execute("UPDATE videos SET magnet=? WHERE code IN ('tx11','tx12')", ('magnet:?xt=urn:btih:'+'a'*40,))
            c.execute("UPDATE videos SET media_type='collection' WHERE code='tx13'")
            c.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('verify_mdc_result',?,'queued',?,?)", (json.dumps({'code':'tx14'}),self.oldtime,self.oldtime))
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)

    def test_newer_running_mdc_task_blocks_old_terminal_result(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        self.video();self.task();self.task(status=1)
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)

    def test_historical_output_does_not_change_current_state(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        self.video();self.task(status=2,number='hkd999')
        old=(self.now-timedelta(days=20)).isoformat()
        with sqlite3.connect(self.taskdb) as c:
            c.execute('UPDATE task SET created_at=?,started_at=?,end_at=?',(old,old,old))
        with db.get_db() as c:
            c.execute('UPDATE videos SET updated_at=?',((self.now-timedelta(days=21)).isoformat(),))
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)

    def test_cd2_initial_read_reports_no_mutation(self):
        from app.cd2_client import CD2Client
        client=CD2Client();client.default_dest="/drive/watch";remote=MagicMock()
        with patch.object(client,'_get_grpc_client',return_value=remote), patch.object(client,'_scan_main_video_candidates',side_effect=RuntimeError('read timeout')):
            result=client.prepare_main_video_for_mdc('/drive/stage/film','hkd69','test')
        self.assertIs(result.get('mutation_attempted'),False)
        remote.MoveFile.assert_not_called();remote.RenameFile.assert_not_called()
        remote.GetSubFiles.side_effect=RuntimeError('read timeout')
        with patch.object(client,'_get_grpc_client',return_value=remote):
            result=client.publish_staged_video('/drive/stage/film','/drive/watch/film','hkd69','test')
        self.assertIs(result.get('mutation_attempted'),False)
        remote.MoveFile.assert_not_called();remote.RenameFile.assert_not_called()

    def test_missing_mdc_db_is_nonfatal(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        with patch.dict(os.environ,{'CNMUSE_MDC_TASK_DB':str(self.base/'not-found')}):
            self.assertFalse(reconcile_mdc_states()['available'])

    def test_recorded_alias_accepted_but_ambiguous_alias_skipped(self):
        from app.mdc_reconciliation import reconcile_mdc_states
        self.video('m70');self.task('mdx-0070',status=2,number='MDX-0070')
        with db.get_db() as c:c.execute("UPDATE videos SET mdc_parser_code='mdx-0070' WHERE code='m70'")
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)
        self.video('mdx-0070');self.task('mdx-0070',status=-1)
        self.assertEqual(reconcile_mdc_states()['mdc_reconciled'],0)

    def test_changed_local_snapshot_is_not_overwritten(self):
        from app import mdc_reconciliation as reconcile
        self.video();self.task()
        original=reconcile._proposals
        def race(*args):
            changes=original(*args)
            with db.get_db() as c:c.execute("UPDATE videos SET mdc_status='collection_review' WHERE code='hkd69'")
            return changes
        with patch.object(reconcile,'_proposals',side_effect=race):
            self.assertTrue(reconcile.reconcile_mdc_states()['deferred'])
        self.assertEqual(self.state('hkd69'),'collection_review')

    def test_prewrite_read_failure_releases_only_own_gate(self):
        from app.mdc_bridge import MDCBridge
        self.video(state='pending');db.set_setting('mdcng_enabled','true')
        with db.get_db() as c:c.execute("INSERT INTO download_tasks(video_code,status,magnet,dest_folder,staging_folder) VALUES('hkd69','success','test','/drive/watch/hkd69','/drive/stage/hkd69')")
        with patch('app.cd2_client.CD2Client') as cls,patch('app.scheduler.request_publish_wakeup'):
            cls.return_value.publish_staged_video.return_value={'success':False,'status':'retry','mutation_attempted':False,'message':'read failed'}
            MDCBridge().scan_and_auto_bridge()
        with db.get_db() as c:
            gate=c.execute('SELECT * FROM mdc_publish_gate WHERE id=1').fetchone()
        self.assertIsNone(gate['owner_code']);self.assertIsNone(gate['last_published_at'])

    def test_uncertain_write_keeps_gate(self):
        from app.mdc_bridge import MDCBridge
        self.video(state='pending');db.set_setting('mdcng_enabled','true')
        with db.get_db() as c:c.execute("INSERT INTO download_tasks(video_code,status,magnet,dest_folder,staging_folder) VALUES('hkd69','success','test','/drive/watch/hkd69','/drive/stage/hkd69')")
        with patch('app.cd2_client.CD2Client') as cls,patch('app.scheduler.request_publish_wakeup'):
            cls.return_value.publish_staged_video.return_value={'success':False,'status':'retry','message':'readback failed'}
            MDCBridge().scan_and_auto_bridge()
        with db.get_db() as c:self.assertEqual(c.execute('SELECT owner_code FROM mdc_publish_gate').fetchone()[0],'hkd69')
