"""Durable in-app event messages, independent of external push delivery."""
from datetime import datetime, timedelta
import json
import logging
import re

from app.database import get_db, register_job_result_hook
from app.schema import init_notification_schema as init_schema


def _text(value, limit):
    # Notifications can contain upstream errors. Do not retain credential URLs.
    value = str(value or '')
    value = re.sub(r'https?://[^\s<>]+', '[链接已省略]', value)
    value = re.sub(r'(?i)(authorization|api[_-]?key|token|password|secret)\s*[:=]\s*[^\s,;]+', r'\1=[已隐藏]', value)
    return value[:limit]


def _record(conn, title, content, *, event_type='info', level=None, code='', job_id=None, dedupe_key=None, created_at=None):
    if level is None:
        level = ('error' if event_type in {'error', 'mdc_failed', 'mdc_metadata_conflict', 'job_failed', 'delivery_failed'} else
                 'warning' if event_type in {'warning', 'mdc_fallback', 'collection_review', 'resource_update', 'source_error', 'job_review'} else
                 'success' if event_type in {'success', 'download_push', 'mdc_success', 'clean_organize', 'collection_archive', 'emby_imported'} else 'info')
    if level not in {'info', 'success', 'warning', 'error'}:
        raise ValueError('无效的消息级别')
    cursor = conn.execute("""INSERT INTO app_notifications
        (event_type,level,title,content,video_code,job_id,dedupe_key,created_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO NOTHING""",
        (str(event_type)[:80], level, _text(title, 300), _text(content, 6000), str(code or '')[:100],
         job_id if type(job_id) is int and job_id > 0 else None, dedupe_key,
         created_at or datetime.now().isoformat()))
    return cursor.lastrowid if cursor.rowcount else None


def record(conn, title, content, *, deliver=False, cover_url=None, extra=None, **kwargs):
    try:
        nid = _record(conn, title, content, **kwargs)
        if nid and deliver:
            from app.notification_delivery import enqueue_deliveries

            enqueue_deliveries(
                conn,
                nid,
                event_type=kwargs.get("event_type", "info"),
                title=title,
                content=content,
                cover_url=cover_url,
                extra=extra,
            )
        return nid
    except Exception:
        # Do not recursively write logs through this same busy transaction.
        logging.getLogger(__name__).warning('站内消息保存失败；原操作结果保留')
        return None


def record_event(title, content, **kwargs):
    """A failed notification store must never undo an accepted business action."""
    try:
        with get_db() as conn:
            return record(conn, title, content, **kwargs)
    except Exception:
        from app.database import log_event
        log_event('WARNING', '站内消息保存失败；原操作结果保留', 'notifications')
        return None


def _seed_pending(conn):
    """Show current outstanding work once on upgrade; do not invent old pushes."""
    for row in conn.execute("""SELECT v.code,s.* FROM source_page_checks s JOIN videos v ON v.id=s.video_id
        WHERE s.new_link_count>0 OR s.state IN ('missing','magnet_conflict','redirect','redirect_conflict')""").fetchall():
        content = row['note']
        if row['new_link_count']:
            content += f"；有 {row['new_link_count']} 条新增源链待核查"
        record(conn, f"当前资源待核查：[{row['code']}]", '启用站内通知时仍待处理。'+content,
               event_type='resource_update', code=row['code'], dedupe_key='initial-source:'+str(row['video_id']),
               created_at=row['last_checked_at'])
    for row in conn.execute("""SELECT v.code,b.id,COUNT(*) AS count,b.updated_at FROM supplement_batches b
        JOIN videos v ON v.id=b.video_id JOIN supplement_members m ON m.batch_id=b.id
        WHERE b.state='review' GROUP BY b.id""").fetchall():
        record(conn, f"补充资源待确认：[{row['code']}]", f"启用站内通知时，有 {row['count']} 条补充资源尚待内容确认。",
               event_type='collection_review', code=row['code'], dedupe_key='initial-supplement:'+str(row['id']),
               created_at=row['updated_at'])
    for row in conn.execute("""SELECT * FROM background_jobs WHERE status='failed' AND finished_at>=?
        ORDER BY id DESC LIMIT 20""", ((datetime.now()-timedelta(days=1)).isoformat(),)).fetchall():
        record(conn, f"后台任务失败：#{row['id']}", '启用站内通知时，最近一天仍有失败任务，请核查任务记录。',
               event_type='job_failed', job_id=row['id'], dedupe_key='initial-job:'+str(row['id']),
               created_at=row['finished_at'])


def snapshot(*, unread_only=False, level='all', page=1, limit=20):
    clauses, params = ['deleted_at IS NULL'], []
    if unread_only:
        clauses.append('read_at IS NULL')
    if level != 'all':
        clauses.append('level=?'); params.append(level)
    where = ' WHERE '+' AND '.join(clauses) if clauses else ''
    with get_db() as conn:
        # Read and deletion watermarks must use the same snapshot as the list.
        # Keep tombstones in MAX(id), so clearing messages never moves it back.
        conn.execute('BEGIN')
        summary = conn.execute('''SELECT COUNT(*) AS total_count,
            COALESCE(SUM(read_at IS NULL),0) AS unread_count,
            COALESCE(SUM(read_at IS NOT NULL),0) AS read_count,
            COALESCE((SELECT MAX(id) FROM app_notifications),0) AS latest_id
            FROM app_notifications WHERE deleted_at IS NULL''').fetchone()
        total = conn.execute('SELECT COUNT(*) FROM app_notifications'+where, params).fetchone()[0]
        items = [dict(row) for row in conn.execute('SELECT * FROM app_notifications'+where+' ORDER BY id DESC LIMIT ? OFFSET ?', params+[limit,(page-1)*limit])]
        from app.notification_delivery import deliveries_for_notifications
        deliveries_map = deliveries_for_notifications(conn, [item['id'] for item in items])
    for item in items:
        item.pop('dedupe_key', None)
        item.pop('deleted_at', None)
        item['deliveries'] = deliveries_map.get(item['id'], [])
    return {'success': True, 'items': items, 'total': total, 'unread_count': summary['unread_count'],
            'total_count': summary['total_count'], 'read_count': summary['read_count'],
            'latest_id': summary['latest_id'], 'page': page, 'limit': limit, 'has_more': page*limit < total}


def mark_read(*, ids=(), through_id=None):
    if bool(ids) == (through_id is not None):
        raise ValueError('请选择指定消息或已查看的消息范围')
    with get_db() as conn:
        if through_id is not None:
            conn.execute('UPDATE app_notifications SET read_at=? WHERE deleted_at IS NULL AND read_at IS NULL AND id<=?', (datetime.now().isoformat(),through_id))
        else:
            conn.execute('UPDATE app_notifications SET read_at=? WHERE deleted_at IS NULL AND read_at IS NULL AND id IN ('+','.join('?' for _ in ids)+')',
                         [datetime.now().isoformat(),*ids])
        changed = conn.execute('SELECT changes()').fetchone()[0]
    return {'success': True, 'marked_read': changed}


def delete_notifications(*, scope, notification_id=None, through_id=None):
    """Hide selected messages while retaining event deduplication tombstones."""
    if scope == 'single':
        if type(notification_id) is not int or not 0 < notification_id <= 9223372036854775807 or through_id is not None:
            raise ValueError('请选择有效的单条消息')
        clause, params = 'id=?', [notification_id]
    elif scope in {'read', 'all'}:
        if type(through_id) is not int or not 0 <= through_id <= 9223372036854775807 or notification_id is not None:
            raise ValueError('请选择已查看的消息范围')
        clause, params = 'id<=?', [through_id]
        if scope == 'read':
            clause += ' AND read_at IS NOT NULL'
    else:
        raise ValueError('无效的删除范围')
    with get_db() as conn:
        cursor = conn.execute('UPDATE app_notifications SET deleted_at=? WHERE deleted_at IS NULL AND '+clause,
                              [datetime.now().isoformat(), *params])
        changed = cursor.rowcount
    return {'success': True, 'deleted_count': changed}


def record_job_result(conn, job, success, result, error):
    data = result if isinstance(result, dict) else {}
    # Source checks already emit one evidence-change message in their own
    # transaction. A successful unchanged recheck must not create another alert.
    if success and job['job_type'] in {'check_source_page', 'refresh_source_resources'}:
        return
    supplement_review = success and job['job_type'] == 'push_source_supplements' and data.get('submitted_count', 0) > 0
    if success and not supplement_review and not data.get('partial') and not data.get('review_required') and not data.get('failed_count') and not data.get('uncertain_count'):
        return
    try:
        payload = json.loads(job['payload'] or '{}')
    except (TypeError, ValueError):
        payload = {}
    code = payload.get('code', '') if isinstance(payload, dict) else ''
    detail = f"任务类型：{job['job_type']}\n"+(str(error or '') if not success else '任务已执行，仍有资源需要核查；请查看任务结果。')
    record(conn, f"后台任务{'失败' if not success else '待核查'}：#{job['id']}", detail,
           event_type='job_failed' if not success else 'job_review', code=code, job_id=job['id'],
           deliver=True, extra={'code': code, 'title': f"后台任务{'失败' if not success else '待核查'}：#{job['id']}"})


register_job_result_hook(record_job_result)
from app.notification_delivery import register_notice_recorder as _register_notice_recorder
_register_notice_recorder(record)
