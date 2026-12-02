"""Publication recovery and multipart primary-binding regressions."""
import copy
import json
import unittest
from unittest.mock import patch

import test_supplement_publication as fixture
from app import database as db
from app import supplement_publication as publication
from app.jobs import process_one_background_job
from app.publication_sidecars import SidecarError


class SupplementPublicationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.SupplementPublicationTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)

    def record(self, plan):
        with db.get_db() as conn:
            return publication._row(conn, 'test1', plan['id'])

    def test_precheckpoint_anchor_change_releases_movie_for_fresh_plan(self):
        plan = self.case.prepare()
        publication.queue('test1', plan['id'], plan['revision'], True)
        self.case.anchor['proof']['nfos']['/host/final/test1/test1.mp4']['sha256'] = 'b' * 64
        with patch('app.published_file_ops.publish_files', side_effect=AssertionError('preflight must stop before files')) as write:
            result = process_one_background_job()
        self.assertFalse(result['success'])
        write.assert_not_called()
        stopped = self.record(plan)
        self.assertEqual(stopped['journal'], {})
        self.assertEqual(stopped['state'], 'draft')
        replacement = self.case.prepare()
        self.assertEqual(replacement['state'], 'draft')
        self.assertEqual(replacement['manifest']['anchor'], self.case.anchor)
        self.assertNotEqual(replacement['revision'], plan['revision'])

    def test_same_request_key_does_not_reuse_changed_strm_template_plan(self):
        current = {'fingerprint': 'first-template'}
        def build(*_args, **_kwargs):
            return {'reusable_template': {'fixture': True}, 'fingerprint': current['fingerprint']}
        def validate(sidecar_manifest, _journal=None):
            if sidecar_manifest.get('fingerprint') != current['fingerprint']:
                raise SidecarError('sidecar_fingerprint_changed')
        with patch('app.publication_sidecars.build_sidecars', side_effect=build), \
             patch('app.publication_sidecars.validate_sidecars', side_effect=validate):
            original = self.case.prepare()
            current['fingerprint'] = 'changed-template'
            fresh = self.case.prepare()
            self.assertEqual(fresh['state'], 'draft')
            self.assertEqual(fresh['manifest']['sidecars']['fingerprint'], current['fingerprint'])
            self.assertNotEqual(fresh['revision'], original['revision'])

    def test_replacement_source_change_with_only_bookkeeping_releases_fresh_plan(self):
        plan = self.case.prepare(kind='replace')
        publication.queue('test1', plan['id'], plan['revision'], True)
        def changed_before_write(_cd2, **kwargs):
            kwargs['journal'].update({
                'replacement': {'phase': 'preflight', 'publication_id': plan['id']},
                'file_ops': {'operations': {}},
            })
            kwargs['checkpoint'](kwargs['journal'])
            raise ValueError('新资源文件已变化，请重新生成发布计划')
        with patch('app.published_resource_swap.replace_files', side_effect=changed_before_write):
            result = process_one_background_job()
        self.assertFalse(result['success'])
        stopped = self.record(plan)
        self.assertEqual(stopped['state'], 'draft')
        self.assertEqual(stopped['journal'], {})
        def changed_tokens(cd2, paths):
            tokens = fixture.SupplementPublicationTests.tokens(cd2, paths)
            for token in tokens:
                if '/r0/' in token['path']:
                    token['hashes'] = ['HASH:changed-source-generation']
            return tokens
        with patch.object(self.case, 'tokens', side_effect=changed_tokens):
            fresh = self.case.prepare(kind='replace')
        self.assertEqual(fresh['state'], 'draft')
        self.assertNotEqual(fresh['revision'], plan['revision'])

    def test_grouped_supplement_preserves_complete_original_multipart_sources(self):
        plan = self.case.prepare(layout='single', refs=self.case.refs[:1])
        manifest = copy.deepcopy(plan['manifest'])
        original_emby = ['/emby/test1/test1-cd1.strm', '/emby/test1/test1-cd2.strm']
        original_media = ['/host/final/test1/test1-cd1.mp4', '/host/final/test1/test1-cd2.mp4']
        manifest['original_emby_paths'] = original_emby
        manifest['original_media_paths'] = original_media
        supplement = manifest['expected_emby_paths'][0]
        grouped = {'Id': 'old-item', 'Name': 'test1', 'Path': supplement, 'MediaSources': [
            {'Id': 'part-one', 'Path': original_media[0]},
            {'Id': 'part-two', 'Path': original_media[1]},
            {'Id': 'supplement', 'Path': '/host/final/test1/supplement.mp4'}]}
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published',manifest=? WHERE id=?",
                         (json.dumps(manifest), plan['id']))
            approved = publication.approved_library_items(conn, self.case.video_id, [grouped])
            incomplete = copy.deepcopy(grouped)
            incomplete['MediaSources'] = [source for source in incomplete['MediaSources']
                                          if source['Path'] != original_media[1]]
            self.assertEqual(publication.approved_library_items(conn, self.case.video_id, [incomplete]), [])
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0]['Id'], 'old-item')
        self.assertIn(approved[0]['Path'], original_emby + original_media)
        self.assertNotEqual(approved[0]['Path'], supplement)
        self.assertEqual(grouped['Path'], supplement)  # caller response is unchanged

    def test_grouped_old_supplement_uses_latest_replacement_primary_parts(self):
        supplement = self.case.prepare(layout='single', refs=self.case.refs[:1])
        old_manifest = copy.deepcopy(supplement['manifest'])
        old_media = ['/host/final/test1/test1.mp4']
        old_manifest['original_media_paths'] = old_media
        replacement = self.case.prepare(kind='replace', layout='parts')
        current_manifest = copy.deepcopy(replacement['manifest'])
        current_media = ['/host/final/test1/test1-cd1.mp4', '/host/final/test1/test1-cd2.mp4']
        current_manifest['expected_media_paths'] = current_media
        supplement_index = old_manifest['expected_emby_paths'][0]
        grouped = {'Id': 'current-item', 'Name': 'test1', 'Path': supplement_index, 'MediaSources': [
            {'Id': 'stale-primary', 'Path': old_media[0]},
            {'Id': 'current-part-one', 'Path': current_media[0]},
            {'Id': 'current-part-two', 'Path': current_media[1]},
            {'Id': 'supplement', 'Path': '/host/final/test1/supplement.mp4'}]}
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_publications SET state='files_published',manifest=? WHERE id=?",
                         (json.dumps(old_manifest), supplement['id']))
            conn.execute("UPDATE supplement_publications SET state='files_published',manifest=? WHERE id=?",
                         (json.dumps(current_manifest), replacement['id']))
            approved = publication.approved_library_items(conn, self.case.video_id, [grouped])
            stale = copy.deepcopy(grouped)
            stale['MediaSources'] = [source for source in stale['MediaSources']
                                     if source['Path'] not in current_media]
            self.assertEqual(publication.approved_library_items(conn, self.case.video_id, [stale]), [])
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0]['Id'], 'current-item')
        self.assertEqual(approved[0]['Path'], current_manifest['expected_emby_paths'][0])
        self.assertEqual(grouped['Path'], supplement_index)


class OriginalMultipartOrderTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.SupplementPublicationTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        anchor_patch = next(item for item in self.case.patches if item.attribute == '_anchor')
        anchor_patch.stop()
        self.case.patches.remove(anchor_patch)
        self.context = {'video': {'id': self.case.video_id, 'code': 'test1',
            'in_emby': 1, 'mdc_status': 'success', 'magnet': fixture.magnet(1)}}
        self.outputs = [{'root': '/115/final/test1', 'exact_path': f'test1-cd{index}.mp4'}
                        for index in [10, 2, 12, 1, 9, 3, 11, 4, 8, 6, 5, 7]]
        for item in [patch('app.primary_resource_preview._context', return_value=self.context),
                     patch('app.primary_resource_preview._mdc_outputs', return_value=(self.outputs, {'records': []}, []))]:
            item.start()
            self.addCleanup(item.stop)

    def test_original_mdc_cd1_to_cd12_use_numeric_order(self):
        self.assertEqual(publication._anchor('test1')['paths'],
            [f'/115/final/test1/test1-cd{index}.mp4' for index in range(1, 13)])

    def test_published_operator_order_is_preserved_instead_of_naturally_resorted(self):
        ordered = [f'/115/final/test1/test1-cd{index}.mp4' for index in [12, 2, 1]]
        manifest = {'video_targets': ordered, 'sidecars': {'reusable_template': {'fixture': True}}}
        with db.get_db() as conn:
            conn.execute('''INSERT INTO supplement_publications
                (id,video_id,batch_id,request_key,revision,kind,layout,state,manifest,created_at,updated_at)
                VALUES(?,?,?,?,?,'replace','parts','files_published',?,'2026-10-17','2026-10-17')''',
                ('e' * 32, self.case.video_id, self.case.batch_id, 'e' * 64, 'f' * 64, json.dumps(manifest)))
        self.assertEqual(publication._anchor('test1')['paths'], ordered)


if __name__ == '__main__':
    unittest.main()
