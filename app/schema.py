"""Standalone SQLite DDL helpers and one-time data migrations.

This module sits below ``app.database`` and imports only standard library
modules plus pure leaf helpers (``app.clock``, ``app.media_classification``,
``app.media_rules``). Keeping table creation and data backfills here eliminates
``database -> domain`` circular imports while keeping existing ``init_schema``
entry points on domain modules working as thin delegations.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import html
import json
import logging
import re

from app.clock import now_iso
from app.media_classification import classify_media_title
from app.media_rules import magnet_identity


def init_source_review_schema(conn) -> None:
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
    columns = {row[1] for row in conn.execute("PRAGMA table_info(source_page_checks)")}
    if "review_generation" not in columns:
        conn.execute("ALTER TABLE source_page_checks ADD COLUMN review_generation INTEGER NOT NULL DEFAULT 1")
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


def init_supplement_publication_schema(conn) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS supplement_publications (
        id TEXT PRIMARY KEY,
        video_id INTEGER NOT NULL REFERENCES videos(id),
        batch_id INTEGER NOT NULL REFERENCES supplement_batches(id),
        request_key TEXT NOT NULL UNIQUE,
        revision TEXT NOT NULL,
        kind TEXT NOT NULL,
        layout TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'draft',
        manifest TEXT NOT NULL,
        journal TEXT NOT NULL DEFAULT '{}',
        job_id INTEGER,
        error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_supplement_publication_video ON supplement_publications(video_id,created_at);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_supplement_publication_active ON supplement_publications(video_id)
      WHERE state IN ('queued','publishing','needs_review');
    """)


def init_ngi_schema(conn) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS ngi_publications (
      id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL,
      task_id INTEGER NOT NULL, code TEXT NOT NULL,
      source TEXT NOT NULL UNIQUE, size INTEGER NOT NULL,
      snapshot TEXT NOT NULL, state TEXT NOT NULL,
      prepared TEXT, job_id TEXT UNIQUE, job TEXT,
      evidence TEXT, error TEXT NOT NULL DEFAULT '', prepare_failures INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      UNIQUE(video_id, task_id)
    );
    """)
    if "prepare_failures" not in {r[1] for r in conn.execute("PRAGMA table_info(ngi_publications)")}:
        conn.execute("ALTER TABLE ngi_publications ADD COLUMN prepare_failures INTEGER NOT NULL DEFAULT 0")


def _redact_notification_text(value: str, limit: int) -> str:
    value = str(value or "")
    value = re.sub(r"https?://[^\s<>]+", "[链接已省略]", value)
    value = re.sub(r"(?i)(authorization|api[_-]?key|token|password|secret)\s*[:=]\s*[^\s,;]+", r"\1=[已隐藏]", value)
    return value[:limit]


def _seed_notification_row(
    conn,
    title: str,
    content: str,
    *,
    event_type: str = "info",
    code: str = "",
    job_id=None,
    dedupe_key=None,
    created_at=None,
) -> None:
    level = (
        "error" if event_type in {"error", "mdc_failed", "mdc_metadata_conflict", "job_failed", "delivery_failed"}
        else "warning" if event_type in {"warning", "mdc_fallback", "collection_review", "resource_update", "source_error", "job_review"}
        else "success" if event_type in {"success", "download_push", "mdc_success", "clean_organize", "collection_archive", "emby_imported"}
        else "info"
    )
    try:
        conn.execute(
            """INSERT INTO app_notifications
               (event_type,level,title,content,video_code,job_id,dedupe_key,created_at)
               VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO NOTHING""",
            (
                str(event_type)[:80],
                level,
                _redact_notification_text(title, 300),
                _redact_notification_text(content, 6000),
                str(code or "")[:100],
                job_id if type(job_id) is int and job_id > 0 else None,
                dedupe_key,
                created_at or now_iso(),
            ),
        )
    except Exception:
        logging.getLogger(__name__).warning("站内消息初始化种子写入失败；原表结构保留")


def _seed_pending_notifications(conn) -> None:
    """Show current outstanding work once on upgrade; do not invent old pushes."""
    for row in conn.execute(
        """SELECT v.code,s.* FROM source_page_checks s JOIN videos v ON v.id=s.video_id
           WHERE s.new_link_count>0 OR s.state IN ('missing','magnet_conflict','redirect','redirect_conflict')"""
    ).fetchall():
        content = row["note"]
        if row["new_link_count"]:
            content += f"；有 {row['new_link_count']} 条新增源链待核查"
        _seed_notification_row(
            conn,
            f"当前资源待核查：[{row['code']}]",
            "启用站内通知时仍待处理。" + content,
            event_type="resource_update",
            code=row["code"],
            dedupe_key="initial-source:" + str(row["video_id"]),
            created_at=row["last_checked_at"],
        )
    for row in conn.execute(
        """SELECT v.code,b.id,COUNT(*) AS count,b.updated_at FROM supplement_batches b
           JOIN videos v ON v.id=b.video_id JOIN supplement_members m ON m.batch_id=b.id
           WHERE b.state='review' GROUP BY b.id"""
    ).fetchall():
        _seed_notification_row(
            conn,
            f"补充资源待确认：[{row['code']}]",
            f"启用站内通知时，有 {row['count']} 条补充资源尚待内容确认。",
            event_type="collection_review",
            code=row["code"],
            dedupe_key="initial-supplement:" + str(row["id"]),
            created_at=row["updated_at"],
        )
    for row in conn.execute(
        """SELECT * FROM background_jobs WHERE status='failed' AND finished_at>=?
           ORDER BY id DESC LIMIT 20""",
        ((datetime.now() - timedelta(days=1)).isoformat(),),
    ).fetchall():
        _seed_notification_row(
            conn,
            f"后台任务失败：#{row['id']}",
            "启用站内通知时，最近一天仍有失败任务，请核查任务记录。",
            event_type="job_failed",
            job_id=row["id"],
            dedupe_key="initial-job:" + str(row["id"]),
            created_at=row["finished_at"],
        )


def init_notification_schema(conn) -> None:
    existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_notifications'").fetchone()
    conn.execute("""CREATE TABLE IF NOT EXISTS app_notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL, level TEXT NOT NULL, title TEXT NOT NULL,
        content TEXT NOT NULL, video_code TEXT NOT NULL DEFAULT '', job_id INTEGER,
        dedupe_key TEXT UNIQUE, created_at TEXT NOT NULL, read_at TEXT, deleted_at TEXT
    )""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(app_notifications)")}
    if "deleted_at" not in columns:
        conn.execute("ALTER TABLE app_notifications ADD COLUMN deleted_at TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notifications_unread ON app_notifications(read_at,id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notifications_visible ON app_notifications(deleted_at,read_at,id DESC)")
    conn.execute("""CREATE TABLE IF NOT EXISTS notification_deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        notification_id INTEGER NOT NULL REFERENCES app_notifications(id) ON DELETE CASCADE,
        channel TEXT NOT NULL,
        event_type TEXT NOT NULL,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        cover_url TEXT NOT NULL DEFAULT '',
        extra_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending',
        attempt INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        next_retry_at TEXT NOT NULL,
        last_error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        sent_at TEXT,
        UNIQUE(notification_id, channel)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notification_deliveries_due ON notification_deliveries(status,next_retry_at,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notification_deliveries_nid ON notification_deliveries(notification_id)")
    if not existing:
        _seed_pending_notifications(conn)


def backfill_retained_candidates(conn) -> None:
    """Populate ``retained_resource_candidates`` from legacy replacement snapshots once."""
    fields = (
        "video_code", "candidate_path", "name", "size", "state", "part_number",
        "assigned_code", "note", "first_seen_at", "last_seen_at", "updated_at",
    )
    sql = (
        "INSERT OR IGNORE INTO retained_resource_candidates (resource_id,"
        + ",".join(fields)
        + ") VALUES ("
        + ",".join("?" for _ in range(len(fields) + 1))
        + ")"
    )
    for audit in conn.execute("SELECT id, old_snapshot FROM video_resource_replacements").fetchall():
        snapshot = json.loads(audit["old_snapshot"])
        for row in snapshot.get("candidates") or []:
            conn.execute(sql, [audit["id"], *(row[key] for key in fields)])


def backfill_video_relations(conn) -> None:
    """Idempotently backfill ``video_actors``, ``studios``, and ``video_studios``."""
    migration_now = now_iso()
    conn.execute("""
    INSERT OR IGNORE INTO studios(
        name, source_video_count, created_at, updated_at
    )
    SELECT DISTINCT TRIM(category), 0, ?, ?
    FROM videos
    WHERE category IS NOT NULL AND TRIM(category) != ''
    """, (migration_now, migration_now))
    conn.execute("""
    INSERT OR IGNORE INTO video_actors(video_id, actor_id, is_primary)
    SELECT v.id, a.id, 1
    FROM videos v
    JOIN actors a ON a.name = v.actor_name
    WHERE v.actor_name IS NOT NULL AND TRIM(v.actor_name) != ''
    """)
    conn.execute("""
    INSERT OR IGNORE INTO video_actors(video_id, actor_id, is_primary)
    SELECT v.id, previous.actor_id, 1
    FROM videos v JOIN actor_source_aliases previous ON previous.name=v.actor_name
    WHERE v.actor_name IS NOT NULL AND TRIM(v.actor_name) != ''
    """)
    conn.execute("""
    INSERT OR IGNORE INTO video_studios(video_id, studio_id, is_primary)
    SELECT v.id, s.id, 1
    FROM videos v
    JOIN studios s ON s.name = TRIM(v.category)
    WHERE v.category IS NOT NULL AND TRIM(v.category) != ''
    """)


def backfill_video_classifications(conn) -> None:
    """Upgrade legacy collection titles and HTML-encoded magnets once."""
    for video in conn.execute(
        "SELECT id, title, magnet, media_type, collection_count, resource_staging_folder FROM videos"
    ).fetchall():
        media_type, collection_count = classify_media_title(video["title"])
        decoded_magnet = html.unescape(video["magnet"] or "") or None
        changes = []
        params = []
        if not video["resource_staging_folder"] and media_type == "collection" and (
            video["media_type"] != "collection"
            or video["collection_count"] != collection_count
        ):
            changes.extend(("media_type = 'collection'", "collection_count = ?"))
            params.append(collection_count)
        if decoded_magnet != video["magnet"]:
            changes.append("magnet = ?")
            params.append(decoded_magnet)
        if changes:
            params.append(video["id"])
            conn.execute(
                f"UPDATE videos SET {', '.join(changes)} WHERE id = ?",
                params,
            )


def backfill_source_links(conn) -> None:
    """Backfill compatibility ``video_source_links`` rows from ``videos.magnet`` once."""
    now = now_iso()
    rows = conn.execute(
        "SELECT id, magnet FROM videos WHERE COALESCE(magnet,'')!='' "
        "AND NOT EXISTS (SELECT 1 FROM video_source_links l WHERE l.video_id=videos.id)"
    ).fetchall()
    for video in rows:
        magnet = str(video["magnet"] or "").strip()
        identity = magnet_identity(magnet)
        if not identity:
            continue
        conn.execute(
            """INSERT INTO video_source_links
               (video_id, identity, magnet, label, position, first_seen_at, last_seen_at)
               VALUES (?, ?, ?, '', 1, ?, ?)
               ON CONFLICT(video_id, identity) DO NOTHING""",
            (video["id"], identity, magnet, now, now),
        )


def cleanup_retired_settings(conn) -> None:
    """Remove retired SSH/dry-run setting keys from upgraded databases."""
    conn.execute(
        "DELETE FROM system_settings WHERE key IN ("
        "'mdcng_ssh_host', 'mdcng_ssh_port', 'mdcng_ssh_user', 'mdcng_ssh_password', "
        "'mdcng_ssh_key', 'mdcng_bridge_mode', 'mdcng_container_name', "
        "'mdcng_path_map_from', 'mdcng_path_map_to', 'cd2_dry_run')"
    )


# Ordered one-time data migrations tracked in ``schema_migrations``.
# Entries with ``requires_videos=True`` wait until ``videos`` has at least one
# row so brand-new empty DBs (and legacy-upgrade unit tests that insert rows
# after initial ``init_db()``) run the backfill once when data is present,
# while populated production DBs never repeat full-table scans on reboot.
SCHEMA_MIGRATIONS = (
    (1, "backfill_video_relations", backfill_video_relations, True),
    (2, "backfill_video_classifications", backfill_video_classifications, True),
    (3, "backfill_source_links", backfill_source_links, True),
    (4, "cleanup_retired_settings", cleanup_retired_settings, False),
)


def apply_schema_migrations(conn) -> list[int]:
    """Ensure ``schema_migrations`` exists and apply any pending migrations once."""
    conn.execute("""
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL
    );
    """)
    applied = {
        int(row[0])
        for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    has_videos = None
    newly_applied: list[int] = []
    for version, name, fn, requires_videos in SCHEMA_MIGRATIONS:
        if version in applied:
            continue
        if requires_videos:
            if has_videos is None:
                has_videos = conn.execute("SELECT 1 FROM videos LIMIT 1").fetchone() is not None
            if not has_videos:
                continue
        fn(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (version, name, now_iso()),
        )
        newly_applied.append(version)
    return newly_applied
