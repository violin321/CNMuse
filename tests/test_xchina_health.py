"""Real SQLite/restart/outage seams. No network, notifications or media writes."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
import pytest
from app import database as db
from app import xchina_health as health
from app.xchina_client import XChinaError
from app.xchina_screenshots import screenshot_bytes,work_url
from app.xchina_service import external_state, queue_external, effective_scan
from app.jobs import execute_background_job,process_one_background_job
from test_xchina_v2 import page as source_page
from test_xchina_screenshots import page as old_screenshot_page

@pytest.fixture
def isolated(tmp_path,monkeypatch):
    monkeypatch.setattr(db,'DB_PATH',str(tmp_path/'test.db')); db.init_db()
    clock=[1_900_000_000.0]; monkeypatch.setattr(health,'_now',lambda:clock[0])
    db.set_setting('scheduler_enabled','false')
    return tmp_path,clock

def seed(work_id='work'):
    url='https://xchina.co/model/id-6421381e638cb.html'
    with db.get_db() as c:
        c.execute("INSERT INTO actors(id,name,tag_url,xchina_url) VALUES(1,'测试艺人','https://example.test/tag',?)",(url,))
        c.execute("INSERT INTO actor_external_scans(id,actor_id,source_url,status,created_at,finished_at) VALUES('good',1,?,'complete','2026-10-09','2026-10-09')",(url,))
        c.execute("INSERT INTO actor_external_works(scan_id,url,title,code) VALUES('good',?,'历史作品','tx1001')",(work_url(work_id),))
    return url

def test_quota_is_shared_across_new_jobs_restarts_and_concurrent_calls(isolated):
    _,clock=isolated
    def reserve(_):
        try:health.reserve_download('same');return True
        except XChinaError:return False
    with ThreadPoolExecutor(max_workers=8) as pool: assert sum(pool.map(reserve,range(8)))==3
    db.init_db() # process startup cannot reset budget
    with pytest.raises(XChinaError): health.reserve_download('same')
    health.reserve_download('other')
    clock[0]+=health.WINDOW+1; health.reserve_download('same')

def test_independent_circuits_and_single_half_open_lease(isolated):
    _,clock=isolated
    for _ in range(3):
        with pytest.raises(XChinaError): health.guarded('screenshots',lambda:(_ for _ in ()).throw(XChinaError('网络不可用',retryable=True)))
    db.init_db()
    with pytest.raises(XChinaError) as e: health.permit('screenshots')
    assert e.value.code=='cooldown'
    assert health.guarded('metadata',lambda:42)==42
    clock[0]+=301
    first=health.permit('screenshots')
    with pytest.raises(XChinaError):health.permit('screenshots')
    health.success('screenshots','wrong-token')
    assert not health.source_ready('screenshots')
    health.success('screenshots',first);assert health.source_ready('screenshots')

def test_missing_screenshot_negative_cache_and_cache_survives_breaker(isolated):
    root,clock=isolated; seed('6a2db4eb9718f')
    with patch('app.xchina_screenshots.fetch_page',return_value=source_page('video')) as fetch, patch('app.xchina_screenshots.requests.get') as download:
        for _ in range(20):
            with pytest.raises(XChinaError):screenshot_bytes(1,'6a2db4eb9718f')
        assert fetch.call_count==1;download.assert_not_called()
    with db.get_db() as c: assert c.execute('SELECT COUNT(*) FROM xchina_download_attempts').fetchone()[0]==0
    from app.cover_cache import cache_path,write_cached_cover
    path=cache_path(root/'xchina_screenshots',work_url('6a2db4eb9718f'));write_cached_cover(path,b'\xff\xd8cached-jpeg\xff\xd9')
    health.failure('screenshots',XChinaError('结构变更'))
    with patch('app.xchina_screenshots.fetch_page') as fetch:
        assert screenshot_bytes(1,'6a2db4eb9718f')==b'\xff\xd8cached-jpeg\xff\xd9';fetch.assert_not_called()
    with db.get_db() as c:c.execute("UPDATE actors SET xchina_url=NULL WHERE id=1")
    assert screenshot_bytes(1,'6a2db4eb9718f') is None

def test_real_download_failures_backoff_and_recreated_jobs_cannot_bypass(isolated):
    _,clock=isolated;seed()
    with patch('app.xchina_screenshots.fetch_page',return_value=old_screenshot_page()),patch('app.xchina_screenshots._download_image',side_effect=XChinaError('HTTP 523',retryable=True)) as download:
        for i in range(3):
            with pytest.raises(XChinaError):screenshot_bytes(1,'work')
            for _ in range(10):
                with pytest.raises(XChinaError):screenshot_bytes(1,'work')
            clock[0]+=min(21600,300*2**i)+1
        assert download.call_count==3
        db.init_db()
        with pytest.raises(XChinaError):screenshot_bytes(1,'work')
        assert download.call_count==3
    payload={'work_id':'work','work_url':work_url('work')}
    job=db.enqueue_background_job('xchina_screenshot',payload,dedupe_key='manual');db.finish_background_job(job['id'],False,error='523')
    with pytest.raises(ValueError):db.retry_background_job(job['id'])

def test_failure_recovery_notices_deduplicate_across_restart(isolated):
    _,clock=isolated;db.set_setting('webhook_enabled','true')
    health.failure('metadata',XChinaError('结构变化'))
    for _ in range(10):health.failure('metadata',XChinaError('结构变化'))
    db.init_db()
    with db.get_db() as c:
        notices=c.execute('SELECT * FROM xchina_source_notices').fetchall();assert len(notices)==1
    clock[0]+=health.WINDOW+1
    token=health.permit('metadata');health.success('metadata',token);health.success('metadata')
    with db.get_db() as c:assert c.execute('SELECT COUNT(*) FROM xchina_source_notices').fetchone()[0]==2
    with patch('app.notifier.Notifier._send_nonblocking') as send:
        health.send_notice({'notice_id':notices[0]['id']});health.send_notice({'notice_id':notices[0]['id']})
        assert send.call_count==1

def test_many_failed_scans_retain_last_good_and_are_read_only(isolated):
    seed()
    with patch('app.xchina_service.fetch_page',side_effect=XChinaError('结构变更')):
        for _ in range(6):
            queue_external(1,'scan');assert process_one_background_job()['success'] is False
    state=external_state(1,filter_by='all')
    assert state['stale'] and state['display_scan_id']=='good'
    assert state['works'][0]['title']=='历史作品' and state['works'][0]['read_only']
    with db.get_db() as c:
        assert c.execute('SELECT COUNT(*) FROM actor_external_scans').fetchone()[0]<=3
        assert c.execute('SELECT COUNT(*) FROM videos').fetchone()[0]==0

def test_shrunken_v2_scan_does_not_replace_history_or_auto_confirm(isolated):
    url=seed()
    with db.get_db() as c:
        for i in range(3):c.execute("INSERT INTO actor_external_works(scan_id,url,title,code) VALUES('good',?,?,'')",(work_url('old'+str(i)),'历史'+str(i)))
    queue_external(1,'scan')
    with patch('app.xchina_service.fetch_page',side_effect=[source_page('listing'),source_page('profile')]):
        assert process_one_background_job()['success']
    state=external_state(1,filter_by='all');assert state['total']==4 and state['stale']
    assert state['scan']['status']=='unverified' and '历史' in state['scan']['error']
    with db.get_db() as c:assert c.execute('SELECT COUNT(*) FROM actor_external_matches').fetchone()[0]==0

def test_seven_day_outage_is_bounded_and_unrelated_queue_still_runs(isolated):
    _,clock=isolated;calls=0
    def fail():
        nonlocal calls;calls+=1;raise XChinaError('源站中断',retryable=True)
    with patch('app.jobs.execute_background_job',return_value={'completed':True}) as unrelated:
        for hour in range(7*24):
            for _ in range(12):
                try:health.guarded('screenshots',fail)
                except XChinaError:pass
            j=db.enqueue_background_job('unrelated',{},dedupe_key='unrelated');assert process_one_background_job()['success']
            clock[0]+=3600
        assert unrelated.call_count==168
    assert calls<40 # not 2016 network requests; does not starve unrelated jobs


def add_work(work_id):
    with db.get_db() as c:
        c.execute("INSERT INTO actor_external_works(scan_id,url,title,code) VALUES('good',?,'历史作品','tx1001')", (work_url(work_id),))


def confirmed_ref(work_id):
    return {'source_url': work_url(work_id),
            'image_url': f'/api/actors/1/external-screenshot/{work_id}.jpg'}


def test_missing_previews_do_not_trip_source_or_block_next_six_frame_work(isolated):
    import io
    from PIL import Image
    from test_xchina_preview import player, index, image_bytes, Reply

    root, clock = isolated
    seed('missing0')
    for work in ('missing1', 'missing2', 'work'):
        add_work(work)
    db.set_setting('webhook_enabled', 'true')
    with patch('app.xchina_screenshots.fetch_page', side_effect=[source_page('video')] * 3 + [player()]) as fetch, \
         patch('app.xchina_screenshots.requests.get', side_effect=[Reply(index().encode(), 'text/vtt'), Reply(image_bytes(), 'image/webp')]) as download:
        for work in ('missing0', 'missing1', 'missing2'):
            with pytest.raises(XChinaError) as exc:
                screenshot_bytes(1, work)
            assert exc.value.code == 'not_provided'
            with db.get_db() as c:
                source = c.execute("SELECT * FROM xchina_source_health WHERE capability='screenshots'").fetchone()
                assert source['failures'] == 0
                assert source['next_retry'] == 0
                row = c.execute('SELECT * FROM xchina_work_health WHERE work_id=?', (work,)).fetchone()
                assert row['state'] == 'not_provided'
                assert row['next_retry'] == clock[0] + 7 * health.WINDOW
        with Image.open(io.BytesIO(screenshot_bytes(1, 'work'))) as image:
            assert image.size == (752, 338)
        assert fetch.call_count == 4
        assert download.call_count == 2
    with db.get_db() as c:
        assert c.execute('SELECT COUNT(*) FROM xchina_source_notices').fetchone()[0] == 0
        assert c.execute('SELECT COUNT(*) FROM xchina_preview_download_attempts').fetchone()[0] == 1
        assert c.execute('SELECT COUNT(*) FROM xchina_download_attempts').fetchone()[0] == 0


def test_no_preview_job_finishes_as_skipped_not_failed(isolated):
    source = seed()
    with db.get_db() as c:
        c.execute("INSERT INTO videos(id,code,title,actor_name,detail_url) VALUES(1,'tx1001','历史作品','测试艺人','https://example.test/video')")
        c.execute("""INSERT INTO actor_external_matches(actor_id,source_url,work_url,video_id,decision,
            external_fingerprint,local_fingerprint,local_code,local_media_type,updated_at)
            VALUES(1,?,?,1,'confirmed','external','local','tx1001','single','2026-10-15')""", (source, work_url('work')))
    job = db.enqueue_background_job('xchina_screenshot', {'actor_id': 1, 'work_id': 'work',
        'source_url': source, 'work_url': work_url('work'), 'video_id': 1}, dedupe_key='test:no-preview')
    with patch('app.xchina_screenshots.fetch_page', return_value=source_page('video')), \
         patch('app.xchina_screenshots.requests.get') as download:
        result = process_one_background_job()
    assert result['success'] is True
    assert result['result']['skipped'] is True
    assert result['result']['missing_previews'] == 1
    download.assert_not_called()
    with db.get_db() as c:
        row = c.execute('SELECT status,error_message FROM background_jobs WHERE id=?', (job['id'],)).fetchone()
        assert row['status'] == 'success' and row['error_message'] is None


def test_startup_releases_only_legacy_missing_screenshot_source_block(isolated):
    _, clock = isolated
    db.set_setting('webhook_enabled', 'true')
    with db.get_db() as c:
        c.execute("INSERT INTO xchina_source_health(capability,state,failures,last_success,next_retry,error_code,error,generation) VALUES('screenshots','unavailable',4,123,?,'not_provided','old missing message',1)", (clock[0] + health.WINDOW,))
        c.execute("INSERT INTO xchina_source_health(capability,state,failures,next_retry,error_code) VALUES('metadata','open',3,?,'not_provided')", (clock[0] + 300,))
        c.execute("INSERT INTO xchina_work_health(work_id,state,failures,next_retry,error_code) VALUES('missing','not_provided',1,?,'not_provided')", (clock[0] + 7 * health.WINDOW,))
    health.reserve_download('quota')
    health.reserve_preview_download('quota')
    with db.get_db() as c:
        protected = {table: [tuple(r) for r in c.execute('SELECT * FROM ' + table)]
                     for table in ('xchina_work_health', 'xchina_download_attempts', 'xchina_preview_download_attempts')}
        metadata = tuple(c.execute("SELECT * FROM xchina_source_health WHERE capability='metadata'").fetchone())
    db.init_db()
    with db.get_db() as c:
        source = c.execute("SELECT * FROM xchina_source_health WHERE capability='screenshots'").fetchone()
        assert source['state'] == 'unknown' and source['next_retry'] == 0 and source['failures'] == 0
        assert source['last_success'] == 123 and source['generation'] == 1
        assert source['error_code'] is None and source['error'] is None
        assert tuple(c.execute("SELECT * FROM xchina_source_health WHERE capability='metadata'").fetchone()) == metadata
        assert {table: [tuple(r) for r in c.execute('SELECT * FROM ' + table)] for table in protected} == protected
        assert c.execute('SELECT COUNT(*) FROM xchina_source_notices').fetchone()[0] == 0


@pytest.mark.parametrize('state,code,lease', [('open', 'network', 0), ('incompatible', 'incompatible', 0), ('half_open', 'not_provided', 100)])
def test_startup_does_not_clear_real_source_outage_or_live_probe(isolated, state, code, lease):
    _, clock = isolated
    with db.get_db() as c:
        c.execute('INSERT INTO xchina_source_health(capability,state,failures,next_retry,error_code,lease_until) VALUES(?,?,?,?,?,?)',
                  ('screenshots', state, 4, clock[0] + 300, code, clock[0] + lease if lease else 0))
        before = tuple(c.execute('SELECT * FROM xchina_source_health').fetchone())
    db.init_db()
    with db.get_db() as c:
        assert tuple(c.execute('SELECT * FROM xchina_source_health').fetchone()) == before


def test_negative_work_cache_cannot_be_bypassed_by_source_probe(isolated):
    _, clock = isolated
    token = health.begin_work('missing')
    health.end_work('missing', token, XChinaError('no preview', code='not_provided'))
    assert not health.work_eligible('missing', probe=True)
    with pytest.raises(XChinaError):
        health.begin_work('missing', probe=True)
    clock[0] += 7 * health.WINDOW + 1
    assert health.work_eligible('missing', probe=True)


def test_half_open_probe_skips_missing_work_and_recovers_only_on_real_cache(isolated):
    from test_xchina_preview import player, index, image_bytes, Reply

    _, clock = isolated
    seed('missing'); add_work('work')
    for _ in range(3):
        health.failure('screenshots', XChinaError('network', retryable=True))
    clock[0] += 301
    refs = {1: [confirmed_ref('missing')], 2: [confirmed_ref('work')]}
    with patch('app.xchina_screenshots.confirmed_video_screenshots', return_value=refs), \
         patch('app.xchina_screenshots.fetch_page', side_effect=[source_page('video'), player()]) as fetch, \
         patch('app.xchina_screenshots.requests.get', side_effect=[Reply(index().encode(), 'text/vtt'), Reply(image_bytes(), 'image/webp')]):
        result = health.run_probe({'capability': 'screenshots'})
    assert result['cached'] == 1 and result['missing_previews'] == 1
    assert fetch.call_count == 2
    with db.get_db() as c:
        assert c.execute("SELECT state FROM xchina_source_health WHERE capability='screenshots'").fetchone()[0] == 'healthy'
        assert c.execute("SELECT state FROM xchina_work_health WHERE work_id='missing'").fetchone()[0] == 'not_provided'


def test_all_missing_probe_is_bounded_and_does_not_falsely_report_recovery(isolated):
    _, clock = isolated
    seed('missing0')
    for i in range(1, 8): add_work('missing' + str(i))
    for _ in range(3): health.failure('screenshots', XChinaError('network', retryable=True))
    clock[0] += 301
    refs = {i: [confirmed_ref('missing' + str(i))] for i in range(8)}
    with patch('app.xchina_screenshots.confirmed_video_screenshots', return_value=refs), \
         patch('app.xchina_screenshots.fetch_page', return_value=source_page('video')) as fetch, \
         patch('app.xchina_screenshots.requests.get') as download:
        result = health.run_probe({'capability': 'screenshots'})
    assert result['skipped'] and result['missing_previews'] == 3
    assert fetch.call_count == 3
    download.assert_not_called()
    with db.get_db() as c:
        row = c.execute("SELECT * FROM xchina_source_health WHERE capability='screenshots'").fetchone()
        assert row['state'] == 'open' and row['failures'] == 3
        assert row['last_success'] is None and row['lease_until'] == 0
        assert row['next_retry'] == clock[0] + 300
