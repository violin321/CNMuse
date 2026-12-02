"""Source audit evidence, uncertainty, and isolated supplemental staging."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from app import database as db
from app import source_review as review
from app import supplemental_resources as supplements
from app.cd2_client import CD2Client
from app.source_resources import sync_source_links, submit_resources


def magnet(n):
    return 'magnet:?xt=urn:btih:'+f'{n:040X}'


def detail_page(content, *, canonical='https://example.test/video/test1/'):
    return (f'<html><head><link rel="canonical" href="{canonical}"></head><body class="single postid-101">'
            '<article class="entry post-101"><header class="entry-header"><h1>测试作品</h1></header>'
            f'<div class="entry-content">{content}</div></article></body></html>')


def source_session(markup):
    response = Mock(is_redirect=False, status_code=200)
    response.iter_content.return_value = [markup.encode()]
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    session = Mock()
    session.get.return_value = response
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    return session, response


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.old=db.DB_PATH
        db.DB_PATH=os.path.join(self.tmp.name,'test.db'); db.init_db()
        db.update_settings({'base_url':'https://example.test','cd2_staging_folder':'/115/staging/{code}',
            'cd2_dest_folder':'/115/library/{code}','scheduler_enabled':'true','mdcng_enabled':'true','mdcng_auto_trigger':'true'})
        with db.get_db() as c:
            self.vid=c.execute("INSERT INTO videos(code,title,detail_url,magnet,source,in_emby,mdc_status,collection_count) VALUES('test1','中性测试','https://example.test/video/test1/',?,'source',1,'success',7)",(magnet(1),)).lastrowid
            sync_source_links(c,self.vid,[magnet(1)])
            c.execute("INSERT INTO download_tasks(video_code,magnet,status,staging_folder) VALUES('test1',?,'success','/115/original/test1')",(magnet(1),))

    def tearDown(self):
        db.DB_PATH=self.old; self.tmp.cleanup()

    def observe(self,ids=(1,2,3),**kwargs):
        with db.get_db() as c:
            return review.record_observation(c,'test1',[magnet(i) for i in ids],**kwargs)

    def business(self):
        with db.get_db() as c:
            return {t:[tuple(r) for r in c.execute('SELECT * FROM '+t+' ORDER BY rowid')] for t in ('videos','download_tasks','collection_candidates')}

    def submit(self,results=None,**kwargs):
        with patch.object(CD2Client,'add_offline_task',side_effect=results,return_value={'success':True}) as rpc:
            result=supplements.submit('test1',**kwargs)
        return result,rpc

    @staticmethod
    def landing(*a,**kw):
        return {'success':True,'candidates':[{'path':'part/file.mp4','name':'file.mp4','size':200*1024**2}]}

    def test_observations_keep_primary_and_history_and_idempotent_new_counts(self):
        before=self.business(); first=self.observe(); again=self.observe()
        self.assertEqual(first['new_link_count'],2); self.assertEqual(again['new_link_count'],2)
        self.assertEqual(self.business(),before)
        self.assertEqual(datetime.fromisoformat(again['next_check_at'])-datetime.fromisoformat(again['last_checked_at']),timedelta(days=7))
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM source_page_check_history').fetchone()[0],2)

    def test_live_source_magnet_display_name_spaces_commit_history_without_changing_business(self):
        before = self.business()
        markup = detail_page(f'<a href="{magnet(1)}&amp;dn=测试 作品 高清">main</a>')
        session, _ = source_session(markup)
        with patch('app.source_review.requests.Session', return_value=session):
            result = review.check_source_page('test1')
        self.assertTrue(result['source_read_success'])
        self.assertEqual(result['resource_count'], 1)
        self.assertEqual(self.business(), before)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_page_check_history').fetchone()[0], 1)
            self.assertEqual(review.check_record(conn, 'test1')['current_identities'],
                             [CD2Client.magnet_identity(magnet(1))])

    def test_chinese_detail_url_check_uses_exact_encoded_source_identity(self):
        from urllib.parse import quote
        slug = quote('测试作品').lower()
        url = 'https://example.test/video/' + slug + '/'
        with db.get_db() as conn:
            conn.execute('UPDATE videos SET code=?,detail_url=? WHERE code=?', (slug, url, 'test1'))
        markup = detail_page(f'<a href="{magnet(1)}">main</a>',
                             canonical='https://example.test/video/测试作品/')
        session, response = source_session(markup)
        response.url = url
        with patch('app.source_review.requests.Session', return_value=session):
            result = review.check_source_page(slug)
        self.assertTrue(result['source_read_success'])
        self.assertEqual(session.get.call_count, 1)

    def test_malformed_source_download_link_still_aborts_without_adopting_resources(self):
        before = self.business()
        for bad in (magnet(1) + '&dn=bad%0Aname', magnet(1) + ' ' + magnet(2)):
            session, _ = source_session(detail_page(f'<a href="{bad}">main</a>'))
            with patch('app.source_review.requests.Session', return_value=session), self.assertRaises(ValueError):
                review.check_source_page('test1')
        self.assertEqual(self.business(), before)
        with db.get_db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_page_check_history').fetchone()[0], 0)

    def test_conflict_stays_blocked_after_network_failure_and_manual_override_explicit(self):
        self.observe((9,)); self.observe((),state='network_error')
        with db.get_db() as c:
            state=review.check_record(c,'test1'); self.assertEqual(state['state'],'magnet_conflict')
            self.assertEqual(state['failures'],1)
            with self.assertRaises(ValueError): review.assert_source_usable(c,'test1')
            c.execute("UPDATE videos SET source='manual' WHERE code='test1'")
            review.assert_source_usable(c,'test1')

    def test_missing_source_and_bounded_failure_backoff(self):
        self.assertEqual(self.observe(())['state'],'missing')
        for _ in range(12): result=self.observe((),state='network_error')
        self.assertEqual(datetime.fromisoformat(result['next_check_at'])-datetime.fromisoformat(result['last_checked_at']),timedelta(days=7))

    def test_observation_rejects_active_transfer_and_preserves_review_note(self):
        self.observe()
        with db.get_db() as c: c.execute("UPDATE source_page_checks SET review_note='人工证据保留'")
        self.observe()
        with db.get_db() as c: self.assertEqual(review.check_record(c,'test1')['review_note'],'人工证据保留')
        db.enqueue_background_job('push_source_supplements',{'code':'test1'},dedupe_key='push_video:test1')
        with self.assertRaises(ValueError): self.observe()

    def test_rolling_dispatch_is_bounded_deduplicated_and_disabled_switch_works(self):
        db.update_settings({'source_recheck_batch_size':'1'})
        self.assertEqual(review.queue_due_checks()['queued'],1)
        self.assertEqual(review.queue_due_checks()['queued'],0)
        db.update_settings({'source_recheck_enabled':'false'})
        self.assertEqual(review.queue_due_checks()['queued'],0)

    def test_stale_or_failed_source_check_requires_refresh(self):
        self.observe(now=datetime.now()-timedelta(days=2))
        with self.assertRaisesRegex(ValueError,'过期'): self.submit()
        self.observe(); self.observe((),state='network_error')
        with self.assertRaises(ValueError): self.submit()

    def test_submit_skips_primary_reserves_all_and_preserves_old_business_rows(self):
        before=self.business(); self.observe()
        def rpc(**kw):
            with db.get_db() as c: self.assertEqual(c.execute("SELECT COUNT(*) FROM supplement_members WHERE status='pending'").fetchone()[0],2 if kw['magnet']==magnet(2) else 1)
            return {'success':True}
        result,calls=self.submit(rpc)
        self.assertEqual(result['submitted_count'],2); self.assertEqual(calls.call_count,2)
        paths=[x.kwargs['staging_override'] for x in calls.call_args_list]
        self.assertEqual(len(set(paths)),2); self.assertTrue(all('--supplement-' in p for p in paths))
        self.assertTrue(all(x.kwargs['inject_nfo'] is False for x in calls.call_args_list))
        self.assertEqual(self.business(),before)
        self.assertEqual(self.submit()[1].call_count,0)
        self.assertEqual(self.submit(retry_rejected=True)[1].call_count,0)

    def test_uncertain_never_retried_and_only_explicit_rejection_retries(self):
        self.observe(); result,_=self.submit([RuntimeError('timeout'),{'success':False,'submission_rejected':True}])
        self.assertEqual(result['uncertain_count'],1); self.assertEqual(result['failed_count'],1)
        self.assertEqual(self.submit()[1].call_count,0)
        _,calls=self.submit(retry_rejected=True); self.assertEqual(calls.call_count,1)
        self.assertEqual(calls.call_args.kwargs['magnet'],magnet(3))
        self.assertEqual(supplements.snapshot('test1')['resources'][0]['status'],'uncertain')

    def test_combined_source_list_shows_supplemental_acceptance_and_uncertainty(self):
        from app.source_resources import resource_snapshot
        self.observe(); self.submit([{'success':True},RuntimeError('timeout')])
        before=self.business(); combined=resource_snapshot('test1')
        self.assertEqual([r['status'] for r in combined['resources']],['success','success','uncertain'])
        self.assertEqual(self.business(),before)
        self.assertTrue('--supplement-' in combined['resources'][1]['staging_folder'])
        self.assertIsNone(combined['resources'][1]['task_id'])

    def test_other_accepted_or_superseded_identity_is_never_adopted(self):
        self.observe()
        with db.get_db() as c: c.execute("INSERT INTO download_tasks(video_code,magnet,status) VALUES('other',?,'superseded')",(magnet(2),))
        _,calls=self.submit(); self.assertEqual(calls.call_count,1)
        self.assertEqual(calls.call_args.kwargs['magnet'],magnet(3))

    def test_only_historical_or_protected_links_do_not_create_empty_review(self):
        self.observe(); self.observe((1,))
        self.assertEqual(self.submit()[1].call_count,0)
        snap=supplements.snapshot('test1'); self.assertIsNone(snap['batch']); self.assertEqual(snap['available_count'],0)

    def test_decisions_use_fresh_revision_and_paths_without_changing_main_video(self):
        self.observe(); self.submit(); before=self.business()
        snap=supplements.snapshot('test1'); member=snap['resources'][0]
        with patch.object(CD2Client,'inspect_main_video_candidates',side_effect=self.landing):
            with self.assertRaises(ValueError): supplements.decide('test1',member['id'],revision=snap['revision'],decision='parts',selected_paths=['outside.mp4'])
            with self.assertRaises(ValueError): supplements.decide('test1',member['id'],revision=snap['revision'],decision='deferred',selected_paths=['../outside.mp4'])
            after=supplements.decide('test1',member['id'],revision=snap['revision'],decision='parts',selected_paths=['part/file.mp4'])
            with self.assertRaisesRegex(ValueError,'变化'): supplements.decide('test1',member['id'],revision=snap['revision'],decision='deferred')
            with self.assertRaises(ValueError): supplements.finish('test1',after['revision'])
            after=supplements.decide('test1',after['resources'][1]['id'],revision=after['revision'],decision='deferred')
            done=supplements.finish('test1',after['revision']); self.assertEqual(done['batch']['state'],'reviewed')
        self.assertEqual(self.business(),before)
        self.assertEqual(self.submit()[1].call_count,0)

    def test_existing_seven_candidate_review_keeps_original_root_after_supplement(self):
        from app.api import refresh_collection_review
        self.observe(); self.submit()
        with db.get_db() as c: c.execute("UPDATE videos SET in_emby=0,mdc_status='collection_review' WHERE code='test1'")
        candidates=[{'path':f'part-{i}.mp4','name':f'part-{i}.mp4','size':200*1024**2} for i in range(7)]
        with patch.object(CD2Client,'inspect_main_video_candidates',return_value={'success':True,'candidates':candidates,'candidate_count':7,'duplicate_candidates':0}) as inspect:
            result=refresh_collection_review('test1')
        self.assertEqual(len(result['candidates']),7)
        self.assertEqual(inspect.call_args.args[0],'/115/original/test1')
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM download_tasks').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_resource_batches').fetchone()[0],0)

    def test_delete_and_original_resubmission_protected_while_supplement_review_open(self):
        self.observe(); self.submit()
        with db.get_db() as c:
            with self.assertRaises(ValueError): review.assert_can_delete(c,'test1')
        with self.assertRaises(ValueError): submit_resources('test1')

    def test_startup_turns_pending_into_uncertain_without_rpc_replay(self):
        self.observe(); self.submit()
        with db.get_db() as c: c.execute("UPDATE supplement_members SET status='pending'")
        with patch.object(CD2Client,'add_offline_task') as rpc: db.recover_stale_background_jobs()
        rpc.assert_not_called()
        self.assertTrue(all(m['status']=='uncertain' for m in supplements.snapshot('test1')['resources']))

    def test_cd2_guard_blocks_ordinary_resubmission_of_supplemental_hash(self):
        self.observe(); self.submit()
        with patch.object(CD2Client,'_get_grpc_client') as remote:
            result=CD2Client().add_offline_task(magnet(2),code='other')
        remote.assert_not_called(); self.assertTrue(result['submission_rejected'])

    def test_redirect_is_observed_without_merging_or_copying_target_links(self):
        self.observe((1,),state='redirect',final_url='https://example.test/video/other/')
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_source_links').fetchone()[0],1)
            with self.assertRaises(ValueError): review.assert_source_usable(c,'test1')

    def test_fetch_uses_content_boundary_and_does_not_follow_untrusted_redirects(self):
        response=Mock(); response.is_redirect=False; response.status_code=200
        markup = detail_page(f'<a href="{magnet(1)}">one</a><a href="{magnet(2)}">two</a>')
        markup = markup.replace('</body>', f'<aside><a href="{magnet(9)}">outside</a></aside></body>')
        response.iter_content.return_value=[markup.encode()]
        response.__enter__=Mock(return_value=response); response.__exit__=Mock(return_value=False)
        session=Mock(); session.get.return_value=response; session.__enter__=Mock(return_value=session); session.__exit__=Mock(return_value=False)
        with patch('app.source_review.requests.Session',return_value=session): review.check_source_page('test1')
        with db.get_db() as c: self.assertEqual(len(review.check_record(c,'test1')['current_identities']),2)
        response.is_redirect=True; response.headers={'Location':'http://127.0.0.1/private'}; session.get.reset_mock()
        with patch('app.source_review.requests.Session',return_value=session): review.check_source_page('test1')
        self.assertEqual(session.get.call_count,1)
        with db.get_db() as c: self.assertEqual(review.check_record(c,'test1')['state'],'redirect_conflict')

    def test_fetch_rejects_wrong_canonical_without_adopting_resources(self):
        self.observe((1,))
        before = self.business()
        session, _ = source_session(detail_page(f'<a href="{magnet(9)}">wrong work</a>',
                                                canonical='https://example.test/video/other/'))
        with patch('app.source_review.requests.Session', return_value=session):
            result = review.check_source_page('test1')
        self.assertFalse(result['source_read_success'])
        self.assertEqual(result['source_read_state'], 'invalid_page')
        self.assertEqual(self.business(), before)
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_source_links').fetchone()[0], 1)
            self.assertEqual(review.check_record(c, 'test1')['current_identities'], [CD2Client.magnet_identity(magnet(1))])

    def test_fetch_rejects_search_or_unknown_template_with_download_links(self):
        self.observe((1,))
        cases = (
            f'<h1>Search results</h1><article class="resource-card"><div class="entry-content"><a href="{magnet(9)}">other</a></div></article>',
            f'<div class="entry-content"><a href="{magnet(9)}">unknown page</a></div>',
        )
        for markup in cases:
            with self.subTest(markup=markup[:40]):
                session, _ = source_session(markup)
                with patch('app.source_review.requests.Session', return_value=session):
                    result = review.check_source_page('test1')
                self.assertFalse(result['source_read_success'])
                self.assertEqual(result['source_read_state'], 'invalid_page')
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_source_links').fetchone()[0], 1)

    def test_fetch_rejects_mismatched_actual_response_url(self):
        self.observe((1,))
        session, response = source_session(detail_page(f'<a href="{magnet(9)}">wrong response</a>'))
        response.url = 'https://example.test/video/other/'
        with patch('app.source_review.requests.Session', return_value=session):
            result = review.check_source_page('test1')
        self.assertFalse(result['source_read_success'])
        self.assertEqual(result['source_read_state'], 'invalid_page')
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_source_links').fetchone()[0], 1)

    def test_fetch_accepts_configured_source_port_after_identity_validation(self):
        db.update_settings({'base_url': 'https://example.test:8443'})
        url = 'https://example.test:8443/video/test1/'
        with db.get_db() as c:
            c.execute('UPDATE videos SET detail_url=? WHERE code=?', (url, 'test1'))
        session, _ = source_session(detail_page(f'<a href="{magnet(1)}">one</a>', canonical=url))
        with patch('app.source_review.requests.Session', return_value=session):
            result = review.check_source_page('test1')
        self.assertTrue(result['source_read_success'])
        self.assertEqual(session.get.call_args.args[0], url)
        self.assertIn('zh-CN', session.get.call_args.kwargs['headers']['Accept-Language'])

    def test_fetch_rejects_cross_work_redirect_before_requesting_target(self):
        self.observe((1,))
        session, response = source_session('')
        response.is_redirect = True
        response.headers = {'Location': '/video/other/'}
        with patch('app.source_review.requests.Session', return_value=session):
            result = review.check_source_page('test1')
        self.assertFalse(result['source_read_success'])
        self.assertEqual(result['source_read_state'], 'redirect_conflict')
        self.assertEqual(session.get.call_count, 1)
        with db.get_db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM video_source_links').fetchone()[0], 1)

    def test_api_auth_csrf_filter_and_retry_payload(self):
        from app.api import app
        from app.security import create_control_session, SESSION_COOKIE_NAME
        self.observe(); self.submit()
        with patch.dict(os.environ,{'CNMUSE_USERNAME':'qa','CNMUSE_PASSWORD':'test-only-password'}),patch('app.api.start_scheduler'),TestClient(app) as client:
            endpoint='/api/videos/test1/source-resources/supplements'
            self.assertEqual(client.get(endpoint).status_code,401)
            client.cookies.set(SESSION_COOKIE_NAME,create_control_session())
            self.assertEqual(client.post(endpoint,json={'retry_rejected':True},headers={'Origin':'https://untrusted.test'}).status_code,403)
            result=client.post(endpoint,json={'retry_rejected':True},headers={'Origin':'http://testserver'})
            self.assertEqual(result.status_code,200)
            with db.get_db() as c:
                payload=json.loads(c.execute('SELECT payload FROM background_jobs WHERE id=?',(result.json()['job_id'],)).fetchone()[0])
                self.assertTrue(payload['retry_rejected'])
            rows=client.get('/api/videos?resource_attention=supplement').json()
            self.assertEqual(rows['total'],1)
            self.assertEqual(rows['videos'][0]['supplement_pending_count'],2)
            self.assertEqual(client.delete('/api/videos/test1',headers={'Origin':'http://testserver'}).status_code,409)
