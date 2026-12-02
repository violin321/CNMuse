"""A reviewed supplement only reaches files after its own pinned confirmation."""
import copy
from datetime import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import database as db
from app import supplement_publication as publication
from app import supplemental_resources as supplements
from app.api import app
from app.cd2_client import CD2Client
from app.emby_client import EmbyClient
from app.security import SESSION_COOKIE_NAME, create_control_session
from app.source_resources import sync_source_links


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040X}'


class SupplementPublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.before_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'cd2_staging_folder': '/115/staging/{code}', 'cd2_dest_folder': '/115/watch/{code}'})
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            video_id = conn.execute("""INSERT INTO videos(code,title,detail_url,magnet,in_emby,emby_item_id,mdc_status,download_status)
                VALUES('test1','Neutral','https://example.test/test1',?,1,'old-item','success','success')""", (magnet(1),)).lastrowid
            sync_source_links(conn, video_id, [magnet(1),magnet(2),magnet(3)])
            self.batch_id = conn.execute("""INSERT INTO supplement_batches(video_id,root,dest_folder,state,base_identity,created_at,updated_at)
                VALUES(?,'/115/staging/test1--supplement-abc','/115/watch/test1','reviewed',?,?,?)""", (video_id,CD2Client.magnet_identity(magnet(1)),now,now)).lastrowid
            self.refs = []
            for index, link in enumerate(conn.execute('SELECT * FROM video_source_links WHERE video_id=? ORDER BY id', (video_id,)).fetchall()[1:]):
                member_id = conn.execute("""INSERT INTO supplement_members(batch_id,link_id,identity,magnet,staging_folder,status,decision,selected_paths,created_at,updated_at)
                    VALUES(?,?,?,?,?,'success','parts','["same.mp4"]',?,?)""", (self.batch_id,link['id'],link['identity'],link['magnet'],f'/115/staging/test1--supplement-abc/r{index}',now,now)).lastrowid
                self.refs.append({'member_id':member_id,'path':'same.mp4'})
            self.video_id = video_id
        self.anchor = {'main':{'id':video_id,'code':'test1','magnet':magnet(1)}, 'paths':['/115/final/test1/test1.mp4'],
                       'proof':{'nfos':{'/host/final/test1/test1.mp4':{'size':80,'sha256':'a'*64}}}}
        self.patches = [
            patch.object(publication, '_anchor', side_effect=lambda _code: copy.deepcopy(self.anchor)),
            patch.object(publication, '_mdc_sources', return_value=[{'host':'/host/final/test1/test1.mp4','cloud':'/115/final/test1/test1.mp4'}]),
            patch.object(CD2Client, 'inspect_main_video_candidates', return_value={'success':True,'candidates':[{'path':'same.mp4','size':220_000_000}]}),
            patch.object(EmbyClient, 'get_item_paths', return_value={'Id':'old-item','Path':'/emby/test1/test1.strm'}),
            patch('app.publication_sidecars.build_sidecars', return_value={'reusable_template':{'fixture':True}}),
            patch('app.publication_sidecars.validate_sidecars', return_value=None),
            patch('app.publication_sidecars.publish_sidecars', return_value={'success':True}),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        db.DB_PATH = self.before_path
        self.tmp.cleanup()

    @staticmethod
    def tokens(_cd2, paths):
        return [{'path':path, 'size':80 if path.endswith('.nfo') else 200_000_000 if '/final/' in path else 220_000_000,
                 'hashes':['HASH:' + path], 'id':'id:' + path} for path in paths]

    def prepare(self, kind='supplement', layout='parts', refs=None):
        with patch('app.published_file_ops.inspect_files', side_effect=self.tokens):
            return publication.prepare('test1', batch_id=self.batch_id, revision=supplements.snapshot('test1')['revision'],
                selected=self.refs if refs is None else refs, kind=kind, layout=layout)['publication']

    def business(self):
        with db.get_db() as conn:
            return {table:[tuple(row) for row in conn.execute('SELECT * FROM ' + table)] for table in ('videos','download_tasks','supplement_members','supplement_batches')}

    def test_read_only_plan_preserves_order_metadata_and_original(self):
        before = self.business()
        plan = self.prepare(refs=list(reversed(self.refs)))
        self.assertEqual(plan['state'], 'draft')
        manifest = plan['manifest']
        self.assertEqual([row['member_id'] for row in manifest['selection']], [row['member_id'] for row in reversed(self.refs)])
        self.assertTrue(manifest['video_targets'][0].endswith('-cd1.mp4'))
        self.assertEqual(len(manifest['sources']), 2)  # sidecars are local, never guessed in CD2
        self.assertEqual(manifest['expected_emby_paths'][0], '/emby/test1/' + manifest['video_targets'][0].rsplit('/',1)[-1].replace('.mp4','.strm'))
        self.assertEqual(self.business(), before)
        self.assertEqual(self.prepare(refs=list(reversed(self.refs)))['id'], plan['id'])

    def test_unreviewed_or_unapproved_file_never_becomes_plan(self):
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_batches SET state='review'")
        with self.assertRaisesRegex(ValueError, '审核'):
            self.prepare()
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_batches SET state='reviewed'")
        with self.assertRaisesRegex(ValueError, '审核|候选'):
            self.prepare(refs=[{**self.refs[0],'path':'not-approved.mp4'},self.refs[1]])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM supplement_publications').fetchone()[0],0)

    def test_stale_review_and_changed_physical_size_rejected(self):
        revision = supplements.snapshot('test1')['revision']
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_members SET note='changed'")
        with self.assertRaisesRegex(ValueError, '变化'):
            publication.prepare('test1',batch_id=self.batch_id,revision=revision,selected=self.refs,kind='supplement',layout='parts')
        def changed(cd2, paths):
            result = self.tokens(cd2, paths)
            for item in result:
                if '/r0/' in item['path']:
                    item['size'] += 1
            return result
        with patch('app.published_file_ops.inspect_files', side_effect=changed):
            with self.assertRaisesRegex(ValueError, '变化'):
                publication.prepare('test1',batch_id=self.batch_id,revision=supplements.snapshot('test1')['revision'],selected=self.refs,kind='supplement',layout='parts')

    def test_confirmation_queue_is_explicit_and_idempotent(self):
        plan = self.prepare()
        with self.assertRaisesRegex(ValueError,'明确'):
            publication.queue('test1',plan['id'],plan['revision'],False)
        first = publication.queue('test1',plan['id'],plan['revision'],True)
        second = publication.queue('test1',plan['id'],plan['revision'],True)
        self.assertEqual(first['job_id'],second['job_id'])
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0],1)
            from app.source_resources import _assert_idle
            with self.assertRaisesRegex(ValueError,'发布'):
                _assert_idle(conn,'test1')

    def test_plan_cannot_be_queued_after_main_or_review_changes(self):
        plan = self.prepare()
        self.anchor['paths'] = ['/115/final/test1/new.mp4']
        with self.assertRaisesRegex(ValueError,'变化'):
            publication.queue('test1',plan['id'],plan['revision'],True)
        self.anchor['paths'] = ['/115/final/test1/test1.mp4']
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_members SET note='new review'")
        with self.assertRaisesRegex(ValueError,'审核已变化'):
            publication.queue('test1',plan['id'],plan['revision'],True)

    def test_execute_addition_commits_files_but_does_not_claim_library(self):
        before = self.business()
        plan = self.prepare()
        publication.queue('test1',plan['id'],plan['revision'],True)
        def publish(_cd2, **kwargs):
            kwargs['checkpoint']({'phase':'installed','files':['bound']})
            return {'success':True}
        with patch('app.published_file_ops.publish_files',side_effect=publish) as write, patch.object(EmbyClient,'refresh_library',return_value={'success':True}) as refresh:
            result = publication.execute('test1',plan['id'])
            self.assertTrue(result['library_pending'])
            self.assertTrue(publication.execute('test1',plan['id'])['success'])
            self.assertEqual(write.call_count,1)
            refresh.assert_called_once()
        self.assertEqual(self.business(),before)
        with db.get_db() as conn:
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'files_published')

    def test_replacement_receives_old_files_and_publishes_new_primary_pointer(self):
        plan = self.prepare(kind='replace',layout='single',refs=self.refs[:1])
        self.assertEqual(plan['manifest']['video_targets'], ['/115/final/test1/test1.mp4'])
        self.assertEqual(len(plan['manifest']['sources']),1)  # existing verified NFO is retained
        publication.queue('test1',plan['id'],plan['revision'],True)
        with patch('app.published_resource_swap.replace_files',return_value={'success':True}) as replace, patch.object(EmbyClient,'refresh_library',return_value={'success':True}):
            publication.execute('test1',plan['id'])
        self.assertEqual(replace.call_args.kwargs['old_files'],plan['manifest']['old_files'])
        self.assertIn('retained-original-',replace.call_args.kwargs['archive_root'])
        with db.get_db() as conn:
            self.assertEqual(publication.active_primary_paths(conn,self.video_id),plan['manifest']['video_targets'])

    def test_uncertain_write_stops_and_requires_explicit_resume(self):
        plan = self.prepare()
        publication.queue('test1',plan['id'],plan['revision'],True)
        def uncertain(_cd2,**kwargs):
            kwargs['checkpoint']({'phase':'copy_started'})
            return {'success':False,'status':'unknown'}
        with patch('app.published_file_ops.publish_files',side_effect=uncertain) as write:
            self.assertFalse(publication.execute('test1',plan['id'])['success'])
            with self.assertRaisesRegex(ValueError,'核查'):
                publication.execute('test1',plan['id'])
            self.assertEqual(write.call_count,1)
        with db.get_db() as conn:
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'needs_review')

    def test_exact_media_paths_confirm_supplement_without_hiding_unknown_duplicates(self):
        plan = self.prepare()
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published'")
            expected = plan['manifest']['expected_emby_paths']
            original = {'Id':'old-item','Path':'/emby/test1/test1.strm','Name':'test1'}
            extras = [{'Id':f'new-{n}','Path':path,'Name':'test1'} for n,path in enumerate(expected)]
            unknown = {'Id':'unknown','Path':'/other/test1.strm','Name':'test1'}
            self.assertEqual(publication.approved_library_items(conn,self.video_id,[original,*extras,unknown]),[original,unknown])
            publication.reconcile_library(conn,[original,*extras])
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'library_confirmed')
            publication.reconcile_library(conn,[original])
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'files_published')

    def test_old_cached_replacement_path_is_insufficient(self):
        plan = self.prepare(kind='replace',layout='single',refs=self.refs[:1])
        path = plan['manifest']['expected_emby_paths'][0]
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published'")
            publication.reconcile_library(conn,[{'Id':'old-item','Path':path}])
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'files_published')
            publication.reconcile_library(conn,[{'Id':'old-item','Path':path,'MediaSources':[{'Id':'new-source','Path':path,'Size':220_000_000}]}])
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'library_confirmed')

    def test_emby_grouped_versions_preserve_original_binding(self):
        plan = self.prepare(layout='single',refs=self.refs[:1])
        supplemental_path = plan['manifest']['expected_emby_paths'][0]
        item = {'Id':'old-item','Path':supplemental_path,'Name':'test1', 'MediaSources':[
            {'Id':'main','Path':'/emby/test1/test1.strm'}, {'Id':'new','Path':supplemental_path}]}
        db.update_settings({'emby_server_url':'http://emby.test','emby_api_key':'local-test-key'})
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published'")
        class Response:
            status_code = 200
            def json(self):
                return {'Items':[item], 'TotalRecordCount':1}
        with patch('app.emby_client.requests.get',return_value=Response()):
            self.assertTrue(EmbyClient().sync_all_library_items()['success'])
        with db.get_db() as conn:
            video = conn.execute('SELECT in_emby,emby_item_id FROM videos').fetchone()
            self.assertEqual(tuple(video),(1,'old-item'))
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'library_confirmed')

    def test_restart_preserves_journal_and_does_not_replay(self):
        plan = self.prepare()
        publication.queue('test1',plan['id'],plan['revision'],True)
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='publishing',journal='{\"copy\":\"started\"}'")
            conn.execute("UPDATE background_jobs SET status='running'")
        db.recover_stale_background_jobs()
        with db.get_db() as conn:
            record = publication._row(conn,'test1',plan['id'])
            self.assertEqual(record['state'],'needs_review')
            self.assertEqual(record['journal'],{'copy':'started'})
            self.assertEqual(conn.execute('SELECT status FROM background_jobs').fetchone()[0],'failed')

    def test_host_media_sources_prove_all_parts_and_preserve_grouped_main(self):
        original_host = '/host/final/test1/test1.mp4'
        with patch.object(EmbyClient, 'get_item_paths', return_value={
                'Id':'old-item', 'Path':'/emby/test1/test1.strm',
                'MediaSources':[{'Id':'original','Path':original_host}]}):
            plan = self.prepare()
        media = plan['manifest']['expected_media_paths']
        self.assertEqual(plan['manifest']['original_media_paths'], [original_host])
        grouped = {'Id':'old-item', 'Path':plan['manifest']['expected_emby_paths'][0],
                   'MediaSources':[{'Id':'original','Path':original_host},
                                   {'Id':'cd1','Path':media[0]}, {'Id':'cd2','Path':media[1]}]}
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published'")
            publication.reconcile_library(conn, [grouped])
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'library_confirmed')
            retained = publication.approved_library_items(conn,self.video_id,[grouped])
            self.assertEqual(len(retained),1)
            self.assertEqual(retained[0]['Id'],'old-item')
            incomplete = copy.deepcopy(grouped)
            incomplete['MediaSources'].pop()
            publication.reconcile_library(conn, [incomplete])
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'files_published')

    def test_replacement_host_sources_update_the_primary_binding(self):
        with patch.object(EmbyClient, 'get_item_paths', return_value={
                'Id':'old-item', 'Path':'/emby/test1/test1.strm',
                'MediaSources':[{'Id':'original','Path':'/host/final/test1/test1.mp4'}]}):
            plan = self.prepare(kind='replace')
        sources = [{'Id':f'cd{index}', 'Path':path, 'Size':220_000_000}
                   for index,path in enumerate(plan['manifest']['expected_media_paths'])]
        grouped = {'Id':'new-item', 'Path':plan['manifest']['expected_emby_paths'][0], 'MediaSources':sources}
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published'")
            publication.reconcile_library(conn, [grouped])
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'library_confirmed')
            self.assertEqual(publication.replacement_library_item(conn,self.video_id,[grouped]),'new-item')

    def test_history_batch_stays_available_after_new_batch(self):
        with db.get_db() as conn:
            conn.execute("""INSERT INTO supplement_batches(video_id,root,dest_folder,base_identity,created_at,updated_at)
                SELECT video_id,root||'-new',dest_folder,base_identity,created_at,updated_at FROM supplement_batches""")
        result = publication.listing('test1',self.batch_id)
        self.assertEqual(len(result['batches']),2)
        self.assertEqual(result['supplements']['batch']['id'],self.batch_id)

    def test_restart_before_first_file_checkpoint_can_be_resumed(self):
        plan = self.prepare()
        queued = publication.queue('test1',plan['id'],plan['revision'],True)
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET status='running' WHERE id=?", (queued['job_id'],))
        db.recover_stale_background_jobs()
        with db.get_db() as conn:
            self.assertEqual(publication._row(conn,'test1',plan['id'])['state'],'needs_review')
        resumed = publication.queue('test1',plan['id'],plan['revision'],True,resume=True)
        self.assertNotEqual(resumed['job_id'],queued['job_id'])

    def test_queue_intent_without_job_receipt_is_repaired_on_confirmation(self):
        plan = self.prepare()
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='queued'")
        queued = publication.queue('test1',plan['id'],plan['revision'],True)
        self.assertGreater(queued['job_id'],0)

    def test_api_requires_auth_and_explicit_validated_confirmation(self):
        with patch.dict(os.environ,{'CNMUSE_USERNAME':'qa','CNMUSE_PASSWORD':'local-test-only-password'}):
            client = TestClient(app)
            self.assertEqual(client.get('/api/videos/test1/supplement-publications').status_code,401)
            client.cookies.set(SESSION_COOKIE_NAME,create_control_session())
            self.assertEqual(client.post('/api/videos/test1/supplement-publications/plan',json={'selected':[]}).status_code,422)
            plan = self.prepare()
            endpoint = '/api/videos/test1/supplement-publications/' + plan['id'] + '/confirm'
            self.assertEqual(client.post(endpoint,json={'revision':plan['revision']}).status_code,409)
            response = client.post(endpoint,json={'revision':plan['revision'],'confirmed':True})
            self.assertEqual(response.status_code,200,response.text)
            client.close()
