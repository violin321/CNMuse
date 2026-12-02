"""Invalid retained audit evidence cannot break the shared-resource read endpoint."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app.api import app
from app.cd2_client import CD2Client
from app.security import SESSION_COOKIE_NAME, create_control_session


PRIMARY = 'magnet:?xt=urn:btih:' + 'A' * 40
OLD = 'magnet:?xt=urn:btih:' + 'B' * 40


class SharedResourceSnapshotSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO videos(code,title,detail_url,magnet) VALUES('current','current','https://example.test/current',?)", (PRIMARY,))
            self.task_id = conn.execute("""INSERT INTO download_tasks
                (video_code,magnet,status,staging_folder,dest_folder)
                VALUES('current',?,'superseded','/115/staging/old','/115/library/current')""", (OLD,)).lastrowid
            self.old_video = dict(conn.execute("SELECT * FROM videos WHERE code='current'").fetchone())
            self.old_video.update(magnet=OLD, title='historical', actor_name='actor', media_type='movie')
            self.old_task = dict(conn.execute('SELECT * FROM download_tasks WHERE id=?', (self.task_id,)).fetchone())
            self.old_task['status'] = 'success'
            self.retained_id = conn.execute("""INSERT INTO video_resource_replacements
                (video_code,old_magnet,new_magnet,expected_revision,old_snapshot,new_staging_folder,created_at)
                VALUES('current',?,?,'revision','{}','/115/staging/new','now')""", (OLD, PRIMARY)).lastrowid
            conn.execute("""INSERT INTO retained_resource_candidates
                (resource_id,video_code,candidate_path,name,state,first_seen_at,last_seen_at,updated_at)
                VALUES(?,'current','old.mp4','old.mp4','pending_review','now','now','now')""", (self.retained_id,))
        self.env = patch.dict(os.environ, {'CNMUSE_USERNAME': 'retained-test', 'CNMUSE_PASSWORD': 'test-only-password'})
        self.env.start()
        self.client = TestClient(app)
        self.client.cookies.set(SESSION_COOKIE_NAME, create_control_session())

    def tearDown(self):
        self.env.stop()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def snapshot(self, value):
        with db.get_db() as conn:
            conn.execute('UPDATE video_resource_replacements SET old_snapshot=? WHERE id=?', (value, self.retained_id))

    def valid_snapshot(self):
        return {'video': dict(self.old_video), 'tasks': [dict(self.old_task)]}

    def read(self):
        with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('GET must not scan')):
            response = self.client.get('/api/videos/current/shared-resource')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_malformed_retained_video_evidence_is_skipped_with_a_warning(self):
        values = ['not json', 'null', '[]', '1', '{}',
                  '{"video":null}', '{"video":[]}', '{"video":1}', '{"video":"wrong"}',
                  '{"video":{}}', '{"video":{"code":null}}', '{"video":{"code":123}}',
                  '{"video":{"code":"other"}}', '{"video":{"code":["current"]}}']
        for value in values:
            with self.subTest(value=value):
                self.snapshot(value)
                leftovers = self.client.get('/api/videos/current/collection-leftovers', params={'resource_id': self.retained_id})
                self.assertEqual(leftovers.status_code, 409, leftovers.text)
                data = self.read()
                self.assertEqual(data['candidates'], [])
                self.assertFalse(any(row.get('resource_id') for row in data['related_videos']))
                self.assertIn('旧资源', data['warning'])
                self.assertIn('跳过', data['warning'])
                self.assertNotIn('wrong', data['warning'])
                with db.get_db() as conn:
                    self.assertEqual(conn.execute('SELECT old_snapshot FROM video_resource_replacements WHERE id=?', (self.retained_id,)).fetchone()[0], value)

    def test_valid_retained_origin_and_candidates_remain_reachable(self):
        self.snapshot(json.dumps(self.valid_snapshot()))
        data = self.read()
        self.assertEqual(data['warning'], '')
        old = next(row for row in data['related_videos'] if row.get('resource_id'))
        self.assertEqual((old['code'], old['title'], old['resource_id']), ('current', 'historical', self.retained_id))
        self.assertEqual(data['candidates'][0]['candidate_path'], 'old.mp4')
        self.assertEqual(data['candidates'][0]['resource_id'], self.retained_id)
        leftovers = self.client.get('/api/videos/current/collection-leftovers', params={'resource_id': self.retained_id})
        self.assertEqual(leftovers.status_code, 200, leftovers.text)
        self.assertEqual(leftovers.json()['source_folder'], self.old_task['staging_folder'])

    def test_malformed_retained_task_evidence_rejects_http_actions_and_hides_bad_entry(self):
        missing = object()
        cases = [
            ('missing tasks', missing), ('null tasks', None), ('object tasks', {}),
            ('string tasks', 'wrong'), ('scalar tasks', 1), ('non-object task', [None]),
            ('missing status', [{key: value for key, value in self.old_task.items() if key != 'status'}]),
            ('no successful task', [dict(self.old_task, status='failed')]),
            ('invalid id', [dict(self.old_task, id=True)]),
            ('missing staging', [{key: value for key, value in self.old_task.items() if key != 'staging_folder'}]),
            ('invalid staging', [dict(self.old_task, staging_folder=[])]),
            ('invalid destination', [dict(self.old_task, dest_folder=None)]),
            ('unsafe paths', [dict(self.old_task, staging_folder='/115/library/current/inside')]),
            ('mismatched task origin', [dict(self.old_task, video_code='other')]),
        ]
        cases.extend(('invalid id ' + repr(value), [dict(self.old_task, id=value)]) for value in (None, '1', 0, -1, 2**63))
        cases.extend(('invalid destination ' + repr(value), [dict(self.old_task, dest_folder=value)]) for value in ('', ' ', [], 123))
        cases.extend(('invalid magnet ' + repr(value), [dict(self.old_task, magnet=value)]) for value in (None, '', [], PRIMARY))
        cases.extend([('missing task magnet', [{key: value for key, value in self.old_task.items() if key != 'magnet'}]),
                      ('missing task code', [{key: value for key, value in self.old_task.items() if key != 'video_code'}])])
        for label, tasks in cases:
            with self.subTest(case=label):
                snapshot = self.valid_snapshot()
                if tasks is missing:
                    snapshot.pop('tasks')
                else:
                    snapshot['tasks'] = tasks
                encoded = json.dumps(snapshot)
                self.snapshot(encoded)
                with patch.object(CD2Client, 'inspect_main_video_candidates', side_effect=AssertionError('invalid snapshot must not scan')):
                    leftovers = self.client.get('/api/videos/current/collection-leftovers', params={'resource_id': self.retained_id})
                    self.assertEqual(leftovers.status_code, 409, leftovers.text)
                    refreshed = self.client.post('/api/videos/current/collection-leftovers/refresh', params={'resource_id': self.retained_id})
                    self.assertEqual(refreshed.status_code, 409, refreshed.text)
                    data = self.read()
                self.assertEqual(data['candidates'], [])
                self.assertFalse(any(row.get('resource_id') for row in data['related_videos']))
                self.assertIn('旧资源', data['warning'])
                with db.get_db() as conn:
                    self.assertEqual(conn.execute('SELECT old_snapshot FROM video_resource_replacements WHERE id=?', (self.retained_id,)).fetchone()[0], encoded)
                    self.assertEqual(conn.execute('SELECT state FROM retained_resource_candidates WHERE resource_id=?', (self.retained_id,)).fetchone()[0], 'pending_review')

    def test_retained_task_selection_uses_largest_successful_id(self):
        with db.get_db() as conn:
            newer_id = conn.execute("""INSERT INTO download_tasks
                (video_code,magnet,status,staging_folder,dest_folder)
                VALUES('current',?,'superseded','/115/staging/newer-old','/115/library/current')""", (OLD,)).lastrowid
            newer = dict(conn.execute('SELECT * FROM download_tasks WHERE id=?', (newer_id,)).fetchone())
            newer['status'] = 'success'
        snapshot = self.valid_snapshot()
        snapshot['tasks'] = [newer, dict(self.old_task)]
        self.snapshot(json.dumps(snapshot))
        response = self.client.get('/api/videos/current/collection-leftovers', params={'resource_id': self.retained_id})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['source_folder'], newer['staging_folder'])

    def test_irrelevant_malformed_task_history_is_skipped(self):
        snapshot = self.valid_snapshot()
        snapshot['tasks'].extend([None, [], 'wrong', {}, {'status': 'failed', 'id': 'legacy'}])
        self.snapshot(json.dumps(snapshot))
        response = self.client.get('/api/videos/current/collection-leftovers', params={'resource_id': self.retained_id})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['source_folder'], self.old_task['staging_folder'])
        self.assertEqual(self.read()['warning'], '')

    def test_invalid_successful_id_cannot_fall_back_to_another_task(self):
        snapshot = self.valid_snapshot()
        snapshot['tasks'].append(dict(self.old_task, id='newer'))
        self.snapshot(json.dumps(snapshot))
        response = self.client.get('/api/videos/current/collection-leftovers', params={'resource_id': self.retained_id})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('跳过', self.read()['warning'])

    def test_current_task_destination_change_hides_retained_entry(self):
        self.snapshot(json.dumps(self.valid_snapshot()))
        with db.get_db() as conn:
            conn.execute("UPDATE download_tasks SET dest_folder='/115/library/changed' WHERE id=?", (self.task_id,))
        data = self.read()
        self.assertEqual(data['candidates'], [])
        self.assertIn('跳过', data['warning'])
        response = self.client.get('/api/videos/current/collection-leftovers', params={'resource_id': self.retained_id})
        self.assertEqual(response.status_code, 409, response.text)

    def test_unrelated_malformed_history_does_not_add_a_warning(self):
        with db.get_db() as conn:
            conn.execute("UPDATE video_resource_replacements SET video_code='unrelated',old_magnet=?", (OLD,))
        self.snapshot('not json')
        data = self.read()
        self.assertEqual(data['warning'], '')
        self.assertEqual(data['candidates'], [])


if __name__ == '__main__':
    unittest.main()
