"""Global CD ordering reuses verified originals on an isolated fake cloud."""
import copy
from datetime import datetime
import unittest
from unittest.mock import patch

from app import database as db
from app import supplement_publication as publication
from app import supplemental_resources as supplements
from app.jobs import process_one_background_job

import test_supplement_publication_integrated as integrated
import test_supplement_publication as fixture


class SupplementMergePartsTests(unittest.TestCase):
    setUp = integrated.SupplementPublicationIntegratedTests.setUp
    tearDown = integrated.SupplementPublicationIntegratedTests.tearDown
    business = integrated.SupplementPublicationIntegratedTests.business
    local_snapshot = integrated.SupplementPublicationIntegratedTests.local_snapshot
    plan = integrated.SupplementPublicationIntegratedTests.plan
    confirm = integrated.SupplementPublicationIntegratedTests.confirm
    record = integrated.SupplementPublicationIntegratedTests.record
    assert_sidecars = integrated.SupplementPublicationIntegratedTests.assert_sidecars
    assert_services_and_original_bookkeeping_preserved = integrated.SupplementPublicationIntegratedTests.assert_services_and_original_bookkeeping_preserved

    def primary(self):
        response = self.client.get('/api/videos/test1/supplement-publications')
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()['primary_files']
        self.assertEqual(result['error'], '')
        self.assertEqual(len(result['candidates']), 1)
        self.assertEqual(set(result['candidates'][0]), {'id', 'name', 'size', 'source_label'})
        self.assertEqual(result['candidates'][0]['name'], 'test1.mp4')
        self.assertEqual(self.cloud.calls, [])
        return {'primary_id': result['candidates'][0]['id']}

    def payload(self, selected, **changes):
        return {'batch_id': self.batch_id, 'revision': supplements.snapshot('test1')['revision'],
                'selected': selected, 'kind': 'merge_parts', 'layout': 'parts', **changes}

    def reject(self, payload, status=409):
        response = self.client.post('/api/videos/test1/supplement-publications/plan', json=payload)
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(self.local_snapshot(), self.before_local)
        return response

    def advance_original(self, plan):
        self.anchor['paths'] = plan['manifest']['video_targets']
        self.anchor['template_override'] = plan['manifest']['sidecars']['reusable_template']
        with db.get_db() as conn:
            self.anchor['published_nfos'] = publication._published_nfos(conn, self.video_id)
        self.cloud.calls.clear()
        self.before_local = self.local_snapshot()
        integrated.EmbyClient.get_item_paths.return_value = {
            'Id': 'old-item', 'Path': plan['manifest']['expected_emby_paths'][0]}
        response = self.client.get('/api/videos/test1/supplement-publications')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['primary_files']['error'], '')
        refs = [{'primary_id': item['id']} for item in data['primary_files']['candidates']]
        return data, refs

    def test_later_link_can_be_cd1_original_cd2_and_other_link_cd3(self):
        primary = self.primary()
        self.assertEqual(self.primary(), primary)
        plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary, self.refs[0]])
        manifest = plan['manifest']
        self.assertEqual(plan['kind'], 'replace')
        self.assertEqual(manifest['operation'], 'merge_parts')
        self.assertEqual([item['origin'] for item in manifest['selection']], ['supplement', 'primary', 'supplement'])
        self.assertEqual([item['path'] for item in manifest['sources']], [self.source_paths[1], self.old_path, self.source_paths[0]])
        self.assertEqual([path.rsplit('/', 1)[-1] for path in manifest['video_targets']],
                         ['test1-cd1.mp4', 'test1-cd2.mp4', 'test1-cd3.mp4'])
        self.confirm(plan)
        self.assertTrue(process_one_background_job()['success'])
        self.assertEqual([self.cloud.files[path]['hashes'] for path in manifest['video_targets']],
                         [integrated.file_token(letter, 1)['hashes'] for letter in ['e', 'a', 'd']])
        copy_indexes = [index for index, call in enumerate(self.cloud.calls) if call[0] == 'copy']
        archive_index = next(index for index, call in enumerate(self.cloud.calls) if call[0] == 'move' and call[1] == self.old_path)
        self.assertEqual(len(copy_indexes), 3)
        self.assertLess(max(copy_indexes), archive_index)
        self.assertEqual(self.cloud.files[manifest['archive_root'] + '/test1.mp4'], integrated.file_token('a', 200_000_000))
        self.assert_sidecars(plan)
        self.assert_services_and_original_bookkeeping_preserved()
        with db.get_db() as conn:
            self.assertEqual(publication.active_primary_paths(conn, self.video_id), manifest['video_targets'])

    def test_existing_original_cd1_and_cd2_can_swap_with_supplement_as_cd3(self):
        first = '/115/final/test1/test1-cd1.mp4'
        second = '/115/final/test1/test1-cd2.mp4'
        self.cloud.files[first] = self.cloud.files.pop(self.old_path)
        self.cloud.files[second] = integrated.file_token('b', 210_000_000)
        self.anchor['paths'] = [first, second]
        self.anchor['mappings'] = [{'host': '/host/final/test1/' + path.rsplit('/', 1)[-1], 'cloud': path}
                                   for path in [first, second]]
        # The verified NFO remains the existing template. Both original indexes
        # are independently bound to their exact cloud paths.
        self.old_strm.unlink()
        old_proof = next(iter(self.anchor['proof']['nfos'].values()))
        self.old_nfo = self.local_root / 'test1/test1-cd1.nfo'
        self.old_nfo.write_bytes(self.nfo_bytes)
        self.anchor['proof']['nfos'] = {'/host/final/test1/test1-cd1.mp4': {**old_proof, 'path': str(self.old_nfo)}}
        for path in [first, second]:
            stem = path.rsplit('/', 1)[-1].replace('.mp4', '')
            (self.local_root / ('test1/' + stem + '.strm')).write_bytes(('/host/final/test1/' + stem + '.mp4\n').encode())
        self.before_local = self.local_snapshot()
        listing = self.client.get('/api/videos/test1/supplement-publications').json()
        self.assertEqual(listing['primary_files']['error'], '')
        primary = [{'primary_id': item['id']} for item in listing['primary_files']['candidates']]
        self.assertEqual(len(primary), 2)
        self.reject(self.payload([self.refs[1], primary[0]]))
        # Emby maps the original set using either member of the same directory.
        with patch.object(integrated.EmbyClient, 'get_item_paths',
                          return_value={'Id': 'old-item', 'Path': '/emby/test1/test1-cd1.strm'}):
            plan = self.plan(kind='merge_parts', layout='parts', selected=[primary[1], primary[0], self.refs[1]])
            self.confirm(plan)
            self.cloud.raise_on = 'install-after'
            self.assertFalse(process_one_background_job()['success'])
            before = len(self.cloud.calls)
            self.confirm(plan, resume=True)
            self.assertTrue(process_one_background_job()['success'])
        self.assertFalse(any(call[0] in {'copy', 'rename'} for call in self.cloud.calls[before:]))
        targets = plan['manifest']['video_targets']
        self.assertEqual([self.cloud.files[path]['hashes'] for path in targets],
                         [integrated.file_token(letter, 1)['hashes'] for letter in ['b', 'a', 'e']])
        self.assertEqual(self.cloud.files[plan['manifest']['archive_root'] + '/test1-cd1.mp4'], integrated.file_token('a', 200_000_000))
        self.assertEqual(self.cloud.files[plan['manifest']['archive_root'] + '/test1-cd2.mp4'], integrated.file_token('b', 210_000_000))
        self.assert_sidecars(plan)

    def test_merge_requires_every_original_once_and_at_least_one_reviewed_supplement(self):
        primary = self.primary()
        for selected in ([self.refs[0]], [primary], [primary, primary, self.refs[0]],
                         [{'primary_id': 'f' * 64}, self.refs[0]], [primary, {**self.refs[0], 'path': '../outside.mp4'}]):
            with self.subTest(selected=selected):
                self.reject(self.payload(selected))
        self.reject(self.payload([primary, self.refs[0]], layout='single'))
        self.reject(self.payload([primary, self.refs[0]], kind='supplement'))
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM supplement_publications').fetchone()[0], 0)

    def test_api_rejects_mixed_reference_fields_and_arbitrary_primary_paths(self):
        primary = self.primary()
        for ref in ({**primary, **self.refs[0]}, {**primary, 'path': self.old_path},
                    {'primary_id': self.old_path}, {**self.refs[0], 'member_id': True},
                    {**self.refs[0], 'unexpected': '/115/other/private.mp4'}):
            with self.subTest(ref=ref):
                self.reject(self.payload([ref, self.refs[1]]), 422)

    def test_old_primary_id_is_rejected_when_same_filename_changes_generation(self):
        primary = self.primary()
        self.cloud.files[self.old_path] = integrated.file_token('b', 200_000_000)
        self.reject(self.payload([self.refs[1], primary]))
        fresh = self.primary()
        self.assertNotEqual(primary, fresh)

    def test_active_plan_cannot_be_mutated_or_replaced_by_another_order(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        first = self.confirm(plan)
        self.reject(self.payload([primary, self.refs[0]]))
        second = self.confirm(plan)
        self.assertEqual(first['job_id'], second['job_id'])
        saved = self.record(plan)
        self.assertEqual(saved['manifest'], plan['manifest'])

    def test_completed_original_copy_timeout_resumes_without_recopying_or_moving_old_early(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[primary, self.refs[1]])
        self.confirm(plan)
        self.cloud.raise_on = 'copy-after'
        self.assertFalse(process_one_background_job()['success'])
        self.assertIn(self.old_path, self.cloud.files)
        self.assertFalse(any(call[0] == 'move' for call in self.cloud.calls))
        self.confirm(plan, resume=True)
        self.assertTrue(process_one_background_job()['success'])
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'copy' and call[1] == self.old_path]), 1)
        self.assert_sidecars(plan)

    def test_unknown_original_copy_does_not_replay_and_never_archives_original(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[primary, self.refs[1]])
        self.confirm(plan)
        self.cloud.raise_on = 'copy-before'
        self.assertFalse(process_one_background_job()['success'])
        self.cloud.raise_on = ''
        self.confirm(plan, resume=True)
        self.assertFalse(process_one_background_job()['success'])
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'copy']), 1)
        self.assertFalse(any(call[0] == 'move' for call in self.cloud.calls))
        self.assertIn(self.old_path, self.cloud.files)
        self.assertEqual(self.record(plan)['state'], 'needs_review')

    def test_archive_reply_timeout_uses_verified_preparation_after_original_path_disappears(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        self.confirm(plan)
        move = self.cloud.MoveFile
        fired = []
        def timeout_after_archive(request):
            result = move(request)
            if request.theFilePaths[0] == self.old_path and not fired:
                fired.append(True)
                raise TimeoutError('simulated archive completed before reply')
            return result
        with patch.object(self.cloud, 'MoveFile', side_effect=timeout_after_archive):
            self.assertFalse(process_one_background_job()['success'])
        self.assertNotIn(self.old_path, self.cloud.files)
        before = len(self.cloud.calls)
        self.confirm(plan, resume=True)
        self.assertTrue(process_one_background_job()['success'])
        self.assertFalse(any(call[0] in {'copy', 'rename'} for call in self.cloud.calls[before:]))
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'move' and call[1] == self.old_path]), 1)
        self.assert_sidecars(plan)

    def test_unknown_archive_request_is_never_replayed_even_with_prepared_original_copy(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        self.confirm(plan)
        move = self.cloud.MoveFile
        requests = []
        def timeout_before_archive(request):
            if request.theFilePaths[0] == self.old_path:
                requests.append(self.old_path)
                raise TimeoutError('simulated pending archive request')
            return move(request)
        with patch.object(self.cloud, 'MoveFile', side_effect=timeout_before_archive):
            self.assertFalse(process_one_background_job()['success'])
            before = len(self.cloud.calls)
            self.confirm(plan, resume=True)
            self.assertFalse(process_one_background_job()['success'])
        self.assertEqual(requests, [self.old_path])
        self.assertEqual(self.cloud.calls[before:], [])
        self.assertIn(self.old_path, self.cloud.files)
        self.assertEqual(self.record(plan)['state'], 'needs_review')

    def test_completed_install_timeout_keeps_prepared_original_and_does_not_replay(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        self.confirm(plan)
        self.cloud.raise_on = 'install-after'
        self.assertFalse(process_one_background_job()['success'])
        before = len(self.cloud.calls)
        self.confirm(plan, resume=True)
        self.assertTrue(process_one_background_job()['success'])
        self.assertFalse(any(call[0] in {'copy', 'rename'} for call in self.cloud.calls[before:]))
        self.assert_sidecars(plan)

    def test_emby_can_confirm_reused_original_size_at_new_global_path(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        self.confirm(plan)
        self.assertTrue(process_one_background_job()['success'])
        manifest = plan['manifest']
        expected = manifest['expected_emby_paths']
        items = [{'Id': 'merged-item', 'Path': expected[0], 'MediaSources': [
            {'Id': 'one', 'Path': expected[0], 'Size': 220_000_000},
            {'Id': 'two', 'Path': expected[1], 'Size': 200_000_000}]}]
        self.assertTrue(publication._replacement_sizes(manifest, items))
        with db.get_db() as conn:
            publication.reconcile_library(conn, items)
        self.assertEqual(self.record(plan)['state'], 'library_confirmed')
        incomplete = copy.deepcopy(items)
        incomplete[0]['MediaSources'].pop()
        with db.get_db() as conn:
            publication.reconcile_library(conn, incomplete)
        self.assertEqual(self.record(plan)['state'], 'files_published')

    def test_same_size_cached_old_path_cannot_confirm_changed_global_part(self):
        primary = self.primary()
        plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        manifest = copy.deepcopy(plan['manifest'])
        manifest['video_targets'][0] = self.old_path
        manifest['expected_emby_paths'][0] = '/emby/test1/test1.strm'
        manifest['selection'][0]['size'] = 200_000_000
        sources = [{'Id': str(index), 'Path': path, 'Size': entry['size']}
                   for index, (path, entry) in enumerate(zip(manifest['expected_emby_paths'], manifest['selection']))]
        self.assertFalse(publication._replacement_sizes(manifest, [{'Id': 'cached', 'MediaSources': sources}]))

    def test_second_and_third_merge_inherit_exact_incorporated_sources(self):
        primary = self.primary()
        first = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        self.confirm(first)
        self.assertTrue(process_one_background_job()['success'])
        data, primary_refs = self.advance_original(first)
        self.assertEqual(data['incorporated_files'], [self.refs[1]])
        marked = {member['id']: member['candidates'][0]['incorporated'] for member in data['supplements']['resources']}
        self.assertTrue(marked[self.refs[1]['member_id']])
        self.assertFalse(marked[self.refs[0]['member_id']])
        self.reject(self.payload([self.refs[1], *primary_refs]))
        second = self.plan(kind='merge_parts', layout='parts', selected=[*reversed(primary_refs), self.refs[0]])
        self.confirm(second)
        self.assertTrue(process_one_background_job()['success'])
        data, primary_refs = self.advance_original(second)
        self.assertEqual(data['incorporated_files'], self.refs)
        self.reject(self.payload([self.refs[1], *primary_refs]))
        self.reject(self.payload([self.refs[0], *primary_refs]))
        now = datetime.now().isoformat()
        with db.get_db() as conn:
            link_id = conn.execute('''INSERT INTO video_source_links
                (video_id,identity,magnet,label,position,first_seen_at,last_seen_at)
                VALUES(?,?,?,'third fixture',4,?,?)''',
                (self.video_id, integrated.CD2Client.magnet_identity(fixture.magnet(4)), fixture.magnet(4), now, now)).lastrowid
            member_id = conn.execute('''INSERT INTO supplement_members
                (batch_id,link_id,identity,magnet,staging_folder,status,decision,selected_paths,created_at,updated_at)
                VALUES(?,?,?,?,?,'success','parts','["same.mp4"]',?,?)''',
                (self.batch_id, link_id, integrated.CD2Client.magnet_identity(fixture.magnet(4)), fixture.magnet(4),
                 self.stage + '/r2', now, now)).lastrowid
        third_ref = {'member_id': member_id, 'path': 'same.mp4'}
        self.cloud.directories.add(self.stage + '/r2')
        self.cloud.files[self.stage + '/r2/same.mp4'] = integrated.file_token('f', 220_000_000)
        self.before_business = self.business()
        third = self.plan(kind='merge_parts', layout='parts', selected=[third_ref, *primary_refs])
        self.confirm(third)
        self.assertTrue(process_one_background_job()['success'])
        data, _ = self.advance_original(third)
        self.assertEqual(data['incorporated_files'], [*self.refs, third_ref])

    def test_replacement_removes_old_content_provenance_and_allows_source_again(self):
        primary = self.primary()
        first = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        self.confirm(first)
        self.assertTrue(process_one_background_job()['success'])
        self.advance_original(first)
        replacement = self.plan(kind='replace', layout='single', selected=self.refs[:1])
        self.confirm(replacement)
        self.assertTrue(process_one_background_job()['success'])
        data, primary_refs = self.advance_original(replacement)
        self.assertEqual(data['incorporated_files'], self.refs[:1])
        marked = {member['id']: member['candidates'][0]['incorporated'] for member in data['supplements']['resources']}
        self.assertFalse(marked[self.refs[1]['member_id']])
        next_plan = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], *primary_refs])
        self.assertEqual(next_plan['manifest']['selection'][0]['member_id'], self.refs[1]['member_id'])

    def test_incorporated_supplement_can_explicitly_replace_the_complete_current_set(self):
        primary = self.primary()
        first = self.plan(kind='merge_parts', layout='parts', selected=[self.refs[1], primary])
        self.confirm(first)
        self.assertTrue(process_one_background_job()['success'])
        data, primary_refs = self.advance_original(first)
        self.assertEqual(data['incorporated_files'], [self.refs[1]])
        self.reject(self.payload([self.refs[1]], kind='supplement', layout='single'))
        self.reject(self.payload([self.refs[1], *primary_refs]))
        replacement = self.plan(kind='replace', layout='single', selected=[self.refs[1]])
        self.confirm(replacement)
        self.assertTrue(process_one_background_job()['success'])
        manifest = replacement['manifest']
        self.assertEqual(len(manifest['old_files']), 2)
        self.assertEqual(len(manifest['video_targets']), 1)
        self.assertEqual(self.cloud.files[manifest['video_targets'][0]]['hashes'], integrated.file_token('e', 1)['hashes'])
        for old in manifest['old_files']:
            self.assertIn(manifest['archive_root'] + '/' + old['path'].rsplit('/', 1)[-1], self.cloud.files)
        self.assert_sidecars(replacement)


if __name__ == '__main__':
    unittest.main()
