"""The original resource can be compared without reopening its publish review."""
import importlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app import database as db
from app.cd2_client import CD2Client
from app.source_resources import sync_source_links


MAIN = 'magnet:?xt=urn:btih:' + 'A' * 40
OTHER = 'magnet:?xt=urn:btih:' + 'B' * 40


class PrimaryResourcePreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        self.mdc_environment = patch.dict(os.environ, {
            'CNMUSE_MDC_TASK_DB': '', 'CNMUSE_MDC_NFO_ROOT': '',
            'CNMUSE_MDC_TARGET_PREFIX': '',
        })
        self.mdc_environment.start()
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'cd2_dest_folder': '/115/library/{actor}/[{code}] {title}',
                            'cd2_staging_folder': '/115/staging/{code}'})
        with db.get_db() as conn:
            self.video_id = conn.execute(
                """INSERT INTO videos(code,title,detail_url,actor_name,magnet,in_emby,mdc_status)
                   VALUES('test1','Neutral title','https://example.test/test1','Actor',?,1,'success')""",
                (MAIN,),
            ).lastrowid
            self.task_id = conn.execute(
                """INSERT INTO download_tasks(video_code,magnet,status,dest_folder,staging_folder)
                   VALUES('test1',?,'success','/115/library/Actor/[test1] Neutral title','/115/staging/test1')""",
                (MAIN,),
            ).lastrowid
            sync_source_links(conn, self.video_id, [MAIN])
        self.api = importlib.import_module('app.primary_resource_preview')

    def tearDown(self):
        self.mdc_environment.stop()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    @staticmethod
    def landed(*paths):
        return {'success': True, 'candidates': [
            {'path': path, 'name': path.rsplit('/', 1)[-1], 'size': 200_000_000}
            for path in paths
        ]}

    def inspect(self, folder, **kwargs):
        if '/library/' in folder:
            return self.landed('test1.mp4')
        return self.landed('disc/unused.mp4')

    def business_rows(self):
        with db.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('videos', 'download_tasks', 'collection_candidates',
                                  'video_resource_batches', 'video_resource_members',
                                  'supplement_batches', 'supplement_members')}

    def test_published_original_is_previewable_without_changing_business_rows(self):
        before = self.business_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect), \
             patch.object(CD2Client, 'get_file_preview_url', return_value='https://preview.example.test/file') as preview:
            current = self.api.snapshot('test1')
            published = next(c for c in current['candidates'] if c['source_kind'] == 'published')
            self.assertEqual(published['name'], 'test1.mp4')
            self.assertRegex(published['id'], r'^[a-f0-9]{64}$')
            self.assertRegex(current['revision'], r'^[a-f0-9]{64}$')
            self.assertEqual(self.api.preview_candidate('test1', published['id'], current['revision']),
                             'https://preview.example.test/file')
        preview.assert_called_once_with('/115/library/Actor/[test1] Neutral title/test1.mp4')
        self.assertEqual(self.business_rows(), before)

    def test_staged_candidates_are_labelled_separately_from_published_video(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect):
            current = self.api.snapshot('test1')
        by_kind = {c['source_kind']: c for c in current['candidates']}
        self.assertEqual(set(by_kind), {'published', 'staging'})
        self.assertIn('暂存', by_kind['staging']['source_label'])
        self.assertNotEqual(by_kind['published']['id'], by_kind['staging']['id'])

    def test_multipart_and_archived_collection_keep_all_physical_candidates(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET media_type='collection',mdc_status='collection_archived'")
            conn.execute("UPDATE download_tasks SET staging_folder=NULL,downloader='cd2_collection_existing'")
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed('test1-CD1.mp4', 'disc/test1-CD2.mp4')) as inspect:
            current = self.api.snapshot('test1')
        self.assertEqual(len(current['candidates']), 2)
        self.assertTrue(all(c['source_kind'] == 'archived' for c in current['candidates']))
        inspect.assert_called_once_with('/115/library/Actor/[test1] Neutral title', preserve_physical=True)

    def test_main_resource_batch_is_read_only_and_never_includes_supplement_root(self):
        with db.get_db() as conn:
            link_id = conn.execute('SELECT id FROM video_source_links').fetchone()[0]
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('test1','/115/staging/test1','/115/library/Actor/[test1] Neutral title','review','now')")
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,task_id,staging_folder) VALUES('test1',?,?,'/115/staging/test1')", (link_id, self.task_id))
            conn.execute("INSERT INTO supplement_batches(video_id,root,dest_folder,base_identity,created_at,updated_at) VALUES(?,'/115/staging/test1--supplement','/115/library/Actor/[test1] Neutral title','main','now','now')", (self.video_id,))
        before = self.business_rows()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect) as inspect:
            current = self.api.snapshot('test1')
        self.assertTrue(current['candidates'])
        self.assertFalse(any('--supplement' in call.args[0] for call in inspect.call_args_list))
        self.assertEqual(self.business_rows(), before)

    def test_superseded_or_other_identity_tasks_are_not_relabelled_original(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder,staging_folder) VALUES('test1',?,'success','/115/library/test1-new','/115/staging/test1-new')", (OTHER,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder,staging_folder) VALUES('test1',?,'superseded','/115/library/test1-old','/115/staging/test1-old')", (MAIN,))
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect) as inspect:
            self.api.snapshot('test1')
        self.assertEqual({call.args[0] for call in inspect.call_args_list},
                         {'/115/library/Actor/[test1] Neutral title', '/115/staging/test1'})

    def test_orphaned_batch_after_replacement_never_exposes_old_resource(self):
        with db.get_db() as conn:
            link_id = conn.execute('SELECT id FROM video_source_links').fetchone()[0]
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('test1','/115/staging/test1','/115/library/Actor/[test1] Neutral title','resolved','now')")
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,task_id,staging_folder,state) VALUES('test1',?,?,'/115/staging/test1','success')", (link_id, self.task_id))
            conn.execute("UPDATE download_tasks SET status='superseded'")
            conn.execute('UPDATE videos SET magnet=?', (OTHER,))
        with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect:
            current = self.api.snapshot('test1')
        self.assertEqual(current['candidates'], [])
        self.assertTrue(any('批次' in warning for warning in current['warnings']))
        inspect.assert_not_called()

    def test_batch_without_current_primary_anchor_cannot_expand_old_members(self):
        with db.get_db() as conn:
            sync_source_links(conn, self.video_id, [MAIN, OTHER])
            other_link = conn.execute('SELECT id FROM video_source_links WHERE magnet=?', (OTHER,)).fetchone()[0]
            old_task = conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder,staging_folder) VALUES('test1',?,'success','/115/library/test1-old','/115/staging/test1-old')", (OTHER,)).lastrowid
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('test1','/115/staging/test1-old','/115/library/test1-old','resolved','now')")
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,task_id,staging_folder,state) VALUES('test1',?,?,'/115/staging/test1-old','success')", (other_link, old_task))
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect) as inspect:
            current = self.api.snapshot('test1')
        self.assertEqual({call.args[0] for call in inspect.call_args_list},
                         {'/115/library/Actor/[test1] Neutral title', '/115/staging/test1'})
        self.assertTrue(any('批次' in warning for warning in current['warnings']))

    def test_excluded_primary_member_still_anchors_valid_batch_but_only_included_extensions(self):
        with db.get_db() as conn:
            sync_source_links(conn, self.video_id, [MAIN, OTHER])
            links = {row['magnet']: row['id'] for row in conn.execute('SELECT id,magnet FROM video_source_links')}
            other_task = conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder,staging_folder) VALUES('test1',?,'success','/115/library/Actor/[test1] Neutral title','/115/staging/test1/resource-other')", (OTHER,)).lastrowid
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('test1','/115/staging/test1','/115/library/Actor/[test1] Neutral title','resolved','now')")
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,task_id,staging_folder,included,state) VALUES('test1',?,?,'/115/staging/test1',0,'success')", (links[MAIN], self.task_id))
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,task_id,staging_folder,included,state) VALUES('test1',?,?,'/115/staging/test1/resource-other',1,'success')", (links[OTHER], other_task))
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect) as inspect:
            current = self.api.snapshot('test1')
        self.assertEqual({call.args[0] for call in inspect.call_args_list},
                         {'/115/library/Actor/[test1] Neutral title', '/115/staging/test1',
                          '/115/staging/test1/resource-other'})
        self.assertFalse(any('批次' in warning for warning in current['warnings']))

    def test_inconsistent_anchor_paths_cannot_override_current_primary_folder(self):
        with db.get_db() as conn:
            link_id = conn.execute('SELECT id FROM video_source_links').fetchone()[0]
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('test1','/115/staging/test1-old','/115/library/test1-old','resolved','now')")
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,task_id,staging_folder,state) VALUES('test1',?,?,'/115/staging/test1-old','success')", (link_id, self.task_id))
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect) as inspect:
            current = self.api.snapshot('test1')
        self.assertEqual({call.args[0] for call in inspect.call_args_list},
                         {'/115/library/Actor/[test1] Neutral title', '/115/staging/test1'})
        self.assertTrue(any('批次' in warning for warning in current['warnings']))

    def test_archived_batch_with_current_primary_anchor_remains_previewable(self):
        archive = '/115/archive/Actor/[test1] Neutral title'
        with db.get_db() as conn:
            link_id = conn.execute('SELECT id FROM video_source_links').fetchone()[0]
            conn.execute("UPDATE videos SET media_type='collection',mdc_status='collection_archived'")
            conn.execute('UPDATE download_tasks SET dest_folder=?,staging_folder=?', (archive, archive))
            conn.execute("INSERT INTO video_resource_batches(video_code,root,dest_folder,state,created_at) VALUES('test1',?,?,'archived','now')", (archive, archive))
            conn.execute("INSERT INTO video_resource_members(video_code,link_id,task_id,staging_folder,state) VALUES('test1',?,?,?,'success')", (link_id, self.task_id, archive))
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed('one.mp4', 'two.mp4')) as inspect:
            current = self.api.snapshot('test1')
        inspect.assert_called_once_with(archive, preserve_physical=True)
        self.assertEqual(len(current['candidates']), 2)
        self.assertTrue(all(c['source_kind'] == 'archived' for c in current['candidates']))
        self.assertFalse(any('批次' in warning for warning in current['warnings']))

    def test_missing_original_is_honest_and_does_not_guess_a_template_or_emby_path(self):
        with db.get_db() as conn:
            conn.execute('DELETE FROM download_tasks')
        with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect:
            current = self.api.snapshot('test1')
        self.assertEqual(current['candidates'], [])
        self.assertTrue(current['warnings'] or current['message'])
        inspect.assert_not_called()

    def test_mdc_moved_file_does_not_make_staging_leftovers_published(self):
        def only_leftovers(folder, **kwargs):
            return self.landed() if '/library/' in folder else self.landed('disc/unused.mp4')
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=only_leftovers):
            current = self.api.snapshot('test1')
        self.assertEqual([c['source_kind'] for c in current['candidates']], ['staging'])
        self.assertTrue(any('MDC' in warning or '发布' in warning for warning in current['warnings']))

    def test_stale_db_or_file_revision_cannot_generate_preview(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect):
            current = self.api.snapshot('test1')
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET dest_folder='/115/library/test1-moved'")
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect), \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            with self.assertRaisesRegex(ValueError, '变化|刷新'):
                self.api.preview_candidate('test1', current['candidates'][0]['id'], current['revision'])
        preview.assert_not_called()
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect):
            current = self.api.snapshot('test1')
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed('changed.mp4')), \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            with self.assertRaisesRegex(ValueError, '变化|刷新'):
                self.api.preview_candidate('test1', current['candidates'][0]['id'], current['revision'])
        preview.assert_not_called()

    def test_other_film_candidate_and_arbitrary_path_are_not_accepted(self):
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos(code,title,detail_url,magnet) VALUES('other2','Other','https://example.test/other2',?)", (OTHER,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder) VALUES('other2',?,'success','/115/library/other2')", (OTHER,))
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect):
            current = self.api.snapshot('test1')
            other = self.api.snapshot('other2')
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect), \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            for candidate in (other['candidates'][0]['id'], '../private.mp4', '/115/private.mp4', '0' * 64):
                with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                    self.api.preview_candidate('test1', candidate, current['revision'])
        preview.assert_not_called()

    def test_db_context_change_during_remote_scan_is_rejected(self):
        def changed(folder, **kwargs):
            with db.get_db() as conn:
                conn.execute("UPDATE videos SET magnet=? WHERE code='test1'", (OTHER,))
            return self.landed('test1.mp4')
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=changed):
            with self.assertRaisesRegex(ValueError, '变化|刷新'):
                self.api.snapshot('test1')

    def test_invalid_or_wide_parent_folder_does_not_get_scanned(self):
        for root in ('/115', '/115/library', '/115/library/Actor', '/115/../private/test1', '/115/staging\\test1'):
            with self.subTest(root=root):
                with db.get_db() as conn:
                    conn.execute('UPDATE download_tasks SET dest_folder=?,staging_folder=NULL', (root,))
                with patch.object(CD2Client, 'inspect_main_video_candidates') as inspect:
                    current = self.api.snapshot('test1')
                self.assertEqual(current['candidates'], [])
                self.assertTrue(current['warnings'])
                inspect.assert_not_called()

    def test_candidate_paths_from_remote_listing_are_validated(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', return_value=self.landed('../outside.mp4', '/outside.mp4', 'safe.mp4')):
            current = self.api.snapshot('test1')
        self.assertTrue(current['candidates'])
        self.assertTrue(all(c['path'] == 'safe.mp4' for c in current['candidates']))

    def test_remote_errors_are_redacted(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=RuntimeError('private token')):
            current = self.api.snapshot('test1')
        self.assertNotIn('private token', str(current))
        self.assertEqual(current['candidates'], [])
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect):
            current = self.api.snapshot('test1')
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.inspect), \
             patch.object(CD2Client, 'get_file_preview_url', side_effect=RuntimeError('private token')):
            with self.assertRaisesRegex(RuntimeError, '播放地址') as raised:
                self.api.preview_candidate('test1', current['candidates'][0]['id'], current['revision'])
        self.assertNotIn('private token', str(raised.exception))


class CompletedMDCPrimaryPreviewTests(unittest.TestCase):
    landed = staticmethod(PrimaryResourcePreviewTests.landed)
    business_rows = PrimaryResourcePreviewTests.business_rows
    tearDown = PrimaryResourcePreviewTests.tearDown

    def setUp(self):
        PrimaryResourcePreviewTests.setUp(self)
        self.task_db = Path(self.tmp.name) / 'mdc.db'
        self.output_root = Path(self.tmp.name) / 'mdc_output'
        self.output_root.mkdir()
        self.prefix = '/host/CloudDrive/archive'
        self.source = '/host/CloudDrive/library/Actor/[test1] Neutral title/[test1] Neutral title.mp4'
        self.target = self.prefix + '/Actor/[test1] Neutral title/test1.mp4'
        self.mapped_folder = '/115/archive/Actor/[test1] Neutral title'
        self.nfo = self.output_root / 'Actor/[test1] Neutral title/test1.nfo'
        self.nfo.parent.mkdir(parents=True)
        self.nfo.write_text('<movie><uniqueid>test1</uniqueid></movie>')
        with sqlite3.connect(self.task_db) as conn:
            conn.execute('CREATE TABLE task(id INTEGER PRIMARY KEY,status INTEGER,source_path TEXT,target_path TEXT,created_at TEXT,started_at TEXT,end_at TEXT)')
            conn.execute("INSERT INTO task VALUES(1,2,?,?, '2026-10-15T10:01:00+08:00','2026-10-15T10:01:01+08:00','2026-10-15T10:02:00+08:00')", (self.source, self.target))
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET created_at='2026-10-15T10:00:00+08:00',updated_at='2026-10-15T10:00:05+08:00'")
        os.environ.update({'CNMUSE_MDC_TASK_DB': str(self.task_db),
                           'CNMUSE_MDC_NFO_ROOT': str(self.output_root),
                           'CNMUSE_MDC_TARGET_PREFIX': self.prefix})

    def mapped_inspect(self, folder, **kwargs):
        if folder == self.mapped_folder:
            return self.landed('test1.mp4', 'unrelated.mp4', 'nested/test1.mp4')
        return self.landed()

    def mdc_snapshot(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.mapped_inspect):
            return self.api.snapshot('test1')

    def test_completed_mdc_output_resolves_only_exact_nfo_verified_file(self):
        before = self.business_rows()
        db_before = self.task_db.read_bytes()
        current = self.mdc_snapshot()
        self.assertEqual([c['path'] for c in current['candidates']], ['test1.mp4'])
        candidate = current['candidates'][0]
        self.assertEqual(candidate['source_kind'], 'published')
        self.assertIn('MDC', candidate['source_label'])
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.mapped_inspect), \
             patch.object(CD2Client, 'get_file_preview_url', return_value='https://preview.example.test/file') as preview:
            self.api.preview_candidate('test1', candidate['id'], current['revision'])
        preview.assert_called_once_with(self.mapped_folder + '/test1.mp4')
        self.assertEqual(before, self.business_rows())
        self.assertEqual(db_before, self.task_db.read_bytes())

    def test_mdc_target_outside_operator_prefix_is_rejected(self):
        with sqlite3.connect(self.task_db) as conn:
            conn.execute("UPDATE task SET target_path='/host/CloudDrive/elsewhere/test1.mp4'")
        current = self.mdc_snapshot()
        self.assertEqual(current['candidates'], [])

    def test_mdc_source_must_match_exact_current_task_parent(self):
        for source in ('/host/CloudDrive/unrelated/test1.mp4',
                       '/host/CloudDrive/library/Actor/[test1] Neutral title--supplement/test1.mp4',
                       '/host/CloudDrive/library/Actor/prefix-[test1] Neutral title/test1.mp4'):
            with self.subTest(source=source):
                with sqlite3.connect(self.task_db) as conn:
                    conn.execute('UPDATE task SET source_path=?', (source,))
                self.assertEqual(self.mdc_snapshot()['candidates'], [])

    def test_old_replacement_identity_cannot_supply_mdc_output(self):
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET status='superseded'")
            conn.execute("UPDATE videos SET magnet=?", (OTHER,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,dest_folder,created_at) VALUES('test1',?,'success','/115/library/Actor/test1-new','2026-10-16T10:00:00+08:00')", (OTHER,))
        self.assertEqual(self.mdc_snapshot()['candidates'], [])

    def test_nfo_missing_wrong_identity_and_symlink_escape_are_rejected(self):
        self.nfo.unlink()
        self.assertEqual(self.mdc_snapshot()['candidates'], [])
        self.nfo.write_text('<movie><uniqueid>wrong2</uniqueid></movie>')
        self.assertEqual(self.mdc_snapshot()['candidates'], [])
        outside = Path(self.tmp.name) / 'outside.nfo'
        outside.write_text('<movie><uniqueid>test1</uniqueid></movie>')
        self.nfo.unlink()
        self.nfo.symlink_to(outside)
        self.assertEqual(self.mdc_snapshot()['candidates'], [])

    def test_unambiguous_parser_alias_can_verify_nfo_but_ambiguous_alias_cannot(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET mdc_parser_code='alias2'")
        self.nfo.write_text('<movie><uniqueid>alias2</uniqueid></movie>')
        self.assertEqual(len(self.mdc_snapshot()['candidates']), 1)
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos(code,title,detail_url,mdc_parser_code) VALUES('other2','Other','https://example.test/other2','alias2')")
        self.assertEqual(self.mdc_snapshot()['candidates'], [])

    def test_mapping_conflicts_and_cross_output_directories_fail_closed(self):
        other_target = self.prefix + '/another/test1.mp4'
        other_nfo = self.output_root / 'another/test1.nfo'
        other_nfo.parent.mkdir()
        other_nfo.write_text('<movie><uniqueid>test1</uniqueid></movie>')
        with sqlite3.connect(self.task_db) as conn:
            conn.execute("INSERT INTO task VALUES(2,2,?,?, '2026-10-15T10:01:00+08:00','2026-10-15T10:01:01+08:00','2026-10-15T10:02:00+08:00')", (self.source.replace('/host/CloudDrive/', '/another/CloudDrive/'), self.target))
        self.assertEqual(self.mdc_snapshot()['candidates'], [])
        with sqlite3.connect(self.task_db) as conn:
            conn.execute('UPDATE task SET source_path=?,target_path=? WHERE id=2', (self.source, other_target))
        self.assertEqual(self.mdc_snapshot()['candidates'], [])

    def test_old_or_undated_mdc_evidence_is_not_assumed_to_describe_new_resource(self):
        for ended in ('2026-10-15T09:00:00+08:00', None):
            with self.subTest(ended=ended):
                with sqlite3.connect(self.task_db) as conn:
                    conn.execute('UPDATE task SET end_at=?', (ended,))
                self.assertEqual(self.mdc_snapshot()['candidates'], [])

    def test_nfo_and_task_evidence_are_part_of_preview_revision(self):
        current = self.mdc_snapshot()
        self.assertTrue(current['candidates'])
        self.nfo.write_text('<movie>\n<uniqueid>test1</uniqueid>\n</movie>')
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.mapped_inspect), \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            with self.assertRaisesRegex(ValueError, '变化|刷新'):
                self.api.preview_candidate('test1', current['candidates'][0]['id'], current['revision'])
        preview.assert_not_called()
        current = self.mdc_snapshot()
        with sqlite3.connect(self.task_db) as conn:
            conn.execute("UPDATE task SET end_at='2026-10-15T10:03:00+08:00'")
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=self.mapped_inspect), \
             patch.object(CD2Client, 'get_file_preview_url') as preview:
            with self.assertRaisesRegex(ValueError, '变化|刷新'):
                self.api.preview_candidate('test1', current['candidates'][0]['id'], current['revision'])
        preview.assert_not_called()

    def test_evidence_changed_during_remote_listing_is_rejected(self):
        def changed(folder, **kwargs):
            if folder == self.mapped_folder:
                self.nfo.write_text('<movie>\n<uniqueid>test1</uniqueid>\n</movie>')
            return self.mapped_inspect(folder, **kwargs)
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=changed):
            with self.assertRaisesRegex(ValueError, '变化|刷新'):
                self.api.snapshot('test1')


if __name__ == '__main__':
    unittest.main()
