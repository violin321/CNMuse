"""Rolling source checks: preserve chosen magnets and record independent evidence."""
from datetime import datetime, timedelta
import json
import re
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from app.cd2_client import CD2Client
from app.database import get_db, get_setting, enqueue_background_job
from app.source_urls import source_host_aliases


def init_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS source_page_checks (
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        state TEXT NOT NULL, current_identities TEXT NOT NULL DEFAULT '[]',
        final_url TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', review_note TEXT NOT NULL DEFAULT '',
        last_checked_at TEXT NOT NULL, next_check_at TEXT NOT NULL,
        failures INTEGER NOT NULL DEFAULT 0, new_link_count INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS source_page_check_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        state TEXT NOT NULL, identities TEXT NOT NULL, final_url TEXT NOT NULL,
        note TEXT NOT NULL, checked_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_source_history_video ON source_page_check_history(video_id,id);
    CREATE INDEX IF NOT EXISTS idx_source_check_due ON source_page_checks(next_check_at);
    CREATE TABLE IF NOT EXISTS source_change_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        generation INTEGER NOT NULL, primary_identity TEXT NOT NULL,
        decision TEXT NOT NULL CHECK(decision IN ('keep_primary','supplement')),
        source_revision TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_source_decision_generation
        ON source_change_decisions(video_id,generation,primary_identity,id);
    CREATE TABLE IF NOT EXISTS supplement_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        root TEXT NOT NULL UNIQUE, dest_folder TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'review', base_identity TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_supplement_open ON supplement_batches(video_id) WHERE state='review';
    CREATE TABLE IF NOT EXISTS supplement_members (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id INTEGER NOT NULL REFERENCES supplement_batches(id) ON DELETE CASCADE,
        link_id INTEGER NOT NULL REFERENCES video_source_links(id) ON DELETE CASCADE,
        identity TEXT NOT NULL, magnet TEXT NOT NULL, staging_folder TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', error TEXT NOT NULL DEFAULT '',
        external_task_id TEXT, decision TEXT NOT NULL DEFAULT 'pending',
        selected_paths TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(batch_id,link_id)
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_supplement_identity ON supplement_members(identity)
        WHERE status IN ('pending','success','uncertain');
    """)
    columns = {row[1] for row in conn.execute('PRAGMA table_info(source_page_checks)')}
    if 'review_generation' not in columns:
        conn.execute('ALTER TABLE source_page_checks ADD COLUMN review_generation INTEGER NOT NULL DEFAULT 1')
    # The epoch belongs to the persisted primary pointer as well as the page.
    # A -> B -> A must not revive an approval made before either change.
    conn.executescript("""
    CREATE TRIGGER IF NOT EXISTS source_review_primary_changed
    AFTER UPDATE OF magnet ON videos
    WHEN COALESCE(OLD.magnet,'') != COALESCE(NEW.magnet,'')
    BEGIN
        UPDATE source_page_checks SET review_generation=review_generation+1
        WHERE video_id=NEW.id;
    END;
    """)


def check_record(conn, code):
    row = conn.execute('SELECT s.* FROM source_page_checks s JOIN videos v ON v.id=s.video_id WHERE v.code=?', (code,)).fetchone()
    if not row:
        return None
    result = dict(row)
    result['current_identities'] = json.loads(result['current_identities'])
    primary = conn.execute('SELECT magnet FROM videos WHERE code=?', (code,)).fetchone()
    decision = conn.execute("""SELECT * FROM source_change_decisions
        WHERE video_id=? AND generation=? AND primary_identity=? ORDER BY id DESC LIMIT 1""",
        (result['video_id'], result['review_generation'], CD2Client.magnet_identity(primary['magnet'] or ''))).fetchone()
    result['review_decision'] = dict(decision) if decision else None
    if result['review_decision']:
        result['review_decision'].pop('evidence', None)
    return result


def assert_source_usable(conn, code):
    row = conn.execute('SELECT source FROM videos WHERE code=?', (code,)).fetchone()
    check = check_record(conn, code)
    primary = conn.execute('SELECT magnet FROM videos WHERE code=?',(code,)).fetchone()
    mismatch = bool(check and check['current_identities'] and primary and CD2Client.magnet_identity(primary['magnet'] or '') not in check['current_identities'])
    if row and row['source'] != 'manual' and check and (mismatch or check['state'] in {'magnet_conflict', 'redirect', 'redirect_conflict'}):
        raise ValueError('源站磁链或编号发生变化，请先核查来源差异；保留现有资源')


def record_observation(conn, code, identities, *, state=None, final_url='', now=None):
    """Caller supplies verified, same-work HTML evidence; never writes videos."""
    from app.source_resources import sync_source_links, _assert_idle
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    else:
        # An explicit deferred transaction may already hold a stale read
        # snapshot. Reserve its writer before reading the epoch; SQLite must
        # reject BUSY_SNAPSHOT instead of falling back to an older approval.
        conn.execute('UPDATE source_page_checks SET review_generation=review_generation WHERE 0')
    now = now or datetime.now()
    video = conn.execute('SELECT id,magnet,detail_url FROM videos WHERE code=?', (code,)).fetchone()
    if not video:
        raise ValueError('影片不存在')
    try:
        links = [CD2Client.normalize_download_link(value) for value in identities]
    except ValueError as exc:
        raise ValueError('源站存在无法识别的 Magnet 或 ed2k 链接，未更新资源清单') from exc
    identities = list(dict.fromkeys(CD2Client.magnet_identity(value) for value in links))
    old = conn.execute('SELECT * FROM source_page_checks WHERE video_id=?', (video['id'],)).fetchone()
    primary = CD2Client.magnet_identity(video['magnet'] or '')
    if state is None:
        state = 'missing' if not identities else ('magnet_conflict' if primary and primary not in identities else 'ok')
    notes = {'ok': '源页已核对', 'missing': '待补资源：源页没有 Magnet 或 ed2k 链接',
             'magnet_conflict': '源页磁链与所选主磁链不同，保留本地主磁链等待核查',
             'redirect': '源页编号跳转，磁链一致；保留原编号等待核查',
             'redirect_conflict': '源页编号跳转且未确认磁链一致',
             'network_error': '源页请求失败，已保留历史资源并延后重试',
             'invalid_page': '源页正文未确认，已保留历史资源并延后重试'}
    if state not in notes:
        raise ValueError('源页检查状态无效')
    attempt_state = state
    attempt_final_url = final_url or video['detail_url']
    new_count = int(old['new_link_count']) if old else 0
    if state in {'ok', 'missing', 'magnet_conflict'}:
        _assert_idle(conn, code, transfers=True)
        known = {r['identity'] for r in conn.execute('SELECT identity FROM video_source_links WHERE video_id=?', (video['id'],))}
        new_count += len(set(identities) - known)
        sync_source_links(conn, video['id'], links)
    failures = (int(old['failures']) + 1 if old else 1) if state in {'network_error', 'invalid_page'} else 0
    hours = min(168, 6 * 2 ** min(failures - 1, 5)) if failures else 168
    preserved = json.loads(old['current_identities']) if old else []
    current = preserved if failures else identities
    if failures and old:
        # A transport failure is not evidence of a changed page. Keep the
        # verified relationship and its epoch; failures still block transfers.
        state, final_url = old['state'], old['final_url']
    final_url = final_url or video['detail_url']
    # Ordinary periodic checks refresh freshness, not the user's decision.
    # Actual page changes advance monotonically, even when the page later
    # returns to an earlier set of identities or a test clock is frozen.
    changed = not old or (old['state'] != state
        or set(json.loads(old['current_identities'])) != set(current)
        or old['final_url'] != final_url)
    generation = int(old['review_generation']) + int(changed) if old else 1
    conn.execute("""INSERT INTO source_page_checks
        (video_id,state,current_identities,final_url,note,last_checked_at,next_check_at,failures,new_link_count,review_generation)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET
        state=excluded.state,current_identities=excluded.current_identities,final_url=excluded.final_url,
        note=excluded.note,last_checked_at=excluded.last_checked_at,next_check_at=excluded.next_check_at,
        failures=excluded.failures,new_link_count=excluded.new_link_count,review_generation=excluded.review_generation""",
        (video['id'], state, json.dumps(current), final_url, notes[attempt_state],
         now.isoformat(), (now + timedelta(hours=hours)).isoformat(), failures, new_count, generation))
    conn.execute('INSERT INTO source_page_check_history(video_id,state,identities,final_url,note,checked_at) VALUES(?,?,?,?,?,?)',
                 (video['id'],attempt_state,json.dumps(identities),attempt_final_url,notes[attempt_state],now.isoformat()))
    added = new_count - (int(old['new_link_count']) if old else 0)
    if added or (changed and state in {'missing', 'magnet_conflict', 'redirect', 'redirect_conflict'}) or (failures == 1):
        from app.notifications import record
        content = '源页请求失败，已保留历史资源与核查状态并延后重试' if failures else notes[state]
        if added:
            content += f'；检测到 {added} 条新增磁链，请核查后处理'
        record(conn, f"{'资源复查失败' if failures else '资源待更新'}：[{code}]", content,
               event_type='source_error' if failures else 'resource_update', code=code)
    return check_record(conn, code)


def check_source_page(code):
    from app.source_parser import validate_detail_url, SourceParseError
    with get_db() as conn:
        video = conn.execute('SELECT detail_url,magnet FROM videos WHERE code=?', (code,)).fetchone()
    if not video:
        raise ValueError('影片不存在')
    url = video['detail_url'] or ''
    base_url = get_setting('base_url', 'https://madouqu.com')
    aliases = get_setting('source_url_aliases', '')
    allowed = source_host_aliases(base_url, aliases)
    def valid(value):
        if not isinstance(value, str) or re.search(r'[\x00-\x20\\]', value):
            return False
        dest=urlsplit(value)
        base = urlsplit(base_url)
        host = (dest.hostname or '').lower().rstrip('.')
        default_port = 443 if dest.scheme == 'https' else 80
        allowed_port = base.port if host == (base.hostname or '').lower().rstrip('.') and base.port is not None else default_port
        permitted = (dest.scheme in {'http','https'} and host in allowed and not dest.username
                and not dest.password and not dest.query and not dest.fragment
                and dest.port in (None,allowed_port))
        if not permitted:
            return False
        try:
            validate_detail_url(value, base_url=base_url, aliases=aliases)
        except SourceParseError:
            return False
        return True
    try:
        valid_url=valid(url)
    except ValueError:
        valid_url=False
    if not valid_url:
        with get_db() as conn:
            record_observation(conn,code,[],state='invalid_page',final_url=url)
        return {'success':False,'source_read_success':False,'source_read_state':'invalid_page',
                'checked':1,'resource_count':0,'review_required':True,
                'message':'源页地址未确认，已保留历史资源；本次读取未完成'}
    from app.network_proxy import proxy_map
    from app.source_resources import extract_source_links
    from app.source_parser import parse_detail, SourceParseError
    state, identities, final = None, [], url
    verified_body = False
    parse_reason = ''
    headers = {'User-Agent': get_setting('user_agent', 'CNMuse'),
               'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'}
    try:
        with requests.Session() as session:
            for _ in range(4):
                with session.get(final, headers=headers,
                                 proxies=proxy_map(), timeout=(6, 15), allow_redirects=False, stream=True) as response:
                    if response.is_redirect:
                        try:
                            target = urljoin(final, response.headers.get('Location', ''))
                            valid_target = valid(target)
                        except ValueError:
                            valid_target = False
                        if not valid_target:
                            state = 'redirect_conflict'; break
                        # Same-source redirects can still select another work.
                        # Never request or adopt that target's resource links.
                        target_identity = validate_detail_url(target, base_url=base_url, aliases=aliases)['code']
                        requested_identity = validate_detail_url(url, base_url=base_url, aliases=aliases)['code']
                        if target_identity.casefold() != requested_identity.casefold():
                            state = 'redirect_conflict'; final = target; break
                        final = target
                        continue
                    if response.status_code != 200:
                        state = 'network_error'; break
                    body = bytearray()
                    for chunk in response.iter_content(65536):
                        body.extend(chunk)
                        if len(body) > 5 * 1024**2:
                            raise ValueError('源页正文过大')
                    response_url = getattr(response, 'url', None)
                    actual_url = response_url if isinstance(response_url, str) and response_url else final
                    try:
                        parsed = parse_detail(bytes(body).decode('utf-8', errors='replace'),
                                              requested_url=url, final_url=actual_url,
                                              base_url=base_url, aliases=aliases)
                    except SourceParseError as exc:
                        state = 'invalid_page'
                        parse_reason = exc.reason
                        final = actual_url
                        break
                    final = actual_url
                    verified_body = True
                    body_soup = BeautifulSoup(parsed['body_html'], 'html.parser')
                    identities = [item['magnet'] for item in extract_source_links(body_soup, verified_body=True)]
                    break
            else:
                state = 'invalid_page'
    except (requests.RequestException, ValueError):
        state = 'network_error'
    with get_db() as conn:
        result = record_observation(conn, code, identities, state=state, final_url=final)
        from app.source_change_review import source_review_context
        from app.source_resources import source_links
        current_video = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
        context = source_review_context(current_video, result, source_links(conn, code))
    read_success = verified_body and not result['failures']
    return {'success': read_success, 'source_read_success': read_success,
            'source_read_state': state or result['state'], 'checked': 1, 'resource_count': len(identities) if read_success else 0,
            'source_parse_reason': parse_reason,
            'message': f'已读取 {len(identities)} 条当前源页链接；未提交转存' if read_success
                       else '源页读取未完成，已保留历史资源与核对状态；请核查后重新读取',
            'review_required': bool(not read_success or result['failures'] or result['state'] in {'network_error', 'invalid_page'}
                                    or context['source_decision_pending'])}


def queue_due_checks():
    if get_setting('source_recheck_enabled', 'true').lower() != 'true':
        return {'success': True, 'queued': 0}
    limit = max(1, min(100, int(get_setting('source_recheck_batch_size', '32'))))
    with get_db() as conn:
        rows = conn.execute("""SELECT v.code FROM videos v LEFT JOIN source_page_checks s ON s.video_id=v.id
            WHERE COALESCE(v.detail_url,'')!='' AND (s.video_id IS NULL OR s.next_check_at<=?)
            ORDER BY COALESCE(s.next_check_at,''),v.id LIMIT ?""", (datetime.now().isoformat(),limit)).fetchall()
    queued = sum(not enqueue_background_job('check_source_page', {'code':r['code']}, dedupe_key='check_source_page:'+r['code'])['duplicate'] for r in rows)
    return {'success': True, 'queued': queued}


def assert_can_delete(conn, code):
    """Do not erase accepted/uncertain supplemental identities or their audit trail."""
    from app.source_resources import _assert_idle
    _assert_idle(conn,code,transfers=True)
    if conn.execute("""SELECT 1 FROM supplement_batches b JOIN videos v ON v.id=b.video_id
        JOIN supplement_members m ON m.batch_id=b.id WHERE v.code=?
        AND m.status IN ('pending','success','uncertain') LIMIT 1""",(code,)).fetchone():
        raise ValueError('影片仍有受保护的补充资源，请保留影片与转存记录')
