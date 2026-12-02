"""Real reconciliation seam, temporary SQLite/sidecars, mocked external I/O."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import database as db
from app import reviewed_media_bindings as rb
from app.emby_client import EmbyClient, _item_code


class ReviewedMediaBindingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = db.DB_PATH
        db.DB_PATH = str(Path(self.tmp.name)/'test.db')
        self.root = Path(self.tmp.name)/'nfos'
        self.root.mkdir()
        self.env = patch.dict(os.environ, {
            'CNMUSE_MDC_NFO_ROOT': str(self.root),
            'CNMUSE_NGI_METADATA_PREFIX': '/media/strm/sex/madou',
            'CNMUSE_MDC_TARGET_PREFIX': '/CloudNAS/CloudDrive/媒体库/sex/madou',
        })
        self.env.start()
        db.init_db()
        db.update_settings({'base_url': 'https://madouqu.com', 'emby_api_key': 'synthetic-key'})
        self.magnet = 'magnet:?xt=urn:btih:' + '1'*40
        self.proofs = []

    def tearDown(self):
        self.env.stop()
        db.DB_PATH = self.old_db
        self.tmp.cleanup()

    def fixture(self, code='jdsy-561', folder='JDSY-461', number='JDSY-561'):
        source = 'https://madouqu.com/video/'+code+'/'
        media = '/CloudNAS/CloudDrive/媒体库/sex/madou/actor/'+folder+'/'+folder+'.mp4'
        cloud = '/115open/媒体库/sex/madou/actor/'+folder+'/'+folder+'.mp4'
        directory = self.root/'actor'/folder
        directory.mkdir(parents=True)
        nfo = directory/(folder+'.nfo')
        nfo.write_text('<movie><num>'+number+'</num><title>'+number+' title</title>'
                       '<website>'+source+'</website></movie>')
        stream = directory/(folder+'.strm')
        stream.write_text(media+'\n')
        with db.get_db() as c:
            c.execute("INSERT INTO videos(code,title,detail_url,magnet,download_status,mdc_status,source) VALUES(?,?,?,?,'success','ready_for_mdc','madouqu')",
                      (code, 'title', source, self.magnet))
            video_id = c.execute('SELECT last_insert_rowid()').fetchone()[0]
            c.execute("INSERT INTO download_tasks(video_id,video_code,magnet,status) VALUES(?,?,?,'success')",
                      (video_id, code, self.magnet))
            task_id = c.execute('SELECT last_insert_rowid()').fetchone()[0]
        item = {'Id': 'item-'+str(video_id), 'Name': number+' title',
                'OriginalTitle': number+' title',
                'Path': '/media/strm/sex/madou/actor/'+folder+'/'+folder+'.strm',
                'MediaSources': [{'Path': media}]}
        proof = {'kind': 'source-reviewed-media-v1', 'video_id': video_id, 'code': code,
                 'detail_url': source, 'accepted_task_id': task_id,
                 'resource_sha256': rb._resource(self.magnet), 'emby_item_id': item['Id'],
                 'emby_path': item['Path'], 'nfo_sha256': hashlib.sha256(nfo.read_bytes()).hexdigest(),
                 'strm_sha256': hashlib.sha256(stream.read_bytes()).hexdigest(),
                 'media_path': media, 'cloud_path': cloud, 'media_bytes': 200_000_000,
                 'media_sha1': 'A'*40}
        self.proofs.append(proof)
        return video_id, item, proof

    def read_media(self, path):
        proof = next(p for p in self.proofs if p['cloud_path'] == path)
        return {'bytes': proof['media_bytes'], 'sha1': proof['media_sha1']}

    def install(self, video_id, item, proof):
        with db.get_db() as c:
            rb.install(c, video_id, item, proof, self.read_media)

    def sync(self, items, *, unavailable=False):
        response = Mock(status_code=200)
        response.json.return_value = {'Items': items, 'TotalRecordCount': len(items)}
        reader = Mock(side_effect=rb.BindingUnavailable('temporary')) if unavailable else self.read_media
        with patch('app.emby_client.requests.get', return_value=response), \
                patch('app.reviewed_media_bindings.media_reader', return_value=reader):
            return EmbyClient().sync_all_library_items()

    def test_numeric_prefix_is_a_distinct_real_identity(self):
        item = {'Name': '91CM-105 title', 'Path': '/m/91CM-105/91CM-105.strm'}
        self.assertEqual(_item_code(item), '91cm105')
        self.assertNotEqual(_item_code(item), 'cm105')

    def test_reviewed_source_can_keep_historical_conflicting_path(self):
        vid, item, proof = self.fixture()
        self.assertEqual(_item_code(item), '')
        self.install(vid, item, proof)
        result = self.sync([item])
        self.assertTrue(result['success'])
        with db.get_db() as c:
            row = c.execute('SELECT * FROM videos WHERE id=?', (vid,)).fetchone()
        self.assertEqual((row['in_emby'], row['emby_item_id']), (1, item['Id']))
        self.assertEqual(row['mdc_status'], 'ready_for_mdc')  # No success promotion.

    def test_reissue_has_exclusive_binding_not_original_completion(self):
        vid, item, proof = self.fixture('jdsy-280-2', 'JDSY-280', 'JDSY-280')
        with db.get_db() as c:
            c.execute("INSERT INTO videos(code,title,detail_url,mdc_status,in_emby) VALUES('jdsy-280','original','https://madouqu.com/video/jdsy-280/','success',1)")
        self.install(vid, item, proof)
        self.assertTrue(self.sync([item])['success'])
        with db.get_db() as c:
            rows = {r['code']: r['in_emby'] for r in c.execute('SELECT code,in_emby FROM videos')}
        self.assertEqual(rows, {'jdsy-280-2': 1, 'jdsy-280': 0})

    def test_changed_resource_invalidates_and_never_falls_back(self):
        vid, item, proof = self.fixture('tx88', 'TX-88', 'TX-88')
        self.install(vid, item, proof)
        with db.get_db() as c:
            c.execute('UPDATE videos SET magnet=? WHERE id=?',
                      ('magnet:?xt=urn:btih:'+'2'*40, vid))
        result = self.sync([item])
        self.assertEqual(result['reviewed_binding_conflicts'], 1)
        with db.get_db() as c:
            row = c.execute('SELECT in_emby,mdc_status FROM videos WHERE id=?', (vid,)).fetchone()
        self.assertEqual(tuple(row), (0, 'metadata_conflict'))

    def test_changed_nfo_invalidates(self):
        vid, item, proof = self.fixture()
        self.install(vid, item, proof)
        p = self.root/'actor/JDSY-461/JDSY-461.nfo'
        p.write_text(p.read_text().replace('title', 'tampered'))
        self.assertEqual(self.sync([item])['reviewed_binding_conflicts'], 1)

    def test_changed_physical_file_invalidates(self):
        vid, item, proof = self.fixture()
        self.install(vid, item, proof)
        response = Mock(status_code=200)
        response.json.return_value = {'Items': [item], 'TotalRecordCount': 1}
        with patch('app.emby_client.requests.get', return_value=response), \
                patch('app.reviewed_media_bindings.media_reader',
                      return_value=lambda path: {'bytes': 200_000_000, 'sha1': 'B'*40}):
            self.assertEqual(EmbyClient().sync_all_library_items()['reviewed_binding_conflicts'], 1)

    def test_transient_read_preserves_prior_state_and_timestamp(self):
        vid, item, proof = self.fixture()
        self.install(vid, item, proof)
        with db.get_db() as c:
            c.execute("UPDATE videos SET in_emby=1,emby_item_id=?,emby_synced_at='unchanged' WHERE id=?",
                      (item['Id'], vid))
        result = self.sync([item], unavailable=True)
        self.assertEqual(result['reviewed_binding_unavailable'], 1)
        with db.get_db() as c:
            row = c.execute('SELECT in_emby,emby_item_id,emby_synced_at FROM videos WHERE id=?', (vid,)).fetchone()
        self.assertEqual(tuple(row), (1, item['Id'], 'unchanged'))

    def test_absent_item_is_not_claimed(self):
        vid, item, proof = self.fixture()
        self.install(vid, item, proof)
        self.sync([item])
        self.assertTrue(self.sync([])['success'])
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT in_emby FROM videos WHERE id=?', (vid,)).fetchone()[0], 0)

    def test_single_lookup_uses_the_same_proof(self):
        vid, item, proof = self.fixture()
        self.install(vid, item, proof)
        response = Mock(status_code=200)
        response.json.return_value = {'Items': [item], 'TotalRecordCount': 1}
        with patch('app.emby_client.requests.get', return_value=response), \
                patch('app.reviewed_media_bindings.media_reader', return_value=self.read_media):
            self.assertEqual(EmbyClient().check_item_in_library('JDSY-561')['item_id'], item['Id'])

    def test_symlink_is_refused_before_registration(self):
        vid, item, proof = self.fixture()
        p = self.root/'actor/JDSY-461/JDSY-461.nfo'
        saved = p.with_suffix('.saved')
        p.rename(saved)
        p.symlink_to(saved)
        with self.assertRaises(rb.BindingConflict):
            self.install(vid, item, proof)
        with db.get_db() as c:
            self.assertEqual(rb.records(c), {})

    def test_wrong_website_cannot_be_registered_even_with_approved_hash(self):
        vid, item, proof = self.fixture()
        p = self.root/'actor/JDSY-461/JDSY-461.nfo'
        p.write_text(p.read_text().replace('/jdsy-561/', '/jdsy-461/'))
        proof['nfo_sha256'] = hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaises(rb.BindingConflict):
            self.install(vid, item, proof)

    def test_new_accepted_generation_invalidates_old_approval(self):
        vid, item, proof = self.fixture()
        self.install(vid, item, proof)
        with db.get_db() as c:
            c.execute("INSERT INTO download_tasks(video_id,video_code,magnet,status) VALUES(?,?,?,'success')",
                      (vid, 'jdsy-561', self.magnet))
        self.assertEqual(self.sync([item])['reviewed_binding_conflicts'], 1)

    def test_another_owner_cannot_steal_a_reserved_item(self):
        vid, item, proof = self.fixture('cm105', '91CM-105', 'CM105')
        self.install(vid, item, proof)
        with db.get_db() as c:
            c.execute("INSERT INTO videos(code,title,detail_url,mdc_status) VALUES('91cm105','other','https://madouqu.com/video/91cm105/','success')")
        self.assertTrue(self.sync([item])['success'])
        with db.get_db() as c:
            self.assertEqual(c.execute("SELECT in_emby FROM videos WHERE code='91cm105'").fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
