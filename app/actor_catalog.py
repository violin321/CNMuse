"""Page-scoped directory summaries; primary names and co-star links are a union."""
from __future__ import annotations

from app.actor_identity import root_id_sql


def decorate_actor_catalog(conn, actors: list[dict]) -> list[dict]:
    """Decorate only the selected page, never every actor before sorting/limiting.

    UNION deduplicates legacy ownership, explicit relations, and aliases of the
    same person. Shared movies still count once for each different actor.
    """
    if not actors:
        return actors
    ids = list(dict.fromkeys(actor['id'] for actor in actors))
    slots = ','.join('?' for _ in ids)
    selected = f'''selected AS (
        SELECT a.id AS actor_id, {root_id_sql('a')} AS root_id
        FROM actors a WHERE a.id IN ({slots})
    ), members AS (
        SELECT s.actor_id, a.id, a.name FROM selected s
        JOIN actors a ON a.id = s.root_id
        UNION ALL
        SELECT s.actor_id, a.id, a.name FROM selected s
        JOIN actors a ON a.canonical_actor_id = s.root_id
    )'''
    source_names = '''names AS (
        SELECT a.actor_id,a.id,a.name FROM members a UNION
        SELECT a.actor_id,a.id,h.name FROM members a JOIN actor_source_aliases h ON h.actor_id=a.id
    )'''
    rows = conn.execute(f'''WITH {selected}, {source_names}, owned AS (
        SELECT a.actor_id, v.id AS video_id
        FROM names a CROSS JOIN videos v INDEXED BY idx_videos_actor
        WHERE v.actor_name = a.name
        UNION
        SELECT a.actor_id, va.video_id FROM members a
        CROSS JOIN video_actors va INDEXED BY idx_video_actors_actor WHERE va.actor_id = a.id
    ), totals AS (
        SELECT o.actor_id, COUNT(*) AS library_video_count,
            SUM(CASE WHEN v.download_status = 'success' THEN 1 ELSE 0 END) AS submitted_video_count,
            SUM(CASE WHEN v.in_emby = 1 THEN 1 ELSE 0 END) AS emby_video_count
        FROM owned o JOIN videos v ON v.id = o.video_id GROUP BY o.actor_id
    ), covers AS (
        SELECT o.actor_id, v.cover_url,
            ROW_NUMBER() OVER (PARTITION BY o.actor_id ORDER BY datetime(v.publish_time) DESC, v.id DESC) AS position
        FROM owned o JOIN videos v ON v.id = o.video_id
        WHERE v.cover_url IS NOT NULL AND v.cover_url != ''
    ), latest AS (
        SELECT o.actor_id, v.id AS latest_video_id, v.code AS latest_video_code,
            v.title AS latest_video_title, v.detail_url AS latest_video_url,
            CASE WHEN datetime(v.publish_time) IS NOT NULL THEN v.publish_time END AS latest_video_publish_time,
            ROW_NUMBER() OVER (PARTITION BY o.actor_id
                ORDER BY datetime(v.publish_time) DESC, v.id DESC) AS position
        FROM owned o JOIN videos v ON v.id = o.video_id
    )
    SELECT t.*, c.cover_url, l.latest_video_id, l.latest_video_code,
        l.latest_video_title, l.latest_video_url, l.latest_video_publish_time
    FROM totals t
    LEFT JOIN covers c ON c.actor_id = t.actor_id AND c.position = 1
    LEFT JOIN latest l ON l.actor_id = t.actor_id AND l.position = 1''', ids).fetchall()
    summaries = {row['actor_id']: dict(row) for row in rows}
    # Pick the latest job for each tiny page-local source name with the dedupe
    # index before comparing ids. This avoids scanning all historical jobs or
    # all actor rows once for every selected actor and status field.
    histories = {row['id']: dict(row) for row in conn.execute(f'''WITH {selected}, {source_names}, job_ids AS (
        SELECT s.actor_id,
            (SELECT MAX((SELECT j.id FROM background_jobs j
                WHERE j.dedupe_key='backfill_actor:' || a.name ORDER BY j.id DESC LIMIT 1))
             FROM names a WHERE a.actor_id=s.actor_id) AS history_id,
            (SELECT MAX((SELECT j.id FROM background_jobs j
                WHERE j.dedupe_key='reconcile_actor:' || a.name ORDER BY j.id DESC LIMIT 1))
             FROM names a WHERE a.actor_id=s.actor_id) AS reconcile_id
        FROM selected s
    ) SELECT s.actor_id AS id,h.status AS history_status,h.result AS history_result,
        r.status AS reconcile_status FROM job_ids s
        LEFT JOIN background_jobs h ON h.id=s.history_id
        LEFT JOIN background_jobs r ON r.id=s.reconcile_id''', ids)}
    for actor in actors:
        summary = summaries.get(actor['id'], {})
        for key in ('library_video_count', 'submitted_video_count', 'emby_video_count'):
            actor[key] = int(summary.get(key) or 0)
        actor['cover_url'] = summary.get('cover_url')
        # The tags-page teaser can lag behind a completed work sync. Use the
        # newest owned work, including co-star links and works without a cover.
        # Keep the source teaser only for actors with no locally indexed works.
        if summary.get('latest_video_id') is not None:
            for key in ('latest_video_id', 'latest_video_code', 'latest_video_title',
                        'latest_video_url', 'latest_video_publish_time'):
                actor[key] = summary[key]
        else:
            actor['latest_video_id'] = None
            actor['latest_video_code'] = None
            actor['latest_video_publish_time'] = None
        for key in ('history_status', 'history_result', 'reconcile_status'):
            actor[key] = histories.get(actor['id'], {}).get(key)
    return actors


def recent_subscribed_videos(conn, limit: int = 3) -> list[dict]:
    """Recent *works*, not recently synced actors; shared works appear once.

    Followed actors are the discovery scope, not the transfer date window.
    This feed is independent of download/Emby state and never changes a queue.
    """
    rows = conn.execute(f'''WITH followed AS (
        SELECT DISTINCT root.id, root.name FROM actors source
        JOIN actors root ON root.id = {root_id_sql('source')}
        WHERE source.is_subscribed = 1
    ), members AS (
        SELECT source.id, source.name AS source_name, root.name
        FROM followed root JOIN actors source ON {root_id_sql('source')} = root.id
    ), source_names AS (
        SELECT a.id,a.source_name,a.name FROM members a UNION
        SELECT a.id,h.name,a.name FROM members a JOIN actor_source_aliases h ON h.actor_id=a.id
    ), owned AS (
        SELECT v.id AS video_id, a.name FROM source_names a
        JOIN videos v ON v.actor_name = a.source_name
        UNION
        SELECT va.video_id, a.name FROM members a
        JOIN video_actors va ON va.actor_id = a.id
    ), summaries AS (
        SELECT video_id, GROUP_CONCAT(name, ' · ') AS followed_actor_names
        FROM owned GROUP BY video_id
    )
    SELECT v.id, v.code, v.title, v.cover_url, v.detail_url,
        CASE WHEN datetime(v.publish_time) IS NOT NULL THEN v.publish_time END AS publish_time,
        s.followed_actor_names
    FROM summaries s JOIN videos v ON v.id = s.video_id
    ORDER BY datetime(v.publish_time) DESC, v.id DESC LIMIT ?''', (limit,)).fetchall()
    return [dict(row) for row in rows]
