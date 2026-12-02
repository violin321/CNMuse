"""Source-page changes require an explicit snapshot, with the original kept."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app import source_review as review
from app import supplemental_resources as supplements
from app.api import app
from app.cd2_client import CD2Client
from app.jobs import execute_background_job
from app.security import SESSION_COOKIE_NAME, create_control_session
from app.source_change_review import assert_source_transfer, source_review_context
from app.source_resources import resource_snapshot, sync_source_links


def magnet(number):
    return 'magnet:?xt=urn:btih:' + f'{number:040X}'


class SourceChangeContractTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now()
        self.video = {'id': 1, 'code': 'test1', 'magnet': magnet(1), 'in_emby': 1, 'mdc_status': 'success'}
        self.links = [{'id': number, 'identity': CD2Client.magnet_identity(magnet(number)), 'magnet': magnet(number)}
                      for number in (1, 2, 3)]
        self.check = {'state': 'ok', 'current_identities': [item['identity'] for item in self.links[:2]],
                      'last_checked_at': self.now.isoformat(), 'final_url': 'https://example.test/video/test1/', 'failures': 0}

    def context(self):
        return source_review_context(self.video, self.check, self.links, now=self.now)

    def conflict(self):
        self.check.update(state='magnet_conflict', current_identities=[self.links[1]['identity']])
        return self.context()

    def test_normal_current_primary_remains_compatible_without_confirmation(self):
        context = assert_source_transfer(self.video, self.check, self.links, now=self.now)
        self.assertTrue(context['can_transfer'])
        self.assertFalse(context['can_confirm_source_change'])
        self.assertTrue(context['primary_in_current'])
        self.assertEqual([item['role'] for item in context['resources']], ['primary', 'current', 'historical'])

    def test_conflict_default_rejected_and_explicit_current_snapshot_allowed(self):
        context = self.conflict()
        self.assertTrue(context['can_confirm_source_change'])
        self.assertFalse(context['primary_in_current'])
        with self.assertRaisesRegex(ValueError, '明确确认'):
            assert_source_transfer(self.video, self.check, self.links, now=self.now)
        with self.assertRaisesRegex(ValueError, '重新确认'):
            assert_source_transfer(self.video, self.check, self.links, confirm_source_change=True, now=self.now)
        approved = assert_source_transfer(self.video, self.check, self.links, confirm_source_change=True,
                                         source_revision=context['source_revision'], now=self.now)
        self.assertEqual(approved['source_revision'], context['source_revision'])

    def test_confirmation_cannot_be_truthy_text(self):
        context = self.conflict()
        with self.assertRaisesRegex(ValueError, '明确确认'):
            assert_source_transfer(self.video, self.check, self.links, confirm_source_change='true',
                                   source_revision=context['source_revision'], now=self.now)

    def test_changed_primary_source_evidence_and_link_rows_invalidate_confirmation(self):
        changes = [
            lambda: self.video.update(magnet=magnet(4)),
            lambda: self.check.update(current_identities=[self.links[2]['identity']]),
            lambda: self.check.update(final_url='https://example.test/video/other/'),
            lambda: self.check.update(last_checked_at=(self.now - timedelta(minutes=1)).isoformat()),
            lambda: self.links[1].update(id=22),
            lambda: self.links[1].update(magnet=magnet(2) + '&dn=renamed'),
        ]
        for change in changes:
            with self.subTest(change=change):
                self.setUp()
                revision = self.conflict()['source_revision']
                change()
                with self.assertRaisesRegex(ValueError, '变化'):
                    assert_source_transfer(self.video, self.check, self.links, confirm_source_change=True,
                                           source_revision=revision, now=self.now)

    def test_failures_expiry_redirect_and_unverified_states_never_allow_confirmation(self):
        changes = [
            ({'failures': 1}, '请求失败'),
            ({'last_checked_at': (self.now - timedelta(hours=25)).isoformat()}, '过期'),
            ({'state': 'redirect'}, '跳转'), ({'state': 'redirect_conflict'}, '跳转'),
            ({'state': 'network_error'}, '失败'), ({'state': 'invalid_page'}, '正文'),
            ({'state': 'missing', 'current_identities': []}, '没有'),
            ({'last_checked_at': 'invalid'}, '时间无效'),
            ({'last_checked_at': (self.now + timedelta(hours=1)).isoformat()}, '时间无效'),
        ]
        for fields, message in changes:
            with self.subTest(fields=fields):
                self.setUp()
                self.conflict()
                self.check.update(fields)
                context = self.context()
                self.assertFalse(context['can_confirm_source_change'])
                self.assertIn(message, context['blocked_reason'])
                with self.assertRaisesRegex(ValueError, message):
                    assert_source_transfer(self.video, self.check, self.links, confirm_source_change=True,
                                           source_revision=context['source_revision'], now=self.now)

    def test_normal_request_with_stale_revision_is_rejected_too(self):
        context = self.context()
        self.links[1]['id'] = 33
        with self.assertRaisesRegex(ValueError, '变化'):
            assert_source_transfer(self.video, self.check, self.links, source_revision=context['source_revision'], now=self.now)

    def test_context_and_assertions_do_not_mutate_inputs(self):
        before = deepcopy([self.video, self.check, self.links])
        assert_source_transfer(self.video, self.check, self.links, now=self.now)
        self.assertEqual([self.video, self.check, self.links], before)


class SourceChangeTransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, 'test.db')
        db.init_db()
        db.update_settings({'base_url': 'https://example.test', 'cd2_staging_folder': '/115/staging/{code}',
                            'cd2_dest_folder': '/115/library/{code}', 'scheduler_enabled': 'true',
                            'mdcng_enabled': 'true', 'mdcng_auto_trigger': 'true'})
        with db.get_db() as conn:
            self.video_id = conn.execute(
                """INSERT INTO videos(code,title,detail_url,magnet,source,in_emby,mdc_status,download_status)
                   VALUES('test1','Neutral title','https://example.test/video/test1/',?,'source',1,'success','success')""",
                (magnet(1),),
            ).lastrowid
            sync_source_links(conn, self.video_id, [magnet(1), magnet(3)])
            conn.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder) VALUES('test1',?,'success','/115/original/test1')", (magnet(1),))
            review.record_observation(conn, 'test1', [magnet(2)])

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    def business(self):
        with db.get_db() as conn:
            return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('videos', 'download_tasks', 'collection_candidates')}

    def test_conflict_transfers_only_current_new_link_to_isolated_supplement(self):
        before = self.business()
        context = supplements.snapshot('test1')['source_review']
        with patch.object(CD2Client, 'add_offline_task', return_value={'success': True}) as rpc:
            with self.assertRaisesRegex(ValueError, '明确确认'):
                supplements.submit('test1')
            rpc.assert_not_called()
            result = supplements.submit('test1', confirm_source_change=True, source_revision=context['source_revision'])
        self.assertEqual(result['submitted_count'], 1)
        self.assertEqual(rpc.call_args.kwargs['magnet'], magnet(2))
        self.assertIn('--supplement-', rpc.call_args.kwargs['staging_override'])
        self.assertFalse(rpc.call_args.kwargs['inject_nfo'])
        self.assertEqual(self.business(), before)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT base_identity FROM supplement_batches').fetchone()[0], context['primary_identity'])
            self.assertEqual(conn.execute('SELECT identity FROM supplement_members').fetchone()[0], CD2Client.magnet_identity(magnet(2)))

    def test_snapshot_exposes_primary_current_and_historical_relationships(self):
        result = resource_snapshot('test1')
        roles = {item['identity']: item['role'] for item in result['resources']}
        self.assertEqual(roles[CD2Client.magnet_identity(magnet(1))], 'primary')
        self.assertEqual(roles[CD2Client.magnet_identity(magnet(2))], 'current')
        self.assertEqual(roles[CD2Client.magnet_identity(magnet(3))], 'historical')
        self.assertEqual(result['source_review'], result['supplements']['source_review'])

    def test_stale_queued_source_change_does_not_reserve_or_submit(self):
        before = self.business()
        context = supplements.snapshot('test1')['source_review']
        with db.get_db() as conn:
            conn.execute("UPDATE source_page_checks SET current_identities=?", (json.dumps([CD2Client.magnet_identity(magnet(3))]),))
        with patch.object(CD2Client, 'add_offline_task') as rpc:
            with self.assertRaisesRegex(ValueError, '变化'):
                execute_background_job('push_source_supplements', {'code': 'test1', 'confirm_source_change': True,
                                                                  'source_revision': context['source_revision']})
        rpc.assert_not_called()
        self.assertEqual(self.business(), before)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM supplement_batches').fetchone()[0], 0)

    def test_api_rejects_unconfirmed_change_and_pins_approved_source_revision(self):
        endpoint = '/api/videos/test1/source-resources/supplements'
        context = supplements.snapshot('test1')['source_review']
        with patch.dict(os.environ, {'CNMUSE_USERNAME': 'source-test', 'CNMUSE_PASSWORD': 'test-only-password'}):
            with patch('app.api.start_scheduler'), TestClient(app) as client:
                client.cookies.set(SESSION_COOKIE_NAME, create_control_session())
                headers = {'Origin': 'http://testserver'}
                self.assertEqual(client.post(endpoint, json={}, headers=headers).status_code, 409)
                self.assertEqual(client.post(endpoint, json={'confirm_source_change': True}, headers=headers).status_code, 409)
                with db.get_db() as conn:
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM background_jobs').fetchone()[0], 0)
                response = client.post(endpoint, json={'confirm_source_change': True, 'source_revision': context['source_revision']}, headers=headers)
                self.assertEqual(response.status_code, 200)
        with db.get_db() as conn:
            payload = json.loads(conn.execute('SELECT payload FROM background_jobs WHERE id=?', (response.json()['job_id'],)).fetchone()[0])
        self.assertEqual(payload['source_revision'], context['source_revision'])
        self.assertIs(payload['confirm_source_change'], True)

    def test_worker_passes_optional_confirmation_and_defaults_old_payload(self):
        with patch('app.supplemental_resources.submit', return_value={'success': True}) as submit:
            execute_background_job('push_source_supplements', {'code': 'test1'})
            submit.assert_called_once_with('test1', retry_rejected=False, confirm_source_change=False, source_revision=None)


if __name__ == '__main__':
    unittest.main()
