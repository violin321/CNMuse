"""HTTP plan/confirmation -> durable worker -> real file helpers, on a fake CD2.

The verified-original metadata boundary is a fixed fixture. No CD2, MDC, Emby,
network, scheduler, or user media is contacted by these tests.
"""
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app.api import app
from app import database as db
from app import supplemental_resources as supplements
from app import supplement_publication as publication
from app import publication_sidecars as sidecars
from app.cd2_client import CD2Client
from app.emby_client import EmbyClient
from app.jobs import process_one_background_job
from app.security import SESSION_COOKIE_NAME, create_control_session

import test_supplement_publication as fixture
import test_published_resource_swap as file_fixture


def file_token(letter, size):
    return {'size': size, 'hashes': [letter.upper() * 40], 'id': 'id-' + letter}


class SupplementPublicationIntegratedTests(unittest.TestCase):
    def setUp(self):
        fixture.SupplementPublicationTests.setUp(self)
        # Unit fixtures isolate sidecars. Here both planning and publication use
        # the real filesystem module against one temporary ro/rw mount view.
        for item in list(self.patches):
            if item.attribute in {'build_sidecars', 'publish_sidecars', 'validate_sidecars'}:
                item.stop()
                self.patches.remove(item)
        self.local_root = Path(self.tmp.name).resolve() / 'output'
        self.local_data = Path(self.tmp.name).resolve() / 'data'
        (self.local_root / 'test1').mkdir(parents=True)
        self.local_data.mkdir()
        self.old_nfo = self.local_root / 'test1/test1.nfo'
        self.old_strm = self.local_root / 'test1/test1.strm'
        self.poster = self.local_root / 'test1/poster.jpg'
        self.nfo_bytes = b'<movie><num>TEST1</num><title>Original metadata</title></movie>'
        self.strm_bytes = b'/host/final/test1/test1.mp4\n'
        self.old_nfo.write_bytes(self.nfo_bytes)
        self.old_strm.write_bytes(self.strm_bytes)
        self.poster.write_bytes(b'original-poster')
        self.anchor['mappings'] = [{'host':'/host/final/test1/test1.mp4','cloud':'/115/final/test1/test1.mp4'}]
        self.anchor['proof'] = {
            'settings':[str(Path(self.tmp.name).resolve() / 'mdc.db'),str(self.local_root),'/host/final'],
            'nfos':{'/host/final/test1/test1.mp4':{
                'path':str(self.old_nfo),'size':len(self.nfo_bytes),'sha256':hashlib.sha256(self.nfo_bytes).hexdigest()}}}
        self.sidecar_env = patch.dict(os.environ, {'CNMUSE_MDC_NFO_ROOT':str(self.local_root),
            'CNMUSE_PUBLICATION_OUTPUT_ROOT':str(self.local_root),'DATA_DIR':str(self.local_data)})
        self.sidecar_env.start()
        self.before_local = self.local_snapshot()
        self.cloud = file_fixture.LocalCloud()
        self.cloud.install_prefix = '/115/final/'
        self.old_path = '/115/final/test1/test1.mp4'
        self.stage = '/115/staging/test1--supplement-abc'
        self.source_paths = [self.stage + '/r0/same.mp4', self.stage + '/r1/same.mp4']
        self.cloud.directories = {'/115', '/115/final', '/115/final/test1', '/115/staging',
                                  self.stage, self.stage + '/r0', self.stage + '/r1'}
        self.cloud.files = {self.old_path: file_token('a', 200_000_000), self.source_paths[0]: file_token('d', 220_000_000),
                            self.source_paths[1]: file_token('e', 220_000_000)}
        with db.get_db() as conn:
            conn.execute("""INSERT INTO download_tasks(video_id,video_code,video_title,magnet,dest_folder,status,downloader)
                VALUES(?,'test1','Neutral',?,'/115/watch/test1','success','cd2')""", (self.video_id, fixture.magnet(1)))
        self.grpc_patch = patch.object(CD2Client, '_get_grpc_client', return_value=self.cloud)
        self.grpc_patch.start()
        self.refresh_patch = patch.object(EmbyClient, 'refresh_library', return_value={'success': True})
        self.refresh = self.refresh_patch.start()
        self.mdc_single_patch = patch.object(CD2Client, 'publish_staged_video', side_effect=AssertionError('No MDC publisher'))
        self.mdc_single = self.mdc_single_patch.start()
        self.mdc_parts_patch = patch.object(CD2Client, 'publish_staged_parts', side_effect=AssertionError('No MDC publisher'))
        self.mdc_parts = self.mdc_parts_patch.start()
        self.offline_patch = patch.object(CD2Client, 'add_offline_task', side_effect=AssertionError('No new offline submission'))
        self.offline = self.offline_patch.start()
        self.auth_patch = patch.dict(os.environ, {'CNMUSE_USERNAME': 'qa-integrated',
                                                 'CNMUSE_PASSWORD': 'local-integrated-only-password'})
        self.auth_patch.start()
        self.client = TestClient(app)
        self.client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
        self.before_business = self.business()

    def tearDown(self):
        self.client.close()
        for value in (self.auth_patch, self.offline_patch, self.mdc_parts_patch, self.mdc_single_patch, self.sidecar_env,
                      self.refresh_patch, self.grpc_patch):
            value.stop()
        fixture.SupplementPublicationTests.tearDown(self)

    def business(self):
        return fixture.SupplementPublicationTests.business(self)

    def local_snapshot(self):
        return {str(path.relative_to(self.local_root)):path.read_bytes()
                for path in self.local_root.rglob('*') if path.is_file()}

    def assert_sidecars(self, plan):
        for target in plan['manifest']['video_targets']:
            relative = PurePosixPath(target).relative_to('/115/final')
            host = PurePosixPath('/host/final') / relative
            self.assertEqual((self.local_root / str(relative.with_suffix('.nfo'))).read_bytes(),self.nfo_bytes)
            self.assertEqual((self.local_root / str(relative.with_suffix('.strm'))).read_bytes(),(str(host)+'\n').encode())
            self.assertNotIn(str(PurePosixPath(target).with_suffix('.nfo')),self.cloud.files)
        self.assertEqual(self.record(plan)['journal']['sidecars']['phase'],'published')

    def plan(self, kind='supplement', layout='single', selected=None):
        payload = {'batch_id': self.batch_id, 'revision': supplements.snapshot('test1')['revision'],
                   'selected': self.refs[:1] if selected is None else selected, 'kind': kind, 'layout': layout}
        response = self.client.post('/api/videos/test1/supplement-publications/plan', json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.cloud.calls, [])  # generating a review is read-only
        self.assertEqual(self.local_snapshot(),self.before_local)
        self.assertEqual(self.business(), self.before_business)
        return response.json()['publication']

    def confirm(self, plan, *, resume=False):
        endpoint = '/api/videos/test1/supplement-publications/' + plan['id'] + ('/resume' if resume else '/confirm')
        response = self.client.post(endpoint, json={'revision': plan['revision'], 'confirmed': True})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def record(self, plan):
        with db.get_db() as conn:
            return publication._row(conn, 'test1', plan['id'])

    def assert_services_and_original_bookkeeping_preserved(self):
        self.assertEqual(self.business(), self.before_business)
        self.mdc_single.assert_not_called()
        self.mdc_parts.assert_not_called()
        self.offline.assert_not_called()
        self.assertEqual(self.old_nfo.read_bytes(),self.nfo_bytes)
        self.assertEqual(self.poster.read_bytes(),b'original-poster')
        for index, path in enumerate(self.source_paths):
            self.assertEqual(self.cloud.files[path], file_token('d' if index == 0 else 'e', 220_000_000))
        self.assertTrue(all(call[3] == 2 for call in self.cloud.calls if call[0] in {'copy', 'move'}))

    def test_single_companion_requires_confirmation_then_copies_video_and_local_sidecars(self):
        plan = self.plan()
        endpoint = '/api/videos/test1/supplement-publications/' + plan['id'] + '/confirm'
        self.assertEqual(self.client.post(endpoint, json={'revision': plan['revision']}).status_code, 409)
        first, second = self.confirm(plan), self.confirm(plan)
        self.assertEqual(first['job_id'], second['job_id'])
        outcome = process_one_background_job()
        self.assertTrue(outcome['success'], outcome)
        manifest = plan['manifest']
        target = manifest['video_targets'][0]
        self.assertNotEqual(target, self.old_path)
        self.assertEqual(self.cloud.files[target]['hashes'], file_token('d', 220_000_000)['hashes'])
        self.assertEqual(self.cloud.files[self.old_path], file_token('a', 200_000_000))
        self.assert_sidecars(plan)
        self.assertEqual(self.old_strm.read_bytes(),self.strm_bytes)
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'copy']), 1)
        self.assertEqual(self.record(plan)['state'], 'files_published')
        self.refresh.assert_called_once()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_replace_single_original_with_two_parts_archives_old_then_installs_complete_set(self):
        plan = self.plan(kind='replace', layout='parts', selected=self.refs)
        self.confirm(plan)
        outcome = process_one_background_job()
        self.assertTrue(outcome['success'], outcome)
        manifest = plan['manifest']
        self.assertEqual(len(manifest['video_targets']), 2)
        self.assertNotIn(self.old_path, self.cloud.files)
        self.assertEqual(self.cloud.files[manifest['archive_root'] + '/test1.mp4'], file_token('a', 200_000_000))
        for index, path in enumerate(manifest['video_targets']):
            self.assertEqual(self.cloud.files[path]['hashes'], file_token('d' if index == 0 else 'e', 220_000_000)['hashes'])
        self.assert_sidecars(plan)
        self.assertFalse(self.old_strm.exists())
        self.assertEqual((self.local_data / 'publication-retained' / plan['id'] / 'old-001.strm').read_bytes(),self.strm_bytes)
        self.assertEqual((self.local_data / 'publication-retained' / plan['id'] / 'template.strm').read_bytes(),self.strm_bytes)
        archive_index = next(index for index, call in enumerate(self.cloud.calls) if call[0] == 'move' and call[1] == self.old_path)
        copies = [index for index, call in enumerate(self.cloud.calls) if call[0] == 'copy']
        self.assertEqual(len(copies), 2)
        self.assertLess(max(copies), archive_index)
        self.assertEqual(self.record(plan)['journal']['replacement']['phase'], 'replaced')
        with db.get_db() as conn:
            self.assertEqual(publication.active_primary_paths(conn, self.video_id), manifest['video_targets'])
        self.refresh.assert_called_once()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_cross_link_supplement_parts_keep_operator_order_despite_same_basenames(self):
        plan = self.plan(layout='parts', selected=list(reversed(self.refs)))
        self.confirm(plan)
        outcome = process_one_background_job()
        self.assertTrue(outcome['success'], outcome)
        targets = plan['manifest']['video_targets']
        self.assertEqual([self.cloud.files[path]['hashes'] for path in targets],
                         [file_token('e', 220_000_000)['hashes'], file_token('d', 220_000_000)['hashes']])
        self.assertEqual(self.cloud.files[self.old_path], file_token('a', 200_000_000))
        self.assertEqual(self.record(plan)['state'], 'files_published')
        self.assert_sidecars(plan)
        self.refresh.assert_called_once()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_completed_copy_timeout_waits_for_manual_resume_and_only_reads_its_receipt(self):
        plan = self.plan(layout='parts', selected=self.refs)
        self.confirm(plan)
        self.cloud.raise_on = 'copy-after'
        failed = process_one_background_job()
        self.assertFalse(failed['success'])
        record = self.record(plan)
        self.assertEqual(record['state'], 'needs_review')
        self.assertTrue(record['journal']['file_ops']['operations'])
        self.refresh.assert_not_called()
        before = len(self.cloud.calls)
        self.assertIsNone(process_one_background_job())  # failure is not automatically replayed
        self.assertEqual(len(self.cloud.calls), before)
        self.confirm(plan, resume=True)
        success = process_one_background_job()
        self.assertTrue(success['success'], success)
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'copy']), len(plan['manifest']['sources']))
        self.assertEqual(self.record(plan)['state'], 'files_published')
        self.assert_sidecars(plan)
        self.refresh.assert_called_once()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_unknown_copy_without_result_stays_review_even_after_manual_resume(self):
        plan = self.plan(kind='replace', layout='single')
        self.confirm(plan)
        self.cloud.raise_on = 'copy-before'
        self.assertFalse(process_one_background_job()['success'])
        self.cloud.raise_on = ''
        self.confirm(plan, resume=True)
        self.assertFalse(process_one_background_job()['success'])
        self.assertEqual(self.record(plan)['state'], 'needs_review')
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'copy']), 1)
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'move']), 0)
        self.assertEqual(self.cloud.files[self.old_path], file_token('a', 200_000_000))
        self.assertEqual(self.local_snapshot(),self.before_local)
        self.refresh.assert_not_called()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_completed_replacement_install_timeout_resumes_without_archiving_new_file(self):
        plan = self.plan(kind='replace', layout='single')
        self.confirm(plan)
        self.cloud.raise_on = 'install-after'
        self.assertFalse(process_one_background_job()['success'])
        self.assertEqual(self.record(plan)['state'], 'needs_review')
        self.assertEqual(self.cloud.files[self.old_path]['hashes'], file_token('d', 220_000_000)['hashes'])
        before = len(self.cloud.calls)
        self.confirm(plan, resume=True)
        outcome = process_one_background_job()
        self.assertTrue(outcome['success'], outcome)
        self.assertEqual(len(self.cloud.calls), before)
        self.assertEqual(self.cloud.files[plan['manifest']['archive_root'] + '/test1.mp4'], file_token('a', 200_000_000))
        self.assert_sidecars(plan)
        self.assertEqual(self.old_strm.read_bytes(),self.strm_bytes)
        self.refresh.assert_called_once()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_local_install_interruption_resumes_same_record_without_replaying_cloud_writes(self):
        plan = self.plan(layout='parts', selected=self.refs)
        self.confirm(plan)
        new_nfo = Path(plan['manifest']['sidecars']['files'][0]['path'])
        original_fsync = sidecars._fsync_dir
        interrupted = False
        def interrupt_after_install(path):
            nonlocal interrupted
            if new_nfo.exists() and not interrupted:
                interrupted = True
                raise OSError('synthetic local fsync interruption')
            return original_fsync(path)
        with patch.object(sidecars,'_fsync_dir',side_effect=interrupt_after_install):
            outcome = process_one_background_job()
        self.assertTrue(interrupted)
        self.assertFalse(outcome['success'])
        self.assertEqual(self.record(plan)['state'],'needs_review')
        self.assertEqual(new_nfo.read_bytes(),self.nfo_bytes)
        self.assertEqual(self.record(plan)['journal']['sidecars']['operations']['file:0']['state'],'requested')
        before = list(self.cloud.calls)
        self.refresh.assert_not_called()
        self.assertIsNone(process_one_background_job())
        self.confirm(plan,resume=True)
        outcome = process_one_background_job()
        self.assertTrue(outcome['success'],outcome)
        self.assertEqual(self.cloud.calls,before)
        self.assert_sidecars(plan)
        self.refresh.assert_called_once()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_local_target_occupied_after_plan_blocks_before_any_cloud_mutation(self):
        plan = self.plan(kind='replace',layout='parts',selected=self.refs)
        self.confirm(plan)
        target = Path(plan['manifest']['sidecars']['files'][0]['path'])
        target.write_bytes(b'unrelated-existing-metadata')
        outcome = process_one_background_job()
        self.assertFalse(outcome['success'])
        self.assertEqual(self.record(plan)['state'],'draft')
        self.assertEqual(self.cloud.calls,[])
        self.assertEqual(target.read_bytes(),b'unrelated-existing-metadata')
        self.assertEqual(self.cloud.files[self.old_path],file_token('a',200_000_000))
        self.assertEqual(self.old_strm.read_bytes(),self.strm_bytes)
        self.refresh.assert_not_called()
        self.assert_services_and_original_bookkeeping_preserved()

    def test_replacement_old_strm_removal_interruption_resumes_from_retained_template(self):
        plan = self.plan(kind='replace',layout='parts',selected=self.refs)
        self.confirm(plan)
        archived = self.local_data / 'publication-retained' / plan['id'] / 'old-001.strm'
        original_fsync = sidecars._fsync_dir
        interrupted = False
        def interrupt_after_remove(path):
            nonlocal interrupted
            if not self.old_strm.exists() and archived.exists() and not interrupted:
                interrupted = True
                raise OSError('synthetic old STRM removal interruption')
            return original_fsync(path)
        with patch.object(sidecars,'_fsync_dir',side_effect=interrupt_after_remove):
            outcome = process_one_background_job()
        self.assertTrue(interrupted)
        self.assertFalse(outcome['success'])
        self.assertEqual(self.record(plan)['state'],'needs_review')
        self.assertFalse(self.old_strm.exists())
        self.assertEqual(archived.read_bytes(),self.strm_bytes)
        self.assertEqual(self.record(plan)['journal']['sidecars']['operations']['remove:0']['state'],'requested')
        before = list(self.cloud.calls)
        self.refresh.assert_not_called()
        self.confirm(plan,resume=True)
        outcome = process_one_background_job()
        self.assertTrue(outcome['success'],outcome)
        self.assertEqual(self.cloud.calls,before)
        self.assert_sidecars(plan)
        self.assertEqual(archived.read_bytes(),self.strm_bytes)
        self.refresh.assert_called_once()
        self.assert_services_and_original_bookkeeping_preserved()


if __name__ == '__main__':
    unittest.main()
