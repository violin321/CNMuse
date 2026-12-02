import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import database as db
from app.api import app
from app.security import create_control_session, SESSION_COOKIE_NAME


def seed(conn, prefix=''):
    for name, hash_char in [('source','a'), ('alpha','a'), ('beta','a'), ('fold','b'), ('conflict','c')]:
        code = prefix + name
        magnet = 'magnet:?xt=urn:btih:' + hash_char * 40
        conn.execute('INSERT INTO videos(code,title,actor_name,detail_url,magnet) VALUES(?,?,?,?,?)',
                     (code,'测试作品 '+code,'测试艺人','https://example.invalid/'+code,magnet))
        if name in ('alpha','beta'):
            continue
        conn.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder) VALUES(?,?,'success',?,?)",
                     (code,magnet,'/115/staging/'+code,'/115/library/'+code))
        db.sync_collection_candidates(conn,code,[{'path':p,'name':p,'size':1024} for p in ('one.webm','two.webm')])
        if name != 'source':
            conn.execute("UPDATE videos SET in_emby=1,emby_item_id=?,emby_synced_at='2026-12-01',mdc_status=?,download_status='success' WHERE code=?",
                         (code,'metadata_conflict' if name=='conflict' else 'success',code))


class GroupWorkbenchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(db,'DB_PATH',os.path.join(tmp.name,'test.db')))
        self.enterContext(patch.dict(os.environ, {'CNMUSE_USERNAME':'test','CNMUSE_PASSWORD':'local-only-fixture'}))
        db.init_db()
        with db.get_db() as conn:
            seed(conn)
        self.client = TestClient(app)
        self.client.cookies.set(SESSION_COOKIE_NAME,create_control_session())
        self.url = '/api/videos/source/shared-resource/group'

    def test_fold_requires_reconciliation_and_unblocked_state(self):
        def listing(stage, **params):
            return self.client.get('/api/workbench',params=dict(scope='all',stage=stage,**params)).json()
        self.assertEqual([r['code'] for r in listing('folded')['items']],['fold'])
        self.assertEqual(listing('pending',q='fold')['total'],0)
        self.assertEqual(listing('all',q='fold',reminder='resources')['total'],0)
        self.assertEqual(listing('expanded',q='fold')['total'],1)
        self.assertEqual(listing('attention',q='conflict')['total'],1)
        with db.get_db() as conn:
            conn.execute("UPDATE collection_candidates SET candidate_path='../bad' WHERE video_code='fold' AND name='one.webm'")
        self.assertEqual(listing('attention',q='fold')['items'][0]['stage'],'manual_review')
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET emby_synced_at=NULL WHERE code='fold'")
        self.assertEqual(listing('folded')['total'],0)

    def test_partial_stale_replay_and_conflicting_request_key(self):
        rows = self.client.get(self.url).json()['candidates']
        decisions = []
        for row,code in zip(rows,['alpha','beta']):
            option = next(o for o in row['options'] if o['code']==code)
            decisions.append(dict(source_code='source',resource_id=0,candidate_id=row['id'],target_code=code,revision=option['revision']))
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET title='新标题' WHERE code='beta'")
        body = dict(request_id='fixture-attribution-01',decisions=decisions)
        first = self.client.post(self.url,json=body)
        self.assertEqual(first.status_code,207,first.text)
        self.assertEqual([r['saved'] for r in first.json()['results']],[True,False])
        self.assertEqual(self.client.post(self.url,json=body).json(),first.json())
        self.assertEqual(self.client.post(self.url,json={**body,'decisions':decisions[1:]}).status_code,409)
        self.assertEqual(self.client.post(self.url,json={**body,'request_id':'another-fixture-request'}).status_code,409)
        self.assertEqual(self.client.post(self.url,json={**body,'decisions':[]}).status_code,422)
        with db.get_db() as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT assigned_code FROM collection_candidates WHERE video_code="source" ORDER BY id')],['alpha',None])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0],0)
