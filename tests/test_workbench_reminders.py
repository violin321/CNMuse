"""Reminder facets keep independent work visible even behind another stage."""
import json
import os
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import database as db
from app.cd2_client import CD2Client
from app.workbench import list_workbench, router


class WorkbenchReminderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'reminders.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors(id,name,tag_url,is_subscribed,subscription_start_date) VALUES(1,'测试艺人','https://example.test/actor',1,'all')")
            for code, mdc, subscribed in [('review', 'collection_review', True), ('publish', 'success', True), ('outside', 'collection_review', False)]:
                magnet = 'magnet:?xt=urn:btih:' + {'review': '1', 'publish': 'a', 'outside': 'b'}[code] * 40
                video_id = conn.execute("INSERT INTO videos(code,title,detail_url,magnet,in_emby,download_status,mdc_status) VALUES(?,?,?,?,1,'success',?)", (code, code, 'https://example.test/' + code, magnet, mdc)).lastrowid
                if subscribed:
                    conn.execute('INSERT INTO video_actors(video_id,actor_id,is_primary) VALUES(?,1,1)', (video_id,))
                if code == 'outside':
                    continue
                link_id = conn.execute("INSERT INTO video_source_links(video_id,identity,magnet,position,first_seen_at,last_seen_at) VALUES(?,?,?,1,'2026-10-19','2026-10-19')", (video_id, 'extra:' + code, 'magnet:?xt=urn:btih:' + 'c' * 40)).lastrowid
                batch_id = conn.execute("INSERT INTO supplement_batches(video_id,root,dest_folder,state,base_identity,created_at,updated_at) VALUES(?,?,?,?,?,'2026-10-19','2026-10-19')", (video_id, '/staging/' + code, '/library/' + code, 'review' if code == 'review' else 'reviewed', CD2Client.magnet_identity(magnet))).lastrowid
                conn.execute("INSERT INTO supplement_members(batch_id,link_id,identity,magnet,staging_folder,status,decision,selected_paths,created_at,updated_at) VALUES(?,?,?,?,?,'success',?,?,'2026-10-19','2026-10-19')", (batch_id, link_id, 'extra:' + code, 'magnet:?xt=urn:btih:' + 'c' * 40, '/staging/' + code + '/file', 'pending' if code == 'review' else 'parts', json.dumps(['one.mp4', 'two.mp4'])))
                if code == 'review':
                    conn.execute("INSERT INTO supplement_publications(id,video_id,batch_id,request_key,revision,kind,layout,state,manifest,created_at,updated_at) VALUES('p',?,?,'key','revision','supplement','single','needs_review','{}','2026-10-19','2026-10-19')", (video_id, batch_id))

    def tearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    def listing(self, **kwargs):
        return list_workbench(**dict(dict(scope='subscription', stage='pending', q='', actor='', page=1, limit=20), **kwargs))

    def test_independent_reminders_count_films_without_stage_or_pagination_loss(self):
        result = self.listing(stage='done', page=20, limit=1)
        reminders = {r['id']: r['count'] for r in result['reminders']}
        self.assertEqual(reminders['resources'], 1)
        self.assertEqual(reminders['supplement_review'], 1)
        self.assertEqual(reminders['supplement_publish'], 1)  # two files, one film
        self.assertEqual(reminders['issues'], 1)
        self.assertEqual(result['total'], 0)

    def test_reminder_filter_reaches_work_hidden_behind_primary_stage(self):
        result = self.listing(stage='all', reminder='supplement_review')
        self.assertEqual([r['code'] for r in result['items']], ['review'])
        self.assertEqual(result['items'][0]['stage'], 'review')
        self.assertTrue(result['items'][0]['in_emby'])
        result = self.listing(stage='all', reminder='issues')
        self.assertEqual([r['code'] for r in result['items']], ['review'])

    def test_reminders_follow_scope_and_search_and_disappear_after_resolution(self):
        self.assertEqual(next(r['count'] for r in self.listing(scope='all')['reminders'] if r['id'] == 'resources'), 2)
        self.assertTrue(all(r['count'] == 0 for r in self.listing(q='absent')['reminders']))
        with db.get_db() as conn:
            conn.execute("UPDATE supplement_batches SET state='reviewed' WHERE state='review'")
            conn.execute("UPDATE supplement_members SET decision='unrelated' WHERE decision='pending'")
        self.assertEqual(next(r['count'] for r in self.listing()['reminders'] if r['id'] == 'supplement_review'), 0)

    def test_invalid_reminder_is_rejected_by_http_interface(self):
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)
        self.assertEqual(client.get('/api/workbench', params={'reminder': 'invalid'}).status_code, 422)
        response = client.get('/api/workbench', params={'reminder': 'supplement_review', 'stage': 'all'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r['code'] for r in response.json()['items']], ['review'])

    def test_unconfirmed_transfer_keeps_a_visible_action_without_resubmission(self):
        for error in ['', 'CD2 提交结果未确认']:
            with self.subTest(error=error), db.get_db() as conn:
                conn.execute("DELETE FROM download_tasks WHERE video_code='outside'")
                conn.execute("UPDATE videos SET in_emby=0,mdc_status='none',download_status='pending' WHERE code='outside'")
                conn.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder,error_message) VALUES('outside',?,'pending','/staging/outside',?)", ('magnet:?xt=urn:btih:' + 'b' * 40, error))
            result = self.listing(scope='all', q='outside', stage='all', reminder='issues')
            self.assertEqual(result['total'], 1)
            self.assertEqual(result['items'][0]['stage'], 'transfer_uncertain')
            from app.workbench import queue_workbench, WorkbenchQueueRequest
            queued = queue_workbench(WorkbenchQueueRequest(action='submit', codes=['outside']))
            self.assertEqual(queued['queued_count'], 0)

    def test_source_decision_closes_its_reminder_and_next_generation_reopens(self):
        from app.source_review import record_observation
        from app.source_change_review import keep_primary_source
        from app.source_resources import resource_snapshot
        with db.get_db() as conn:
            record_observation(conn, 'publish', ['magnet:?xt=urn:btih:' + 'd' * 40])
        result = self.listing(q='publish', stage='all', reminder='source_change')
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['stage'], 'source_change')
        revision = resource_snapshot('publish')['source_review']['source_revision']
        keep_primary_source('publish', source_revision=revision)
        result = self.listing(q='publish', stage='all', reminder='source_change')
        self.assertEqual(result['total'], 0)
        # Closing one decision does not consume the independently reviewed files.
        self.assertEqual(self.listing(q='publish', stage='all')['items'][0]['stage'], 'supplement_publish')
        with db.get_db() as conn:
            record_observation(conn, 'publish', ['magnet:?xt=urn:btih:' + 'd' * 40])
        self.assertEqual(self.listing(q='publish', stage='all', reminder='source_change')['total'], 0)
        with db.get_db() as conn:
            record_observation(conn, 'publish', ['magnet:?xt=urn:btih:' + 'e' * 40])
        self.assertEqual(self.listing(q='publish', stage='all', reminder='source_change')['total'], 1)

    def test_shared_review_remains_visible_beside_source_change(self):
        from app.source_review import record_observation
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet=(SELECT magnet FROM videos WHERE code='publish'),in_emby=0,mdc_status='none' WHERE code='outside'")
            record_observation(conn, 'outside', ['magnet:?xt=urn:btih:' + 'd' * 40])
        result = self.listing(scope='all', q='outside', stage='all', reminder='resources')
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['stage'], 'source_change')
        self.assertEqual(result['items'][0]['shared_review_pending_count'], 1)
        self.assertEqual(self.listing(scope='all', q='outside', stage='all', reminder='source_change')['total'], 1)

    def test_older_unknown_submission_survives_later_success_and_unrelated_job(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET mdc_status='none' WHERE code='outside'")
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('outside',?,'pending')", ('magnet:?xt=urn:btih:' + 'd' * 40,))
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('outside',?,'success')", ('magnet:?xt=urn:btih:' + 'b' * 40,))
            conn.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('verify_mdc_result','{\"code\":\"outside\"}','running','2026-10-19','2026-10-19')")
        result = self.listing(scope='all', q='outside', stage='all', reminder='issues')
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['unconfirmed_transfer_count'], 1)
        self.assertEqual(result['items'][0]['latest_task_status'], 'success')
        with db.get_db() as conn:
            conn.execute("UPDATE background_jobs SET status='success'")
        self.assertEqual(self.listing(scope='all', q='outside', stage='all')['items'][0]['stage'], 'transfer_uncertain')

    def test_pending_reservation_is_not_unknown_while_transfer_job_runs(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET mdc_status='none',in_emby=0 WHERE code='outside'")
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('outside',?,'pending')", ('magnet:?xt=urn:btih:' + 'b' * 40,))
            conn.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) VALUES('push_source_resources','{\"code\":\"outside\"}','running','2026-10-19','2026-10-19')")
        self.assertEqual(self.listing(scope='all', q='outside', stage='all', reminder='issues')['total'], 0)
        self.assertEqual(self.listing(scope='all', q='outside', stage='all')['items'][0]['stage'], 'background_processing')

    def test_retained_count_requires_matching_video_evidence(self):
        with db.get_db() as conn:
            task_id = conn.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder,dest_folder) VALUES('outside',?,'superseded','/115/staging/outside','/115/library/outside')", ('magnet:?xt=urn:btih:' + 'd' * 40,)).lastrowid
            snapshot = {'video': {'code': 'outside', 'title': 'outside'}, 'tasks': [{'id': task_id, 'video_code': 'outside', 'magnet': 'magnet:?xt=urn:btih:' + 'd' * 40, 'status': 'success', 'staging_folder': '/115/staging/outside', 'dest_folder': '/115/library/outside'}]}
            resource_id = conn.execute("INSERT INTO video_resource_replacements(video_code,old_magnet,new_magnet,expected_revision,old_snapshot,new_staging_folder,created_at) VALUES('outside',?,?,'revision',?,'/115/staging/new','now')", ('magnet:?xt=urn:btih:' + 'd' * 40, 'magnet:?xt=urn:btih:' + 'b' * 40, json.dumps(snapshot))).lastrowid
            conn.execute("INSERT INTO retained_resource_candidates(resource_id,video_code,candidate_path,name,state,first_seen_at,last_seen_at,updated_at) VALUES(?,'outside','old.mp4','old.mp4','pending_review','now','now','now')", (resource_id,))
        self.assertEqual(self.listing(scope='all', q='outside', stage='all')['items'][0]['retained_candidate_count'], 1)
        for video in [None, [], 1, {}, {'code': 'other'}]:
            with self.subTest(video=video), db.get_db() as conn:
                snapshot['video'] = video
                conn.execute('UPDATE video_resource_replacements SET old_snapshot=? WHERE id=?', (json.dumps(snapshot), resource_id))
            self.assertEqual(self.listing(scope='all', q='outside', stage='all')['items'][0]['retained_candidate_count'], 0)
        snapshot['video'] = {'code': 'outside', 'title': 'outside'}
        for destination in [None, '', '/115/staging/outside/child', '/115/library/other']:
            with self.subTest(destination=destination), db.get_db() as conn:
                snapshot['tasks'][0]['dest_folder'] = destination
                conn.execute('UPDATE video_resource_replacements SET old_snapshot=? WHERE id=?', (json.dumps(snapshot), resource_id))
            self.assertEqual(self.listing(scope='all', q='outside', stage='all')['items'][0]['retained_candidate_count'], 0)
        snapshot['tasks'][0]['dest_folder'] = '/115/library/outside'
        valid_task = snapshot['tasks'][0].copy()
        with db.get_db() as conn:
            snapshot['tasks'] = [valid_task, None, [], 'legacy', {}, {'status': 'failed', 'id': 'legacy'}]
            conn.execute('UPDATE video_resource_replacements SET old_snapshot=? WHERE id=?', (json.dumps(snapshot), resource_id))
        self.assertEqual(self.listing(scope='all', q='outside', stage='all')['items'][0]['retained_candidate_count'], 1)
        for invalid_id in [None, True, -1, 'invalid', 2**63]:
            with self.subTest(task_id=invalid_id), db.get_db() as conn:
                snapshot['tasks'] = [valid_task, {**valid_task, 'id': invalid_id}]
                conn.execute('UPDATE video_resource_replacements SET old_snapshot=? WHERE id=?', (json.dumps(snapshot), resource_id))
            self.assertEqual(self.listing(scope='all', q='outside', stage='all')['items'][0]['retained_candidate_count'], 0)
