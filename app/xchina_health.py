"""Durable outbound safeguards, independent metadata/image circuits and notices.

Times are UTC epoch seconds. Cache hits never consume quota. All network I/O is
outside SQLite transactions; leases survive crashes and expire after 300s.
"""
from __future__ import annotations
import json
import time
import uuid
from datetime import datetime
from pathlib import Path
from app import database as db
from app.xchina_client import XChinaError

WINDOW = 86400
DOWNLOAD_LIMIT = 3
PREVIEW_DOWNLOAD_LIMIT = 6
LEASE = 300
PROBE_WORK_LIMIT = 3
SCHEMA = '''
CREATE TABLE IF NOT EXISTS xchina_source_health (
 capability TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'unknown',
 failures INTEGER NOT NULL DEFAULT 0, last_success REAL, next_retry REAL NOT NULL DEFAULT 0,
 error_code TEXT, error TEXT, generation INTEGER NOT NULL DEFAULT 0,
 lease_token TEXT, lease_until REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS xchina_work_health (
 work_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'unknown',
 failures INTEGER NOT NULL DEFAULT 0, last_success REAL, next_retry REAL NOT NULL DEFAULT 0,
 error_code TEXT, error TEXT, lease_token TEXT, lease_until REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS xchina_download_attempts (
 id INTEGER PRIMARY KEY, work_id TEXT NOT NULL, attempted_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_xchina_attempts ON xchina_download_attempts(work_id,attempted_at);
CREATE TABLE IF NOT EXISTS xchina_preview_download_attempts (
 id INTEGER PRIMARY KEY, work_id TEXT NOT NULL, attempted_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_xchina_preview_attempts ON xchina_preview_download_attempts(work_id,attempted_at);
CREATE TABLE IF NOT EXISTS xchina_source_notices (
 id INTEGER PRIMARY KEY, capability TEXT NOT NULL, generation INTEGER NOT NULL,
 recovered INTEGER NOT NULL, created_at REAL NOT NULL, attempted_at REAL,
 UNIQUE(capability,generation));
'''

def init_schema(conn):
    conn.executescript(SCHEMA)
    # Older builds mistook a work without previews for a source-wide outage.
    # Release only that legacy classification, without claiming recovery or
    # changing per-work negative caches, download budgets, or real outages.
    conn.execute("""UPDATE xchina_source_health
        SET state='unknown',failures=0,next_retry=0,error_code=NULL,error=NULL,
            lease_token=NULL,lease_until=0
        WHERE capability='screenshots' AND state IN ('unavailable','half_open')
          AND error_code='not_provided' AND lease_until<=?""", (_now(),))

def _now(): return time.time()

def _blocked(message): return XChinaError(message, code='cooldown')

def _notice(conn, cap, generation, recovered, now):
    # Do not invent recipients or send test messages; only the existing channel.
    enabled = conn.execute("SELECT value FROM system_settings WHERE key='webhook_enabled'").fetchone()
    if not enabled or enabled[0].lower() != 'true': return
    row = conn.execute('INSERT OR IGNORE INTO xchina_source_notices(capability,generation,recovered,created_at) VALUES(?,?,?,?)', (cap,generation,int(recovered),now))
    if row.rowcount:
        stamp = datetime.now().isoformat()
        conn.execute('''INSERT INTO background_jobs(job_type,payload,dedupe_key,max_attempts,created_at,updated_at)
            VALUES('xchina_source_notice',?,?,1,?,?)''',
            (json.dumps({'notice_id':row.lastrowid}),f'xchina_notice:{cap}:{generation}',stamp,stamp))

def permit(cap):
    now,token = _now(),uuid.uuid4().hex
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('INSERT OR IGNORE INTO xchina_source_health(capability) VALUES(?)',(cap,))
        row = conn.execute('SELECT * FROM xchina_source_health WHERE capability=?',(cap,)).fetchone()
        if row['next_retry'] > now: raise _blocked('外站已进入冷却，保留缓存；到期仅探测一次')
        if row['state'] in ('open','incompatible','unavailable','half_open'):
            if row['lease_until'] > now: raise _blocked('外站恢复探测进行中，请稍后查看')
            conn.execute("UPDATE xchina_source_health SET state='half_open',lease_token=?,lease_until=? WHERE capability=?",(token,now+LEASE,cap))
            return token
    return None

def success(cap, token=None):
    now = _now()
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM xchina_source_health WHERE capability=?',(cap,)).fetchone()
        if not row or (row['lease_token'] and row['lease_token'] != token): return
        recovery = row['state'] in ('open','incompatible','unavailable','half_open')
        generation = row['generation'] + int(recovery)
        conn.execute("UPDATE xchina_source_health SET state='healthy',failures=0,last_success=?,next_retry=0,error_code=NULL,error=NULL,generation=?,lease_token=NULL,lease_until=0 WHERE capability=?",(now,generation,cap))
        if recovery: _notice(conn,cap,generation,True,now)

def failure(cap, exc, token=None):
    if cap == 'screenshots' and exc.code == 'not_provided':
        # Absence of material is local to the work, not an image-source fault.
        # A half-open probe must release its lease so it can try another work,
        # but must not claim source recovery without a real image download.
        if token:
            with db.get_db() as conn:
                conn.execute("""UPDATE xchina_source_health
                    SET state=CASE WHEN error_code='incompatible' THEN 'incompatible' ELSE 'open' END,
                        lease_token=NULL,lease_until=0
                    WHERE capability=? AND lease_token=?""", (cap, token))
        return
    if exc.code in ('cooldown','busy'):
        if token:
            with db.get_db() as conn:
                conn.execute('UPDATE xchina_source_health SET lease_token=NULL,lease_until=0,next_retry=? WHERE capability=? AND lease_token=?',(_now()+300,cap,token))
        return
    now = _now()
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('INSERT OR IGNORE INTO xchina_source_health(capability) VALUES(?)',(cap,))
        row = conn.execute('SELECT * FROM xchina_source_health WHERE capability=?',(cap,)).fetchone()
        if row['lease_token'] and row['lease_token'] != token: return
        count = row['failures']+1
        structural = exc.code == 'incompatible'
        missing = exc.code == 'not_provided'
        opened = structural or count >= 3 or row['state']=='half_open'
        state = ('incompatible' if structural else 'unavailable' if missing else 'open') if opened else 'degraded'
        delay = WINDOW if structural or missing else min(21600,300 * 2**min(count-3,6))
        generation = row['generation'] + int(opened and row['state'] not in ('open','incompatible','unavailable','half_open'))
        conn.execute('UPDATE xchina_source_health SET state=?,failures=?,next_retry=?,error_code=?,error=?,generation=?,lease_token=NULL,lease_until=0 WHERE capability=?',(state,count,now+delay if opened else 0,exc.code,str(exc)[:240],generation,cap))
        if generation != row['generation']: _notice(conn,cap,generation,False,now)

def guarded(cap, fn):
    token = permit(cap)
    try: result = fn()
    except XChinaError as exc:
        failure(cap,exc,token); raise
    except Exception:
        # Unexpected local exceptions are not evidence of source incompatibility.
        with db.get_db() as conn:
            conn.execute('UPDATE xchina_source_health SET lease_token=NULL,lease_until=0 WHERE capability=? AND lease_token=?',(cap,token))
        raise
    success(cap,token)
    return result

def work_eligible(work_id, *, probe=False):
    now = _now()
    with db.get_db() as conn:
        row = conn.execute('SELECT * FROM xchina_work_health WHERE work_id=?',(work_id,)).fetchone()
        if row and (row['lease_until']>now or (row['next_retry']>now and (not probe or row['state']=='not_provided'))): return False
        rows = conn.execute('SELECT attempted_at FROM xchina_download_attempts WHERE work_id=? AND attempted_at>? ORDER BY attempted_at',(work_id,now-WINDOW)).fetchall()
        previews = conn.execute('SELECT COUNT(*) FROM xchina_preview_download_attempts WHERE work_id=? AND attempted_at>?',(work_id,now-WINDOW)).fetchone()[0]
    return len(rows)<DOWNLOAD_LIMIT and previews<PREVIEW_DOWNLOAD_LIMIT

def begin_work(work_id, *, probe=False):
    now,token = _now(),uuid.uuid4().hex
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('INSERT OR IGNORE INTO xchina_work_health(work_id) VALUES(?)',(work_id,))
        row = conn.execute('SELECT * FROM xchina_work_health WHERE work_id=?',(work_id,)).fetchone()
        if row['lease_until']>now or (row['next_retry']>now and (not probe or row['state']=='not_provided')): raise _blocked('此作品已进入冷却；不重复读取源站，旧缓存仍可用')
        conn.execute('UPDATE xchina_work_health SET lease_token=?,lease_until=? WHERE work_id=?',(token,now+LEASE,work_id))
    return token

def reserve_download(work_id):
    now = _now()
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM xchina_download_attempts WHERE attempted_at<?',(now-7*WINDOW,))
        rows = conn.execute('SELECT attempted_at FROM xchina_download_attempts WHERE work_id=? AND attempted_at>? ORDER BY attempted_at',(work_id,now-WINDOW)).fetchall()
        if len(rows)>=DOWNLOAD_LIMIT: raise _blocked('此作品在滚动 24 小时内已尝试下载 3 次，请等待配额恢复')
        conn.execute('INSERT INTO xchina_download_attempts(work_id,attempted_at) VALUES(?,?)',(work_id,now))

def reserve_preview_download(work_id):
    """Count each real sprite request; a six-frame preview needs at most six."""
    now = _now()
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM xchina_preview_download_attempts WHERE attempted_at<?',(now-7*WINDOW,))
        count = conn.execute('SELECT COUNT(*) FROM xchina_preview_download_attempts WHERE work_id=? AND attempted_at>?',(work_id,now-WINDOW)).fetchone()[0]
        if count>=PREVIEW_DOWNLOAD_LIMIT:
            raise _blocked('此作品滚动 24 小时的 6 张预览源图配额已用完；已有源图仍可复用')
        conn.execute('INSERT INTO xchina_preview_download_attempts(work_id,attempted_at) VALUES(?,?)',(work_id,now))

def end_work(work_id,token,exc=None):
    now = _now()
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM xchina_work_health WHERE work_id=? AND lease_token=?',(work_id,token)).fetchone()
        if not row: return
        if exc is None:
            conn.execute("UPDATE xchina_work_health SET state='cached',failures=0,last_success=?,next_retry=0,error_code=NULL,error=NULL,lease_token=NULL,lease_until=0 WHERE work_id=?",(now,work_id)); return
        count = row['failures']+1
        delay = 7*WINDOW if exc.code=='not_provided' else WINDOW if exc.code=='incompatible' else min(21600,300*2**min(count-1,6))
        attempts = conn.execute('SELECT attempted_at FROM xchina_download_attempts WHERE work_id=? AND attempted_at>? ORDER BY attempted_at',(work_id,now-WINDOW)).fetchall()
        previews = conn.execute('SELECT attempted_at FROM xchina_preview_download_attempts WHERE work_id=? AND attempted_at>? ORDER BY attempted_at',(work_id,now-WINDOW)).fetchall()
        retry = max(now+delay, attempts[0][0]+WINDOW if len(attempts)>=DOWNLOAD_LIMIT else 0,
                    previews[0][0]+WINDOW if len(previews)>=PREVIEW_DOWNLOAD_LIMIT else 0)
        conn.execute('UPDATE xchina_work_health SET state=?,failures=?,next_retry=?,error_code=?,error=?,lease_token=NULL,lease_until=0 WHERE work_id=?',(exc.code,count,retry,exc.code,str(exc)[:240],work_id))

def source_ready(cap):
    now = _now()
    with db.get_db() as conn:
        row = conn.execute('SELECT next_retry,lease_until FROM xchina_source_health WHERE capability=?',(cap,)).fetchone()
    return not row or (row['next_retry']<=now and row['lease_until']<=now)

def send_notice(payload):
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM xchina_source_notices WHERE id=? AND attempted_at IS NULL',(payload.get('notice_id'),)).fetchone()
        if not row: return {'skipped':True}
        conn.execute('UPDATE xchina_source_notices SET attempted_at=? WHERE id=?',(_now(),row['id']))
    from app.notifier import Notifier
    cap = '资料/作品' if row['capability']=='metadata' else '截图'
    restored = bool(row['recovered'])
    Notifier._send_nonblocking('xChina '+cap+('恢复' if restored else '来源异常'),
        '来源已通过真实请求验证，可继续按配额读取。' if restored else '已自动冷却并保留历史资料、对应关系和缓存。可在设置中查看来源健康状态。',
        event_type='success' if restored else 'warning')
    return {'completed':True}

def queue_due_probe():
    """Called only by idle worker; one due capability, no polling network on GET."""
    if db.get_setting('scheduler_enabled','true').lower()!='true': return
    now = _now()
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT capability FROM xchina_source_health WHERE state IN ('open','incompatible','unavailable','half_open') AND next_retry<=? AND lease_until<=? ORDER BY next_retry LIMIT 1",(now,now)).fetchone()
        if not row: return
        key = 'xchina_probe:'+row['capability']
        if conn.execute("SELECT 1 FROM background_jobs WHERE dedupe_key=? AND status IN ('queued','running')",(key,)).fetchone(): return
        stamp = datetime.now().isoformat()
        conn.execute("INSERT INTO background_jobs(job_type,payload,dedupe_key,max_attempts,created_at,updated_at) VALUES('xchina_source_probe',?,?,1,?,?)",(json.dumps({'capability':row['capability']}),key,stamp,stamp))

def run_probe(payload):
    cap = payload.get('capability')
    if cap == 'metadata':
        from app.xchina_client import fetch_page, endpoint_url, parse_profile
        with db.get_db() as conn: actor = conn.execute("SELECT xchina_url FROM actors WHERE xchina_url IS NOT NULL AND xchina_url!='' ORDER BY id LIMIT 1").fetchone()
        if not actor: return {'skipped':True}
        guarded(cap,lambda:parse_profile(fetch_page(endpoint_url(),actor[0]),actor[0]))
    elif cap == 'screenshots':
        from app.xchina_screenshots import screenshot_bytes, confirmed_video_screenshots
        with db.get_db() as conn:
            refs=confirmed_video_screenshots(conn,[r[0] for r in conn.execute('SELECT id FROM videos')])
        import re
        choices=[]; seen=set()
        from app.cover_cache import cache_path
        from app.xchina_screenshots import work_url
        directory=Path(db.DB_PATH).parent/'xchina_screenshots'
        for items in refs.values():
            for item in items:
                m=re.fullmatch(r'/api/actors/(\d+)/external-screenshot/([a-zA-Z0-9]+)\.jpg',item['image_url'])
                if (m and m[2] not in seen and work_eligible(m[2],probe=True)
                        and not cache_path(directory,work_url(m[2])).is_file()):
                    seen.add(m[2]); choices.append((int(m[1]),m[2]))
        # Rotate away from recently checked missing works. A cache hit is NOT a recovery probe.
        with db.get_db() as conn: times={r['work_id']:r['next_retry'] for r in conn.execute('SELECT work_id,next_retry FROM xchina_work_health')}
        choices.sort(key=lambda p:times.get(p[1],0))
        checked=missing=0
        for actor_id,work_id in choices[:PROBE_WORK_LIMIT]:
            checked+=1
            try:
                data=screenshot_bytes(actor_id,work_id,probe=True)
            except XChinaError as exc:
                if exc.code!='not_provided': raise
                missing+=1
                continue
            if data:
                return {'completed':True,'cached':1,'checked':checked,'missing_previews':missing}
        # No valid image could be tested. Bound one probe's page reads and
        # wait before rotating, without reporting a false source recovery.
        delay=300 if len(choices)>PROBE_WORK_LIMIT else WINDOW
        with db.get_db() as conn:
            conn.execute("""UPDATE xchina_source_health SET next_retry=?
                WHERE capability=? AND state IN ('open','incompatible','unavailable','half_open')
                  AND lease_until<=?""", (_now()+delay,cap,_now()))
        return {'skipped':True,'checked':checked,'missing_previews':missing}
    else: raise ValueError('未知外站来源能力')
    return {'completed':True}

def status():
    from app.xchina_screenshots import confirmed_video_screenshots
    from app.cover_cache import cache_path
    import re
    with db.get_db() as conn:
        health={r['capability']:dict(r) for r in conn.execute('SELECT * FROM xchina_source_health')}
        refs=confirmed_video_screenshots(conn,[r[0] for r in conn.execute('SELECT id FROM videos')])
        works={r['work_id']:dict(r) for r in conn.execute('SELECT * FROM xchina_work_health')}
    totals={'confirmed':0,'cached':0,'missing':0,'cooldown':0,'not_provided':0,'eligible':0}
    seen=set(); directory=Path(db.DB_PATH).parent/'xchina_screenshots'
    for items in refs.values():
        for item in items:
            if item['source_url'] in seen: continue
            seen.add(item['source_url']); totals['confirmed']+=1
            if cache_path(directory,item['source_url']).is_file(): totals['cached']+=1; continue
            totals['missing']+=1
            m=re.search(r'/id-([a-zA-Z0-9]+)\.html$',item['source_url']); row=works.get(m[1],{}) if m else {}
            if row.get('state')=='not_provided': totals['not_provided']+=1
            if not m or not work_eligible(m[1]) or not source_ready('screenshots'): totals['cooldown']+=1
            else: totals['eligible']+=1
    public={}
    for cap in ('metadata','screenshots'):
        row=health.get(cap,{'state':'unknown','failures':0})
        public[cap]={k:row.get(k) for k in ('state','failures','last_success','next_retry','error_code','error')}
    with db.get_db() as conn:
        last=conn.execute("SELECT updated_at FROM background_jobs WHERE job_type='xchina_screenshot' AND status='success' AND json_extract(result,'$.cached')=1 ORDER BY id DESC LIMIT 1").fetchone()
    return {'sources':public,'coverage':totals,'last_cached_job_at':last[0] if last else None,
            'policy':{'downloads_per_work':DOWNLOAD_LIMIT,'preview_images_per_work':PREVIEW_DOWNLOAD_LIMIT,
                      'window_hours':24,'negative_cache_days':7}}
