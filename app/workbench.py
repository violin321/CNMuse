"""Film-first intake workbench. All reads are persisted snapshots, never RPCs."""
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from typing import Literal
from app.database import enqueue_background_job
from app.database import get_db
from app.actor_identity import describe_actor, root_id_sql, source_name_matches_sql
from app.subscription_scope import subscription_expected_sql
from app.intake_projection import (
    STAGES, META, SORT_ORDERS, REMINDERS, REMINDER_FILTERS,
    intake_snapshot_cte as _snapshot_cte,
    register_intake_functions as _connect_functions,
    annotate_intake as _annotate,
)


def _private_snapshot(response: Response):
    response.headers['Cache-Control'] = 'no-store'


router = APIRouter(prefix='/api/workbench', tags=['workbench'], dependencies=[Depends(_private_snapshot)])


def _job_rows(conn, code=None, active_only=False):
    where = ["json_valid(payload)"]
    params = []
    if code:
        where.append("(json_extract(payload, '$.code')=? OR json_extract(payload, '$.source_code')=? OR json_extract(payload, '$.target_code')=?)")
        params.extend([code] * 3)
    if active_only:
        where.append("status IN ('queued','running')")
    return [dict(row) for row in conn.execute(
        "SELECT id, job_type, status, error_message, created_at, started_at, finished_at, available_at, "
        "json_extract(payload,'$.code') code, json_extract(payload,'$.source_code') source_code, "
        "json_extract(payload,'$.target_code') target_code FROM background_jobs WHERE " + ' AND '.join(where) +
        (' ORDER BY id DESC LIMIT 30' if code else ' ORDER BY id DESC'), params)]


def _actor_group_match_sql(video_alias: str, *, search: bool = False) -> str:
    """Match a source name without discarding the identity's other sources."""
    name_match = "selected_actor.name LIKE ? ESCAPE '\\'" if search else 'selected_actor.name = ?'
    return f"""EXISTS (
        SELECT 1 FROM (SELECT a.id,a.canonical_actor_id,n.name FROM actors a JOIN (
            SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases
        ) n ON n.actor_id=a.id) selected_actor
        JOIN actors source_actor
          ON {root_id_sql('source_actor')} = {root_id_sql('selected_actor')}
        WHERE {name_match} AND (
            {source_name_matches_sql(video_alias,'source_actor')}
            OR EXISTS (SELECT 1 FROM video_actors actor_match_va
                WHERE actor_match_va.video_id = {video_alias}.id
                  AND actor_match_va.actor_id = source_actor.id)
        )
    )"""


def _video_actor_rows(conn, video_ids):
    if not video_ids:
        return []
    slots = ','.join('?' for _ in video_ids)
    return conn.execute(f'''WITH owned AS (
        SELECT v.id AS video_id, a.id AS source_actor_id, 1 AS is_primary
        FROM videos v JOIN (SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases) n
          ON n.name=v.actor_name JOIN actors a ON a.id=n.actor_id WHERE v.id IN ({slots})
        UNION
        SELECT va.video_id, va.actor_id, va.is_primary FROM video_actors va
        WHERE va.video_id IN ({slots})
    )
    SELECT o.video_id, o.is_primary, source.id AS source_actor_id,
        source.name AS source_actor_name, source.is_subscribed,
        source.subscription_start_date, root.id, root.name,
        CASE WHEN {source_name_matches_sql('v','source')} THEN 1 ELSE 0 END AS is_source_primary
    FROM owned o JOIN actors source ON source.id = o.source_actor_id
    JOIN actors root ON root.id = {root_id_sql('source')}
    JOIN videos v ON v.id = o.video_id
    ORDER BY o.video_id, o.is_primary DESC, source.id''', [*video_ids, *video_ids]).fetchall()


def _decorate_video_actor_names(conn, items):
    by_id = {item['id']: item for item in items}
    for item in items:
        item['source_actor_name'] = item['actor_name']
        item['actor_names'] = []
        item['source_actor_names'] = []
    for row in _video_actor_rows(conn, list(by_id)):
        item = by_id[row['video_id']]
        if row['name'] not in item['actor_names']:
            item['actor_names'].append(row['name'])
        if row['source_actor_name'] not in item['source_actor_names']:
            item['source_actor_names'].append(row['source_actor_name'])
        if row['is_source_primary']:
            item['actor_name'] = row['name']
    for item in items:
        if not item['actor_names'] and item['actor_name']:
            item['actor_names'] = [item['actor_name']]
        if not item['source_actor_names'] and item['source_actor_name']:
            item['source_actor_names'] = [item['source_actor_name']]


@router.get('')
def list_workbench(scope: str = Query('subscription', pattern='^(subscription|all)$'),
                   stage: str = Query('pending'), q: str = Query('', max_length=200),
                   actor: str = Query('', max_length=200), page: int = Query(1, ge=1),
                   limit: int = Query(20, ge=1, le=100), sort_by: str = 'priority',
                   reminder: str = ''):
    if stage not in {*META, 'all', 'pending', 'expanded', 'attention', 'processing', 'waiting', 'done'}:
        raise HTTPException(422, '未知工作台筛选条件')
    if sort_by not in SORT_ORDERS:
        raise HTTPException(422, '未知工作台排序方式')
    if reminder and reminder not in REMINDER_FILTERS:
        raise HTTPException(422, '未知工作台提醒类别')
    conditions, params = ['1=1'], []
    if scope == 'subscription':
        conditions.append('subscription_expected=1')
    if actor:
        # For an actor-specific view, do not borrow a co-star's wider window.
        if scope == 'subscription':
            conditions.append(subscription_expected_sql('classified', selected_actor=True))
        else:
            conditions.append(_actor_group_match_sql('classified'))
        params.append(actor)
    if q.strip():
        conditions.append("(code LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' OR actor_name LIKE ? ESCAPE '\\' OR " + _actor_group_match_sql('classified', search=True) + ')')
        term = '%' + q.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        params.extend([term] * 4)
    where = ' AND '.join(conditions)
    cte = _snapshot_cte()
    with get_db() as conn:
        _connect_functions(conn)
        # Explicit transaction keeps summary and page consistent during worker writes.
        conn.execute('BEGIN')
        counts = {s: 0 for s in META}
        counts.update({r['stage']: r['n'] for r in conn.execute(cte + ' SELECT stage,COUNT(*) n FROM classified WHERE ' + where + ' GROUP BY stage', params)})
        groups = {g: sum(counts[s] for s in META if META[s]['group'] == g) for g in ['attention','processing','waiting','done']}
        active_groups = {'attention', 'processing', 'waiting'}
        groups.update(all=sum(counts.values()), folded=counts['folded'], pending=sum(groups[g] for g in active_groups))
        reminder_counts = conn.execute(cte + ' SELECT ' + ','.join(
            f'COALESCE(SUM(CASE WHEN {REMINDER_FILTERS[key]} THEN 1 ELSE 0 END),0) AS {key}'
            for key in REMINDER_FILTERS) + ' FROM classified WHERE ' + where, params).fetchone()
        reminders = [dict(id=key, label=label, hint=hint, icon=icon, count=reminder_counts[key])
                     for key, label, hint, icon, _ in REMINDERS]
        selected = [s for s in META if (stage == 'all' or s == stage or META[s]['group'] == stage
                    or (stage in ('pending','expanded') and META[s]['group'] in active_groups)
                    or (stage == 'expanded' and s == 'folded'))]
        placeholders = ','.join('?' for _ in selected)
        item_where = where + (f' AND {REMINDER_FILTERS[reminder]}' if reminder else '')
        total = conn.execute(cte + f' SELECT COUNT(*) FROM classified WHERE {item_where} AND stage IN ({placeholders})', [*params, *selected]).fetchone()[0] if reminder else sum(counts[s] for s in selected)
        page = min(page, max(1, (total + limit - 1) // limit))
        rows = conn.execute(cte + f' SELECT * FROM classified WHERE {item_where} AND stage IN ({placeholders}) ORDER BY {SORT_ORDERS[sort_by]} LIMIT ? OFFSET ?', [*params, *selected, limit, (page-1)*limit]).fetchall()
        jobs_by_code = {}
        for job in _job_rows(conn, active_only=True):
            for job_code in {job['code'], job['source_code'], job['target_code']} - {None, ''}:
                jobs_by_code.setdefault(job_code, job)
        items = [_annotate(r) for r in rows]
        _decorate_video_actor_names(conn, items)
        for item in items:
            item['active_job'] = jobs_by_code.get(item['code'])
        actors = [dict(r) for r in conn.execute(f'''SELECT DISTINCT root.name
            FROM actors source JOIN actors root ON root.id = {root_id_sql('source')}
            WHERE source.is_subscribed = 1 ORDER BY root.name''' if scope == 'subscription' else f'''
            SELECT DISTINCT root.name FROM actors source
            JOIN actors root ON root.id = {root_id_sql('source')}
            WHERE EXISTS (SELECT 1 FROM video_actors va WHERE va.actor_id = source.id)
               OR EXISTS (SELECT 1 FROM videos v WHERE {source_name_matches_sql('v','source')})
            ORDER BY root.name''')]
    return dict(items=items, total=total, page=page, limit=limit, sort_by=sort_by, counts=counts,
                summary=groups, reminders=reminders, reminder=reminder, stages=list(META.values()), actors=actors,
                snapshot_at=datetime.now().isoformat(timespec='seconds'))


class WorkbenchQueueRequest(BaseModel):
    action: Literal['submit', 'inspect']
    codes: list[str] = Field(min_length=1, max_length=100)


@router.post('/queue')
def queue_workbench(payload: WorkbenchQueueRequest):
    # Revalidate against the database: a stale browser must not queue a film
    # which has since become a conflict, shared-resource review, or collection.
    codes = list(dict.fromkeys(code.strip() for code in payload.codes if code.strip()))
    if not codes:
        raise HTTPException(422, '请先选择影片')
    with get_db() as conn:
        _connect_functions(conn)
        rows = conn.execute(_snapshot_cte() + ' SELECT * FROM classified WHERE code IN (' + ','.join('?' for _ in codes) + ')', codes).fetchall()
        by_code = {r['code']: r for r in rows}
        active_codes = {code for j in _job_rows(conn, active_only=True)
                        for code in (j['code'], j['source_code'], j['target_code']) if code}
    queued, skipped = [], []
    for code in codes:
        row = by_code.get(code)
        eligible = bool(row and row['media_type'] != 'collection' and code not in active_codes and (
            (payload.action == 'submit' and row['has_magnet'] and row['resource_count'] < 2 and row['stage'] in ('awaiting_transfer','transfer_failed'))
            or (payload.action == 'inspect' and row['stage'] == 'awaiting_file')))
        if not eligible:
            reason = '影片不存在' if not row else ('已有任务排队或执行中' if code in active_codes else '当前状态不适用：' + META[row['stage']]['label'])
            skipped.append({'code': code, 'reason': reason})
            continue
        job_type = 'push_video' if payload.action == 'submit' else 'organize_video'
        job = enqueue_background_job(job_type, {'code': code}, dedupe_key=f'{job_type}:{code}')
        queued.append({'code': code, 'job_id': job['id'], 'duplicate': job['duplicate']})
    return dict(success=True, queued=queued, skipped=skipped, queued_count=len(queued), skipped_count=len(skipped),
                message=f'已排队 {len(queued)} 部，跳过 {len(skipped)} 部；实际执行结果稍后更新')


@router.get('/{code}')
def workbench_detail(code: str):
    with get_db() as conn:
        _connect_functions(conn)
        conn.execute('BEGIN')
        row = conn.execute(_snapshot_cte() + ' SELECT * FROM classified WHERE code=?', (code,)).fetchone()
        if not row:
            raise HTTPException(404, '影片不存在')
        # Detail reuses the established processing dialogs; their local record
        # fields are kept out of the paginated projection and need no RPCs.
        item = {**dict(conn.execute('SELECT * FROM videos WHERE id=?', (row['id'],)).fetchone()),
                **_annotate(row)}
        _decorate_video_actor_names(conn, [item])
        actor_groups = {}
        for source in _video_actor_rows(conn, [row['id']]):
            actor_id = source['id']
            if actor_id not in actor_groups:
                actor_groups[actor_id] = describe_actor(conn, actor_id)
                actor_groups[actor_id]['source_actor_names'] = []
                actor_groups[actor_id]['source_actors'] = []
            actor = actor_groups[actor_id]
            if source['source_actor_name'] not in actor['source_actor_names']:
                actor['source_actor_names'].append(source['source_actor_name'])
                actor['source_actors'].append({
                    'id': source['source_actor_id'], 'name': source['source_actor_name'],
                    'is_subscribed': source['is_subscribed'],
                    'subscription_start_date': source['subscription_start_date'],
                })
        actors = list(actor_groups.values())
        attempts = [dict(r) for r in conn.execute('''SELECT id,status,error_message,dest_folder,staging_folder,created_at,updated_at
            FROM download_tasks WHERE video_code=? ORDER BY id DESC LIMIT 30''', (code,))]
        jobs = _job_rows(conn, code=code)
        active_jobs = _job_rows(conn, code=code, active_only=True)
        item['active_job'] = active_jobs[0] if active_jobs else None
        candidates = [dict(r) for r in conn.execute('SELECT name,state,assigned_code FROM collection_candidates WHERE video_id=? ORDER BY id LIMIT 30', (row['id'],))]
        latest_success = conn.execute(
            "SELECT id FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1",
            (code,),
        ).fetchone()
        latest_task_id = int(latest_success['id']) if latest_success else 0
        ngi_row = conn.execute(
            """SELECT id,task_id,state,job_id,error,prepare_failures,created_at,updated_at
               FROM ngi_publications WHERE video_id=? AND task_id=? LIMIT 1""",
            (row['id'], latest_task_id),
        ).fetchone() if latest_task_id else None
        probe_row = conn.execute(
            """SELECT task_id,last_probed_at,dir_readable,candidate_count,probe_status,
                      probe_error,consecutive_empty,next_probe_at
               FROM staging_probes WHERE video_id=? AND task_id=? LIMIT 1""",
            (row['id'], latest_task_id),
        ).fetchone()
        covered_by_candidates = []
        if not item.get('in_emby') and item.get('mdc_status') != 'duplicate_covered':
            from app.media_rules import magnet_identity
            own_id = magnet_identity(item.get('magnet') or '')
            if own_id:
                for sib in conn.execute(
                    """SELECT code, title, actor_name, cover_url, in_emby, mdc_status, magnet
                       FROM videos
                       WHERE lower(code) != lower(?)
                         AND (in_emby = 1 OR mdc_status = 'success')
                         AND magnet IS NOT NULL AND magnet != ''
                       ORDER BY in_emby DESC, code ASC""",
                    (code,),
                ):
                    if magnet_identity(sib['magnet'] or '') == own_id:
                        covered_by_candidates.append({
                            'code': sib['code'],
                            'title': sib['title'] or '',
                            'actor_name': sib['actor_name'] or '',
                            'cover_url': sib['cover_url'] or '',
                            'in_emby': bool(sib['in_emby']),
                        })
    return dict(
        video=item,
        actors=actors,
        attempts=attempts,
        jobs=jobs,
        candidates=candidates,
        ngi_publication=dict(ngi_row) if ngi_row else None,
        staging_probe=dict(probe_row) if probe_row else None,
        covered_by_candidates=covered_by_candidates,
        history_limit=30,
        snapshot_at=datetime.now().isoformat(timespec='seconds'),
    )
