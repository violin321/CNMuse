"""Bind an explicit source-change decision to verified source-page evidence.

This module only describes and validates independent supplemental transfers.
It never adopts a new primary link or changes a published video's state.
"""
from datetime import datetime, timedelta
import hashlib
import json
import re

from app.cd2_client import CD2Client


_CANONICAL_IDENTITY = re.compile(r'(?:magnet:\?xt=urn:btih:[0-9a-f]{40}|ed2k:[0-9a-f]{32}:[1-9][0-9]*)')
_SOURCE_TTL_HOURS = 24


def _current_identities(check):
    current = (check or {}).get('current_identities') or []
    if isinstance(current, str):
        try:
            current = json.loads(current)
        except (ValueError, TypeError):
            return []
    if not isinstance(current, list) or any(not isinstance(value, str) for value in current):
        return []
    return list(dict.fromkeys(value for value in current if value))


def _source_freshness(check, *, now=None):
    """Describe evidence age without reading a source or changing approval inputs."""
    last_checked_at = str((check or {}).get('last_checked_at') or '') or None
    result = {'status': 'missing' if not check else 'invalid_time',
              'last_checked_at': last_checked_at,
              'expires_at': None, 'ttl_hours': _SOURCE_TTL_HOURS}
    if not check:
        return result
    try:
        checked = datetime.fromisoformat(str(check.get('last_checked_at') or ''))
        current_time = now or datetime.now(checked.tzinfo)
        if checked.tzinfo is not None and current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=checked.tzinfo)
        elif checked.tzinfo is None and current_time.tzinfo is not None:
            current_time = current_time.replace(tzinfo=None)
        age = current_time - checked
        if age < -timedelta(minutes=5):
            return result
        expires_at = checked + timedelta(hours=_SOURCE_TTL_HOURS)
        result.update(status='expired' if age > timedelta(hours=_SOURCE_TTL_HOURS) else 'fresh',
                      expires_at=expires_at.isoformat())
    except (AttributeError, TypeError, ValueError, OverflowError):
        # Bad timezone or extreme timestamps must never make a transfer usable.
        return result
    return result


def _freshness_problem(check, *, now=None, freshness=None):
    status = (freshness if freshness is not None else _source_freshness(check, now=now))['status']
    if status == 'expired':
        return '源页检查已过期，请先重新读取源站后补充转存'
    if status != 'fresh':
        return '源页检查时间无效，请先重新读取源站'
    return ''


def _evidence_block(check, primary, current, *, now=None, freshness=None):
    if not check:
        return 'source_check_missing', '请先核查源页，再补充转存；原资源保留'
    if check.get('failures'):
        return 'source_read_failed', '源页请求失败，请先重新读取源站；原资源保留'
    if check.get('state') in {'redirect', 'redirect_conflict'}:
        return 'source_redirect', '源页编号发生跳转，请先人工核查来源；不能确认补充转存'
    if check.get('state') in {'network_error', 'invalid_page'}:
        return 'source_read_failed', '源页请求失败或正文未确认，请先重新读取源站'
    freshness = freshness if freshness is not None else _source_freshness(check, now=now)
    problem = _freshness_problem(check, freshness=freshness)
    if problem:
        code = 'source_evidence_expired' if freshness['status'] == 'expired' else 'source_check_time_invalid'
        return code, problem
    if not primary:
        return 'primary_unverifiable', '原资源链接无法核验，请先人工核查；未采用新链接'
    if not current:
        return 'source_links_missing', '源页没有可核验的当前资源链接，请先重新读取源站'
    if check.get('state') not in {'ok', 'magnet_conflict'}:
        return 'source_state_unverified', '源页状态尚未确认，请先重新读取源站'
    if check.get('state') == 'ok' and primary not in current:
        return 'source_relation_changed', '源页与原资源关系已变化，请刷新来源差异后确认'
    if check.get('state') == 'magnet_conflict' and primary in current:
        return 'source_relation_changed', '源页与原资源关系已变化，请刷新来源差异后确认'
    return '', ''


def _evidence_problem(check, primary, current, *, now=None):
    return _evidence_block(check, primary, current, now=now)[1]


def _primary_presence(check, primary, current, *, now=None, freshness=None):
    """Describe verified link membership, never disappearance of the video."""
    unknown = ('unknown', '当前来源证据尚未确认，暂不能判断主链接是否仍在源页；原入库版本保留。')
    if (not primary or not _CANONICAL_IDENTITY.fullmatch(primary) or not check or check.get('failures')
            or check.get('state') not in {'ok', 'missing', 'magnet_conflict'}
            or _freshness_problem(check, now=now, freshness=freshness)):
        return unknown
    raw = check.get('current_identities')
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return unknown
    if not isinstance(raw, list) or any(not isinstance(identity, str)
            or not _CANONICAL_IDENTITY.fullmatch(identity) for identity in raw):
        return unknown
    # A changed local pointer can disagree with an older successful relation.
    # It needs a fresh comparison before it can describe today's source page.
    if ((check['state'] == 'ok' and primary not in current)
            or (check['state'] == 'magnet_conflict' and primary in current)
            or (check['state'] == 'missing' and current)
            or (check['state'] != 'missing' and not current)):
        return unknown
    if primary in current:
        return 'present', ''
    if not current:
        return 'not_listed', '本次源页未列出下载链接，原入库版本保留。'
    labels = {'ed2k': 'ed2k', 'magnet': 'Magnet'}
    primary_type = primary.split(':', 1)[0]
    current_types = {identity.split(':', 1)[0] for identity in current}
    if primary_type in labels and primary_type not in current_types and current_types <= labels.keys():
        listed = '、'.join(labels[kind] for kind in sorted(current_types))
        return 'not_listed', f'本地主资源为 {labels[primary_type]}，源页列出 {listed} 链接；是否同一内容需另行核对，原入库版本保留。'
    return 'not_listed', '源页资源与本地主资源链接不同，需核对内容；原入库版本保留。'


def source_review_context(video, check, links, *, now=None):
    """Describe old/current links and a revision for the exact reviewed evidence."""
    video = dict(video)
    check = dict(check) if check else None
    links = [dict(link) for link in links]
    primary = CD2Client.magnet_identity(video.get('magnet') or '')
    current = _current_identities(check)
    decision = (check or {}).get('review_decision')
    generation = int((check or {}).get('review_generation') or 0)
    check_evidence = {key: value for key, value in (check or {}).items() if key != 'review_decision'} if check else None
    evidence = {
        'video_id': video.get('id'), 'code': video.get('code'),
        'primary_identity': primary, 'check': check_evidence,
        'current_identities': current,
        'links': sorted(links, key=lambda link: (link.get('id') or 0, link.get('identity') or '')),
    }
    revision = hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    freshness = _source_freshness(check, now=now)
    blocked_code, blocked = _evidence_block(check, primary, current, freshness=freshness)
    presence, presence_message = _primary_presence(check, primary, current, freshness=freshness)
    changed = bool(check and check.get('state') == 'magnet_conflict' and primary not in current)
    needs_decision = bool(primary and check and (check.get('state') in {'missing', 'magnet_conflict', 'redirect', 'redirect_conflict'}
        or (check.get('state') == 'ok' and any(identity != primary for identity in current))))
    # check_record only loads a matching generation; keep this public helper
    # safe for callers supplying their own evidence dictionaries too.
    if decision and (decision.get('generation') != generation or decision.get('primary_identity') != primary):
        decision = None
    resources = []
    for link in links:
        identity = link.get('identity') or CD2Client.magnet_identity(link.get('magnet') or '')
        is_primary = bool(primary and identity == primary)
        in_current = identity in current
        role = 'primary' if is_primary else ('current' if in_current else 'historical')
        resources.append({
            **link, 'identity': identity, 'role': role,
            'role_label': '当前主资源（保留）' if is_primary else ('当前源页资源' if in_current else '历史源链（保留）'),
            'is_primary': is_primary, 'in_current': in_current,
        })
    return {
        'source_revision': revision, 'primary_identity': primary,
        'primary_magnet': video.get('magnet') or '',
        'primary_in_current': bool(primary and primary in current),
        'primary_presence': presence, 'primary_presence_message': presence_message,
        'current_identities': current, 'resources': resources,
        'requires_source_change_confirmation': changed,
        'can_confirm_source_change': changed and not blocked,
        'can_transfer': not blocked and not changed,
        'blocked_reason': blocked,
        'transfer_blocked_code': blocked_code or ('source_change_confirmation_required' if changed else ''),
        'source_freshness': freshness,
        'source_generation': generation, 'source_decision': decision,
        'source_decision_pending': needs_decision and not decision,
        'can_keep_primary': needs_decision and not decision and bool(primary),
    }


def assert_source_transfer(video, check, links, *, confirm_source_change=False, source_revision=None, now=None):
    """Allow normal evidence, or the user's exact, explicit conflict decision."""
    context = source_review_context(video, check, links, now=now)
    if context['blocked_reason']:
        raise ValueError(context['blocked_reason'])
    if source_revision is not None and source_revision != context['source_revision']:
        raise ValueError('源页或原资源已变化，请刷新来源差异后重新确认')
    if context['requires_source_change_confirmation']:
        if confirm_source_change is not True:
            raise ValueError('源页链接已变化，请核查新旧差异并明确确认；原资源保留')
        if not source_revision or source_revision != context['source_revision']:
            raise ValueError('源页或原资源已变化，请刷新来源差异后重新确认')
    return context


def record_source_decision(conn, code, *, decision, source_revision, note=''):
    """Save a local decision for this epoch without adopting or publishing media."""
    if decision not in {'keep_primary', 'supplement'}:
        raise ValueError('来源核对决定无效')
    from app.source_resources import source_links
    from app.source_review import check_record
    video = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
    if not video:
        raise ValueError('影片不存在')
    check = check_record(conn, code)
    context = source_review_context(video, check, source_links(conn, code))
    if not source_revision or context['source_revision'] != source_revision:
        raise ValueError('源页或原资源已变化，请刷新来源差异后重新确认')
    if not context['source_generation'] or not context['primary_identity']:
        raise ValueError('请先核查源页和原资源，再保存来源决定')
    if context['source_decision'] and context['source_decision']['decision'] == decision:
        return context
    if decision == 'keep_primary' and not context['source_decision_pending']:
        raise ValueError('当前没有待核对的来源变化')
    evidence = {'primary_identity': context['primary_identity'],
                'current_identities': context['current_identities'],
                'source_check': {key: value for key, value in check.items() if key != 'review_decision'}}
    conn.execute("""INSERT INTO source_change_decisions
        (video_id,generation,primary_identity,decision,source_revision,note,evidence,created_at)
        VALUES(?,?,?,?,?,?,?,?)""",
        (video['id'], context['source_generation'], context['primary_identity'], decision, source_revision,
         str(note).strip()[:500], json.dumps(evidence, ensure_ascii=False), datetime.now().isoformat()))
    return source_review_context(video, check_record(conn, code), source_links(conn, code))


def keep_primary_source(code, *, source_revision, note=''):
    from app.database import get_db
    from app.source_resources import _assert_idle, resource_snapshot
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        _assert_idle(conn, code, transfers=True)
        record_source_decision(conn, code, decision='keep_primary', source_revision=source_revision, note=note)
    return resource_snapshot(code)
