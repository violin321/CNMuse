"""Swap ordering and recovery use a local filesystem model, never real media."""
import copy
import importlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import app
from app.published_resource_swap import ReplacementPlanError, replace_files
from app.cd2_client import CD2Client


def token(value, size=1000):
    return {'size': size, 'hashes': [value * 40], 'id': 'file-' + value}


class FakeFileOps:
    def __init__(self, files):
        self.files = copy.deepcopy(files)
        self.events = []
        self.fail = ''

    def inspect_files(self, _cd2, paths):
        return [{**copy.deepcopy(self.files[path]), 'path': path} for path in paths]

    def assert_install_target(self, _cd2, *, publication_id, target, journal):
        if target in self.files and journal.get('installed', {}).get(target) != self.files[target]:
            raise ValueError('unowned target occupied')

    def prepare_files(self, _cd2, *, publication_id, sources, targets, prepare_root, journal, checkpoint):
        self.events.append('prepare')
        files = []
        for index, (source, target) in enumerate(zip(sources, targets)):
            path = prepare_root + '/' + str(index) + '/' + target.rsplit('/', 1)[-1]
            if target in journal.get('installed', {}):
                files.append({'path': path, 'target': target, 'token': source['token']})
                continue
            self.files[path] = copy.deepcopy(source['token'])
            files.append({'path': path, 'target': target, 'token': source['token']})
            if self.fail == 'prepare':
                raise RuntimeError('copy result unknown')
        return {'success': True, 'files': files}

    def ensure_directory(self, _cd2, path, *, journal, checkpoint):
        self.events.append('directory')
        return {'success': True, 'directory': path}

    def move_files(self, _cd2, *, publication_id, sources, targets, journal, checkpoint, operation):
        self.events.append('archive')
        for source, target in zip(sources, targets):
            if (self.files.get(target) == source['token']
                    and journal.get('installed', {}).get(source['path']) == self.files.get(source['path'])):
                continue
            actual = self.files.get(source['path']) or self.files.get(target)
            if actual != source['token']:
                raise ValueError('original changed')
            if target in self.files and source['path'] in self.files:
                raise ValueError('archive occupied')
        files = []
        for source, target in zip(sources, targets):
            if source['path'] in self.files and target not in self.files:
                self.files[target] = self.files.pop(source['path'])
            files.append({'path': target, 'token': source['token']})
        return {'success': True, 'files': files}

    def install_files(self, _cd2, *, publication_id, prepared, journal, checkpoint):
        self.events.append('install')
        if self.fail == 'install':
            raise RuntimeError('move result unknown')
        result = []
        for item in prepared:
            target = item['target']
            if target not in journal.get('installed', {}):
                if target in self.files:
                    raise ValueError('target occupied')
                self.files[target] = self.files.pop(item['path'])
            journal.setdefault('installed', {})[target] = copy.deepcopy(item['token'])
            result.append({'path': target, 'token': item['token']})
        checkpoint(journal)
        return {'success': True, 'files': result}


class PublishedResourceSwapTests(unittest.TestCase):
    def setUp(self):
        self.old = '/115/library/tx9999/old.mp4'
        self.old2 = '/115/library/tx9999/old-cd2.mp4'
        self.nfo = '/115/library/tx9999/old.nfo'
        self.poster = '/115/library/tx9999/poster.jpg'
        self.source = '/115/staging/tx9999-resource-a/main.mp4'
        self.source2 = '/115/staging/tx9999-resource-b/main.mp4'
        self.new_nfo = '/115/staging/tx9999-resource-b/main.nfo'
        self.archive = '/115/staging/tx9999-publication-3/archive'
        self.prepare = '/115/staging/tx9999-publication-3/prepare'
        self.ops = FakeFileOps({self.old: token('a'), self.old2: token('b'), self.nfo: token('c', 400),
                                self.poster: token('d', 600), self.source: token('e'), self.source2: token('f'),
                                self.new_nfo: token('1', 450)})
        self.journal = {}
        self.checkpoints = []
        self.cd2 = SimpleNamespace(default_dest='/115/watch/{code}')
        self.patch = patch.object(app, 'published_file_ops', self.ops, create=True)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def checkpoint(self, journal):
        self.checkpoints.append(json.loads(json.dumps(journal)))

    def run_swap(self, *, sources=None, targets=None, old_files=None, **changes):
        kwargs = {'publication_id': '3' * 32,
                  'sources': sources or [{'path': self.source, 'token': token('e')}],
                  'old_files': old_files or [{'path': self.old, 'token': token('a')},
                                             {'path': self.old2, 'token': token('b')}],
                  'targets': targets or [self.old], 'archive_root': self.archive,
                  'prepare_root': self.prepare, 'journal': self.journal, 'checkpoint': self.checkpoint}
        kwargs.update(changes)
        return replace_files(self.cd2, **kwargs)

    def test_prepares_complete_new_version_before_archiving_all_old_parts(self):
        result = self.run_swap()
        self.assertTrue(result['success'])
        self.assertEqual(self.ops.events, ['prepare', 'directory', 'archive', 'install'])
        self.assertEqual(self.ops.files[self.old], token('e'))
        self.assertNotIn(self.old2, self.ops.files)
        self.assertEqual(self.ops.files[self.archive + '/old.mp4'], token('a'))
        self.assertEqual(self.ops.files[self.archive + '/old-cd2.mp4'], token('b'))
        self.assertEqual(self.ops.files[self.source], token('e'))
        self.assertEqual(self.ops.files[self.nfo], token('c', 400))
        self.assertEqual(self.ops.files[self.poster], token('d', 600))
        self.assertTrue(result['metadata_preserved'])
        self.assertTrue(result['requires_emby_confirmation'])
        self.assertEqual(self.checkpoints[0]['replacement']['phase'], 'preflight')
        self.assertIn('recovery', self.checkpoints[1]['replacement'])

    def test_cross_link_sources_and_new_sidecar_prepare_as_one_set(self):
        sources = [{'path': self.source2, 'token': token('f')}, {'path': self.source, 'token': token('e')},
                   {'path': self.new_nfo, 'token': token('1', 450)}]
        targets = [self.old2, self.old, '/115/library/tx9999/new-version.nfo']
        result = self.run_swap(sources=sources, targets=targets)
        self.assertEqual([item['path'] for item in result['files']], targets)
        self.assertEqual(self.ops.files[self.old2], token('f'))
        self.assertEqual(self.ops.files[self.old], token('e'))
        self.assertEqual(self.ops.files[self.nfo], token('c', 400))
        self.assertEqual(self.ops.files[targets[-1]], token('1', 450))
        for source in sources:
            self.assertEqual(self.ops.files[source['path']], source['token'])

    def test_copy_uncertainty_leaves_every_old_media_and_metadata_in_place(self):
        self.ops.fail = 'prepare'
        with self.assertRaises(RuntimeError):
            self.run_swap()
        self.assertEqual(self.ops.events, ['prepare'])
        self.assertEqual(self.ops.files[self.old], token('a'))
        self.assertEqual(self.ops.files[self.old2], token('b'))
        self.assertEqual(self.ops.files[self.nfo], token('c', 400))
        self.assertEqual(self.journal['replacement']['stopped_at'], 'preparing')
        self.assertEqual(self.journal['replacement']['phase'], 'needs_review')

    def test_install_uncertainty_keeps_old_version_and_returns_recovery_locations(self):
        self.ops.fail = 'install'
        with self.assertRaises(RuntimeError):
            self.run_swap()
        recovery = self.journal['replacement']['recovery']
        self.assertEqual(self.journal['replacement']['stopped_at'], 'installing')
        self.assertEqual([entry['preserved'] for entry in recovery['old_files']],
                         [self.archive + '/old.mp4', self.archive + '/old-cd2.mp4'])
        self.assertEqual(self.ops.files[self.archive + '/old.mp4'], token('a'))
        self.assertEqual(self.ops.files[self.archive + '/old-cd2.mp4'], token('b'))
        self.assertEqual(self.ops.files[self.source], token('e'))
        self.assertNotIn(self.old, self.ops.files)

    def test_changed_source_and_occupied_new_metadata_fail_before_any_write(self):
        self.ops.files[self.source] = token('9')
        with self.assertRaises(ReplacementPlanError):
            self.run_swap()
        self.assertEqual(self.ops.events, [])
        self.journal = {}
        self.ops.files[self.source] = token('e')
        with self.assertRaisesRegex(ValueError, 'occupied'):
            self.run_swap(sources=[{'path': self.new_nfo, 'token': token('1', 450)}], targets=[self.nfo])
        self.assertEqual(self.ops.events, [])
        self.assertEqual(self.ops.files[self.nfo], token('c', 400))

    def test_saved_plan_cannot_be_reused_for_different_source_target_or_root(self):
        self.run_swap()
        count = len(self.ops.events)
        variants = [{'targets': [self.old2]}, {'archive_root': self.archive + '-other'},
                    {'sources': [{'path': self.source2, 'token': token('f')}]}]
        for change in variants:
            with self.subTest(change=change), self.assertRaises(ReplacementPlanError):
                self.run_swap(**change)
        self.assertEqual(len(self.ops.events), count)

    def test_completed_swap_reconciles_without_losing_original_or_source(self):
        first = self.run_swap()
        second = self.run_swap()
        self.assertEqual(first['files'], second['files'])
        self.assertEqual(self.ops.files[self.old], token('e'))
        self.assertEqual(self.ops.files[self.archive + '/old.mp4'], token('a'))
        self.assertEqual(self.ops.files[self.source], token('e'))

    def test_plan_limits_and_directory_overlap_are_checked_before_remote_reads(self):
        cases = [{'publication_id': 0}, {'targets': [self.old, self.old]},
                 {'archive_root': '/115/library/tx9999/archive'}, {'prepare_root': self.archive + '/inside'},
                 {'targets': ['/115/library/elsewhere/new.mp4']},
                 {'old_files': [{'path': self.old, 'token': {'size': 1000}}]}]
        for change in cases:
            with self.subTest(change=change), self.assertRaises((ValueError, ReplacementPlanError)):
                self.run_swap(**change)
        self.assertEqual(self.ops.events, [])
        self.assertEqual(self.checkpoints, [])

    def test_checkpoint_failure_prevents_first_filesystem_write(self):
        def unavailable(_journal):
            raise OSError('local publication journal unavailable')
        with self.assertRaises(OSError):
            self.run_swap(checkpoint=unavailable)
        self.assertEqual(self.ops.events, [])
        self.assertEqual(self.ops.files[self.old], token('a'))

    def test_original_sources_require_explicit_merge_and_exact_original_tokens(self):
        sources = [{'path': self.old, 'token': token('a')},
                   {'path': self.old2, 'token': token('b')},
                   {'path': self.source, 'token': token('e')}]
        targets = [self.old, self.old2, '/115/library/tx9999/old-cd3.mp4']
        with self.assertRaises(ReplacementPlanError):
            self.run_swap(sources=sources, targets=targets)
        forged = copy.deepcopy(sources)
        forged[0]['token'] = token('f')
        with self.assertRaises(ReplacementPlanError):
            self.run_swap(sources=forged, targets=targets, reuse_originals=True)
        with self.assertRaises(ReplacementPlanError):
            self.run_swap(sources=sources[1:], targets=targets[1:], reuse_originals=True)
        self.assertEqual(self.ops.events, [])


class LocalCloud:
    """Use the real CD2 request messages against an in-memory cloud model."""

    def __init__(self):
        self.directories = {'/115', '/115/library', '/115/library/tx9999', '/115/staging',
                            '/115/staging/resource-a', '/115/staging/resource-b'}
        self.files = {
            '/115/library/tx9999/movie.mp4': token('a'),
            '/115/library/tx9999/movie.nfo': token('b', 400),
            '/115/library/tx9999/poster.jpg': token('c', 500),
            '/115/staging/resource-a/part.mp4': token('d'),
            '/115/staging/resource-b/part.mp4': token('e'),
        }
        self.calls = []
        self.raise_on = ''
        self.install_prefix = '/115/library/'
        self.serial = 0

    def GetSubFiles(self, request):
        if request.path not in self.directories:
            raise FileNotFoundError(request.path)
        items = []
        for directory in self.directories:
            if directory.rsplit('/', 1)[0] == request.path:
                items.append(SimpleNamespace(name=directory.rsplit('/', 1)[1], fileType=0, size=0))
        for path, value in self.files.items():
            if path.rsplit('/', 1)[0] == request.path:
                items.append(SimpleNamespace(name=path.rsplit('/', 1)[1], fileType=1, size=value['size'],
                             id=value['id'], fileHashes={index: value for index, value in enumerate(value['hashes'])}))
        return [SimpleNamespace(subFiles=items)]

    def CreateFolder(self, request):
        path = request.parentPath + '/' + request.folderName
        self.calls.append(('mkdir', path))
        self.directories.add(path)
        return SimpleNamespace(success=True)

    def CopyFile(self, request):
        source = request.theFilePaths[0]
        target = request.destPath + '/' + source.rsplit('/', 1)[1]
        self.calls.append(('copy', source, target, request.conflictPolicy))
        if self.raise_on == 'copy-before':
            raise TimeoutError('simulated reply unavailable')
        if target not in self.files:
            self.serial += 1
            self.files[target] = {**copy.deepcopy(self.files[source]), 'id': 'copy-' + str(self.serial)}
        if self.raise_on == 'copy-after':
            self.raise_on = ''
            raise TimeoutError('simulated completed copy reply unavailable')
        return SimpleNamespace(success=True, resultFilePaths=[target])

    def MoveFile(self, request):
        source = request.theFilePaths[0]
        target = request.destPath + '/' + source.rsplit('/', 1)[1]
        self.calls.append(('move', source, target, request.conflictPolicy))
        if target in self.files:
            return SimpleNamespace(success=False)
        self.files[target] = self.files.pop(source)
        if self.raise_on == 'install-after' and target.startswith(self.install_prefix):
            self.raise_on = ''
            raise TimeoutError('simulated completed install reply unavailable')
        return SimpleNamespace(success=True, resultFilePaths=[target])

    def RenameFile(self, request):
        target = request.theFilePath.rsplit('/', 1)[0] + '/' + request.newName
        self.calls.append(('rename', request.theFilePath, target))
        if target in self.files:
            return SimpleNamespace(success=False)
        self.files[target] = self.files.pop(request.theFilePath)
        return SimpleNamespace(success=True, resultFilePaths=[target])


class PublishedResourceSwapRPCTests(unittest.TestCase):
    def setUp(self):
        self.ops = importlib.import_module('app.published_file_ops')
        self.patch = patch.object(app, 'published_file_ops', self.ops, create=True)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.cloud = LocalCloud()
        self.cd2 = SimpleNamespace(default_dest='/115/watch/{code}', _get_grpc_client=lambda: self.cloud,
                                   validate_staging_template=CD2Client.validate_staging_template)
        self.journal, self.saved = {}, []
        self.old = '/115/library/tx9999/movie.mp4'
        self.sources = [{'path': '/115/staging/resource-a/part.mp4', 'token': token('d')},
                        {'path': '/115/staging/resource-b/part.mp4', 'token': token('e')}]
        self.targets = ['/115/library/tx9999/movie-cd1.mp4', '/115/library/tx9999/movie-cd2.mp4']

    def checkpoint(self, journal):
        self.saved.append(copy.deepcopy(journal))

    def run_swap(self):
        return replace_files(self.cd2, publication_id='9' * 32, sources=self.sources,
                             old_files=[{'path': self.old, 'token': token('a')}], targets=self.targets,
                             archive_root='/115/staging/pub-9/archive', prepare_root='/115/staging/pub-9/prepare',
                             journal=self.journal, checkpoint=self.checkpoint)

    def test_real_file_helpers_copy_both_links_before_old_move_then_install(self):
        result = self.run_swap()
        self.assertTrue(result['success'])
        copies = [index for index, call in enumerate(self.cloud.calls) if call[0] == 'copy']
        old_move = next(index for index, call in enumerate(self.cloud.calls) if call[0] == 'move' and call[1] == self.old)
        installs = [index for index, call in enumerate(self.cloud.calls) if call[0] == 'move' and call[2] in self.targets]
        self.assertEqual(len(copies), 2)
        self.assertLess(max(copies), old_move)
        self.assertLess(old_move, min(installs))
        self.assertEqual(self.cloud.files['/115/staging/pub-9/archive/movie.mp4'], token('a'))
        self.assertEqual(self.cloud.files['/115/library/tx9999/movie.nfo'], token('b', 400))
        self.assertEqual(self.cloud.files['/115/library/tx9999/poster.jpg'], token('c', 500))
        self.assertEqual([self.cloud.files[path]['hashes'] for path in self.targets], [token('d')['hashes'], token('e')['hashes']])
        for item in self.sources:
            self.assertEqual(self.cloud.files[item['path']], item['token'])
        self.assertTrue(all(call[3] == 2 for call in self.cloud.calls if call[0] in {'copy', 'move'}))
        self.assertTrue(any(operation.get('state') == 'requested' for snapshot in self.saved
                            for operation in snapshot.get('file_ops', {}).get('operations', {}).values()))

    def test_unknown_copy_without_readback_never_replays_or_moves_original(self):
        self.cloud.raise_on = 'copy-before'
        with self.assertRaises(RuntimeError):
            self.run_swap()
        self.cloud.raise_on = ''
        with self.assertRaises(RuntimeError):
            self.run_swap()
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'copy']), 1)
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'move']), 0)
        self.assertEqual(self.cloud.files[self.old], token('a'))
        self.assertEqual(self.journal['replacement']['phase'], 'needs_review')

    def test_copy_which_completed_before_timeout_reconciles_without_second_copy(self):
        self.cloud.raise_on = 'copy-after'
        with self.assertRaises(RuntimeError):
            self.run_swap()
        result = self.run_swap()
        self.assertTrue(result['success'])
        self.assertEqual(len([call for call in self.cloud.calls if call[0] == 'copy']), 2)
        self.assertEqual(self.cloud.files['/115/staging/pub-9/archive/movie.mp4'], token('a'))

    def test_completed_install_timeout_reconciles_all_paths_without_media_replay(self):
        self.cloud.raise_on = 'install-after'
        with self.assertRaises(RuntimeError):
            self.run_swap()
        before = len(self.cloud.calls)
        result = self.run_swap()
        self.assertTrue(result['success'])
        replayed = self.cloud.calls[before:]
        self.assertFalse(any(call[0] in {'copy', 'rename'} for call in replayed))
        self.assertEqual(len([call for call in replayed if call[0] == 'move']), 1)
        self.assertEqual(self.cloud.files['/115/staging/pub-9/archive/movie.mp4'], token('a'))

    def test_replaced_same_path_never_archives_the_new_version_on_replay(self):
        self.sources = self.sources[:1]
        self.targets = [self.old]
        first = self.run_swap()
        before = len(self.cloud.calls)
        second = self.run_swap()
        self.assertEqual(first['files'], second['files'])
        self.assertEqual(self.cloud.calls[before:], [])
        self.assertEqual(self.cloud.files[self.old]['hashes'], token('d')['hashes'])
        self.assertEqual(self.cloud.files['/115/staging/pub-9/archive/movie.mp4'], token('a'))


if __name__ == '__main__':
    unittest.main()
