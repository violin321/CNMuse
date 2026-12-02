"""Replay an actual NGi Chinese-slug output through the public integration seams."""
import copy
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import database as db
# Static-asset hashing is outside this API contract. Some local static files
# are lazily hydrated; exclude only that startup walk from this offline test.
_walk = os.walk
_static = str(Path(__file__).resolve().parents[1] / 'app/static')
with patch('os.walk',side_effect=lambda path,*args,**kwargs: iter(()) if os.fspath(path)==_static else _walk(path,*args,**kwargs)):
    from app.api import app
from app.emby_client import EmbyClient
from app.jobs import execute_background_job
from app.mdc_verification import read_completed_mdc_nfo
from app.mdc_identity import callback_identity, source_path_code
from app.mdc_verification import normalize_code, parse_nfo_codes, verify_callback_evidence


FIXTURE = json.loads((Path(__file__).parent / 'fixtures/mdc_percent_slug_actual.json').read_text())


class ActualChineseSlugIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.original_db = db.DB_PATH
        db.DB_PATH = str(self.base / 'cnmuse.db')
        self.addCleanup(setattr, db, 'DB_PATH', self.original_db)
        db.init_db()
        self.code = FIXTURE['case']['expected_code']
        self.row = copy.deepcopy(FIXTURE['row'])
        self.row['metadata'] = json.loads(self.row['metadata'])
        self.output = self.base / 'metadata'
        self.output.mkdir()
        self.task_db = self.base / 'mdc.db'
        with sqlite3.connect(self.task_db) as conn:
            conn.execute('CREATE TABLE task (id INTEGER PRIMARY KEY,status INTEGER,source_path TEXT,target_path TEXT,end_at TEXT)')
            conn.execute('INSERT INTO task VALUES(?,?,?,?,?)', tuple(self.row[k] for k in ('id','status','source_path','target_path','end_at')))
        relative = Path(self.row['target_path']).relative_to('/stage/output').with_suffix('.nfo')
        self.nfo_path = self.output / relative
        self.nfo_path.parent.mkdir(parents=True)
        self.nfo_path.write_text(FIXTURE['nfo_xml'])
        with db.get_db() as conn:
            conn.execute('INSERT INTO videos(code,title,detail_url,mdc_status,download_status,actor_name) VALUES(?,?,?,?,?,?)',
                (self.code, self.row['metadata']['Title'], FIXTURE['case']['detail_url'], 'pending','success',FIXTURE['case']['expected_actor']))
            conn.commit()
        self.env = patch.dict(os.environ, {
            'CNMUSE_USERNAME':'fixture-user','CNMUSE_PASSWORD':'fixture-password',
            'CNMUSE_WEBHOOK_TOKEN':'fixture-callback-token',
            'CNMUSE_MDC_TASK_DB':str(self.task_db),'CNMUSE_MDC_NFO_ROOT':str(self.output),
            'CNMUSE_MDC_TARGET_PREFIX':'/stage/output',
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_actual_completed_row_nfo_callback_and_emby_binding(self):
        text, path = read_completed_mdc_nfo(str(self.task_db),str(self.output),'/stage/output',self.code,self.row['end_at'])
        self.assertEqual((text,path),(FIXTURE['nfo_xml'],str(self.nfo_path.resolve())))
        callback_at = datetime.fromisoformat(self.row['end_at'])
        with patch('app.api.datetime') as clock, patch('app.notifier.Notifier.send_notification',return_value={'success':True}):
            clock.now.return_value=callback_at
            response=self.client.post('/api/webhook/mdcng',headers={'X-CNMuse-Webhook-Token':'fixture-callback-token'},json={
                'number':self.row['number'],'source_path':self.row['source_path'],'status':'success','metadata':self.row['metadata'],
            })
            self.assertEqual(response.status_code,200,response.text)
            self.assertTrue(response.json()['verification_pending'])
            with db.get_db() as conn:
                job=conn.execute("SELECT payload FROM background_jobs WHERE job_type='verify_mdc_result'").fetchone()
                payload=json.loads(job[0])
            verified=execute_background_job('verify_mdc_result',payload)
            self.assertTrue(verified.get('verified'),verified)
        item={'Id':'actual-stage-item','Path':str(Path(self.row['target_path']).with_suffix('.strm')),
              'Name':self.row['number']+' '+self.row['metadata']['Title'],'OriginalTitle':self.row['metadata']['Title']}
        db.set_setting('emby_api_key','fixture-emby-key')
        response=Mock(status_code=200)
        response.json.return_value={'Items':[item],'TotalRecordCount':1}
        with patch('app.emby_client.requests.get',return_value=response):
            result=EmbyClient().sync_all_library_items()
        self.assertTrue(result['success'],result)
        self.assertEqual(result['matched_count'],1)
        with db.get_db() as conn:
            self.assertEqual(tuple(conn.execute('SELECT mdc_status,in_emby,emby_item_id FROM videos WHERE code=?',(self.code,)).fetchone()),
                             ('success',1,'actual-stage-item'))

    def test_explicit_nfo_identity_conflicts_fail_closed(self):
        wrong='%e5%8f%a6%e4%b8%80%e9%83%a8'
        for xml in [
            f'<movie><num>[{self.code}] title</num><website>https://madouqu.com/video/{wrong}/</website></movie>',
            f'<movie><num>TX-9</num><website>{FIXTURE["case"]["detail_url"]}</website></movie>',
            f'<movie><num>[%e9%ad%85%2fTX9] title</num><website>{FIXTURE["case"]["detail_url"]}</website></movie>',
            f'<movie><num>{self.code}</num><website>{FIXTURE["case"]["detail_url"]}?q=tx9</website></movie>',
        ]:
            with self.subTest(xml=xml):
                self.assertEqual(verify_callback_evidence(self.code,xml).status,'conflict')
        self.assertEqual(parse_nfo_codes(FIXTURE['nfo_xml']),(self.code,))
        self.assertEqual(verify_callback_evidence(self.code,'<movie><num>E9</num></movie>',aliases=['E9']).status,'conflict')
        for bad in ['%E9','%74x9','%25e9%25ad%2585','%e9%ad%85%2fTX9','%e9%ad%85?TX9','%e9%ad%85%5cTX9',
                    '%e9%ad%85%54x9','魅%54x9']:
            with self.subTest(bad=bad):
                self.assertEqual(normalize_code(bad),'')
                with self.assertRaises(ValueError):
                    callback_identity({'number':bad,'source_path':self.row['source_path']})

    def test_wrong_source_slug_and_unknown_callback_leave_state_untouched(self):
        wrong='%e5%8f%a6%e4%b8%80%e9%83%a8'
        headers={'X-CNMuse-Webhook-Token':'fixture-callback-token'}
        for body,status in [
            ({'number':f'[{wrong}] title','source_path':self.row['source_path'],'status':'success'},409),
            ({'number':wrong,'status':'success'},404),
            ({'number':'E9','source_path':self.row['source_path'],'status':'success'},409),
            ({'title':self.row['metadata']['Title'],'source_path':'/watch/title.mp4','status':'success'},422),
        ]:
            with self.subTest(body=body):
                result=self.client.post('/api/webhook/mdcng',headers=headers,json=body)
                self.assertEqual(result.status_code,status,result.text)
        # A Chinese title in a path, without an explicit encoded/bracket slug,
        # is insufficient to claim the work despite matching its display title.
        self.assertIsNone(callback_identity({'source_path':'/watch/'+self.row['metadata']['Title']+'.mp4'})[0])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE code=?',(self.code,)).fetchone()[0],'pending')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0],0)

    def test_completed_task_does_not_accept_conflicting_or_malformed_source_paths(self):
        wrong='%e5%8f%a6%e4%b8%80%e9%83%a8'
        for source in [
            f'/watch/[{self.code}] title/[{wrong}] title.mp4',
            f'/watch/[{self.code}] title/TX-9.mp4',
            f'/watch/[{self.code}%2f] title.mp4',
            '/watch/'+self.row['metadata']['Title']+'.mp4',
        ]:
            with self.subTest(source=source):
                with sqlite3.connect(self.task_db) as conn:
                    conn.execute('UPDATE task SET source_path=?',(source,))
                self.assertEqual(read_completed_mdc_nfo(str(self.task_db),str(self.output),'/stage/output',self.code,self.row['end_at']),(None,None))

    def test_multipart_output_preserves_malformed_identity_as_conflict(self):
        target='/stage/output/part2.mp4'
        with sqlite3.connect(self.task_db) as conn:
            conn.execute('INSERT INTO task VALUES(3,2,?,?,?)',(self.row['source_path'],target,self.row['end_at']))
        (self.output/'part2.nfo').write_text('<movie><num>[%e9%ad%85%2f] bad</num><website>'+FIXTURE['case']['detail_url']+'</website></movie>')
        xml,_=read_completed_mdc_nfo(str(self.task_db),str(self.output),'/stage/output',self.code,self.row['end_at'])
        self.assertEqual(verify_callback_evidence(self.code,xml).status,'conflict')

    def test_emby_requires_matching_explicit_parent_stem_and_nonconflicting_names(self):
        db.set_setting('emby_api_key','fixture-emby-key')
        with db.get_db() as conn:
            conn.execute('UPDATE videos SET mdc_parser_code=? WHERE code=?',('E9',self.code))
            conn.commit()
        right=str(Path(self.row['target_path']).with_suffix('.strm'))
        wrong='%e5%8f%a6%e4%b8%80%e9%83%a8'
        cases=[
            {'Path':right,'Name':f'[{wrong}] wrong'},
            {'Path':right,'Name':'TX-9 wrong'},
            {'Path':str(Path(right).with_name(f'[{wrong}] wrong.strm')),'Name':self.row['metadata']['Title']},
            {'Path':'/movie/'+self.row['metadata']['Title']+'/'+self.row['metadata']['Title']+'.strm','Name':self.row['metadata']['Title']},
            {'Path':right.replace(self.code.upper(),self.code.upper()+'%2F'),'Name':self.row['metadata']['Title']},
            {'Path':'/movie/E9/E9.strm','Name':self.row['number']},
            {'Path':'/movie/E9/E9.strm','Name':'E9 unrelated'},
        ]
        for i,item in enumerate(cases):
            with self.subTest(item=item):
                response=Mock(status_code=200)
                response.json.return_value={'Items':[dict(item,Id=str(i))],'TotalRecordCount':1}
                with patch('app.emby_client.requests.get',return_value=response):
                    self.assertEqual(EmbyClient().check_item_in_library(self.code),{'in_library':False})
                    synced=EmbyClient().sync_all_library_items()
                self.assertTrue(synced['success'])
                self.assertEqual(synced['matched_count'],0)

    def test_ascii_callback_source_nfo_and_emby_keep_normal_percent_in_titles(self):
        self.assertEqual(normalize_code('[TX88] 中文100%'),'tx88')
        self.assertEqual(source_path_code('/watch/[TX88] 中文100%.mp4'),'tx88')
        self.assertEqual(callback_identity({'number':'[TX88] 中文100%',
            'source_path':'/watch/[TX88] 中文100%.mp4'})[0],'tx88')
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos(code,title,detail_url,mdc_status) VALUES('tx88','中文100%','https://madouqu.com/video/tx88/','pending')")
            conn.commit()
        with patch.dict(os.environ,{'CNMUSE_MDC_TASK_DB':'','CNMUSE_MDC_NFO_ROOT':'','CNMUSE_MDC_TARGET_PREFIX':''}), \
             patch('app.notifier.Notifier.send_notification',return_value={'success':True}):
            response=self.client.post('/api/webhook/mdcng',headers={'X-CNMuse-Webhook-Token':'fixture-callback-token'},json={
                'number':'[TX88] 中文100%','source_path':'/watch/[TX88] 中文100%.mp4','status':'success',
                'nfo':'<movie><num>TX88</num><sorttitle>[TX88] 中文100%</sorttitle><website>https://madouqu.com/video/tx88/</website></movie>',
            })
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(response.json().get('verified'),response.text)
        db.set_setting('emby_api_key','fixture-emby-key')
        for name in ['TX88 中文100%','中文100%','100% 中文片名']:
            with self.subTest(name=name):
                reply=Mock(status_code=200)
                reply.json.return_value={'Items':[{'Id':'ascii-percent','Name':name,
                    'OriginalTitle':'本片完成100%','Path':'/movies/TX88/TX88.strm'}],'TotalRecordCount':1}
                with patch('app.emby_client.requests.get',return_value=reply):
                    self.assertEqual(EmbyClient().check_item_in_library('tx88')['item_id'],'ascii-percent')
                    self.assertEqual(EmbyClient().sync_all_library_items()['matched_count'],1)

    def test_api_chinese_literal_hyphen_is_exact_and_ascii_e9_alias_is_ignored(self):
        hyphen=self.code+'-part'
        with db.get_db() as conn:
            conn.execute('UPDATE videos SET mdc_parser_code=? WHERE code=?',('E9',self.code))
            conn.execute('INSERT INTO videos(code,title,detail_url,mdc_status) VALUES(?,?,?,?)',
                (hyphen,'explicit slug','https://madouqu.com/video/'+hyphen+'/','pending'))
            conn.commit()
        headers={'X-CNMuse-Webhook-Token':'fixture-callback-token'}
        rejected=self.client.post('/api/webhook/mdcng',headers=headers,json={'number':'E9','status':'success'})
        self.assertEqual(rejected.status_code,404,rejected.text)
        with patch.dict(os.environ,{'CNMUSE_MDC_TASK_DB':'','CNMUSE_MDC_NFO_ROOT':'','CNMUSE_MDC_TARGET_PREFIX':''}), \
             patch('app.notifier.Notifier.send_notification',return_value={'success':True}):
            accepted=self.client.post('/api/webhook/mdcng',headers=headers,json={
                'number':hyphen.upper(),'status':'success',
                'metadata':{'Number':hyphen,'Website':'https://madouqu.com/video/'+hyphen+'/'},
            })
        self.assertEqual(accepted.status_code,200,accepted.text)
        self.assertTrue(accepted.json().get('verified'),accepted.text)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE code=?',(hyphen,)).fetchone()[0],'success')
            self.assertEqual(conn.execute('SELECT mdc_status FROM videos WHERE code=?',(self.code,)).fetchone()[0],'pending')
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM background_jobs WHERE job_type='verify_mdc_result'").fetchone()[0],0)


if __name__ == '__main__':
    unittest.main()
