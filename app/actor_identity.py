"""Explicit actor identity groups while preserving each source tag and its history.

Only this module changes group membership. It never rewrites video attribution,
external profiles, source progress, background jobs, or media files. Callers own
the transaction (write APIs acquire ``BEGIN IMMEDIATE`` before preview checks).
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime


def init_schema(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(actors)")}
    if "canonical_actor_id" not in columns:
        conn.execute(
            "ALTER TABLE actors ADD COLUMN canonical_actor_id INTEGER "
            "REFERENCES actors(id) ON DELETE RESTRICT"
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_actors_canonical ON actors(canonical_actor_id, id)")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS actor_source_aliases (
        name TEXT PRIMARY KEY,
        actor_id INTEGER NOT NULL REFERENCES actors(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_actor_source_aliases_actor
        ON actor_source_aliases(actor_id, name);
    CREATE TRIGGER IF NOT EXISTS actor_source_alias_insert_owner
    BEFORE INSERT ON actor_source_aliases
    BEGIN
        SELECT CASE WHEN EXISTS (SELECT 1 FROM actors
            WHERE name=NEW.name AND id!=NEW.actor_id)
            THEN RAISE(ABORT, 'source name already belongs to another actor') END;
    END;
    CREATE TRIGGER IF NOT EXISTS actor_source_alias_update_owner
    BEFORE UPDATE ON actor_source_aliases
    BEGIN
        SELECT CASE WHEN NEW.actor_id!=OLD.actor_id OR NEW.name!=OLD.name OR EXISTS (SELECT 1 FROM actors
            WHERE name=NEW.name AND id!=NEW.actor_id)
            THEN RAISE(ABORT, 'source alias ownership cannot be reassigned') END;
    END;
    CREATE TRIGGER IF NOT EXISTS actor_source_name_insert_owner
    BEFORE INSERT ON actors
    BEGIN
        SELECT CASE WHEN EXISTS (SELECT 1 FROM actor_source_aliases
            WHERE name=NEW.name AND actor_id!=NEW.id)
            THEN RAISE(ABORT, 'source name already belongs to another actor') END;
    END;
    CREATE TRIGGER IF NOT EXISTS actor_source_name_update_owner
    BEFORE UPDATE OF name ON actors
    BEGIN
        SELECT CASE WHEN EXISTS (SELECT 1 FROM actor_source_aliases
            WHERE name=NEW.name AND actor_id!=NEW.id)
            THEN RAISE(ABORT, 'source name already belongs to another actor') END;
    END;
    CREATE TRIGGER IF NOT EXISTS actor_source_name_remember
    AFTER UPDATE OF name ON actors WHEN NEW.name!=OLD.name
    BEGIN
        INSERT OR IGNORE INTO actor_source_aliases(name,actor_id,created_at)
            VALUES(OLD.name,NEW.id,CURRENT_TIMESTAMP);
    END;
    CREATE TABLE IF NOT EXISTS actor_identity_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL CHECK(event_type IN ('merge', 'detach')),
        source_actor_id INTEGER NOT NULL,
        target_actor_id INTEGER,
        source_root_id INTEGER NOT NULL,
        target_root_id INTEGER,
        review_revision TEXT NOT NULL,
        before_json TEXT NOT NULL,
        after_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_actor_identity_events_source
        ON actor_identity_events(source_actor_id, id DESC);
    CREATE TRIGGER IF NOT EXISTS actor_identity_insert_flat
    BEFORE INSERT ON actors WHEN NEW.canonical_actor_id IS NOT NULL
    BEGIN
        SELECT CASE WHEN NEW.canonical_actor_id = NEW.id
            OR NOT EXISTS (SELECT 1 FROM actors WHERE id = NEW.canonical_actor_id
                           AND canonical_actor_id IS NULL)
            THEN RAISE(ABORT, 'actor identity must point to a different root') END;
    END;
    CREATE TRIGGER IF NOT EXISTS actor_identity_update_flat
    BEFORE UPDATE OF canonical_actor_id ON actors WHEN NEW.canonical_actor_id IS NOT NULL
    BEGIN
        SELECT CASE WHEN NEW.canonical_actor_id = NEW.id
            OR NOT EXISTS (SELECT 1 FROM actors WHERE id = NEW.canonical_actor_id
                           AND canonical_actor_id IS NULL)
            OR EXISTS (SELECT 1 FROM actors WHERE canonical_actor_id = NEW.id)
            THEN RAISE(ABORT, 'actor identity must remain a flat group') END;
    END;
    """)


def root_id_sql(alias: str = "a") -> str:
    """Root-id expression for a trusted SQL table alias, never user input."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
        raise ValueError("无效的 SQL 表别名")
    return f"COALESCE({alias}.canonical_actor_id,{alias}.id)"


def source_name_matches_sql(video_alias: str = "v", source_alias: str = "a") -> str:
    """Match unchanged source attribution through a tag's current or former name."""
    for alias in (video_alias, source_alias):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
            raise ValueError("无效的 SQL 表别名")
    return (f"({video_alias}.actor_name={source_alias}.name OR EXISTS "
            f"(SELECT 1 FROM actor_source_aliases historical_source_name "
            f"WHERE historical_source_name.actor_id={source_alias}.id "
            f"AND historical_source_name.name={video_alias}.actor_name))")


def _actor(conn: sqlite3.Connection, actor_id=None, name=None) -> dict:
    if actor_id is not None:
        row = conn.execute("SELECT * FROM actors WHERE id = ?", (actor_id,)).fetchone()
    elif name is not None and str(name).strip():
        row = conn.execute("SELECT * FROM actors WHERE name = ?", (str(name).strip(),)).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT a.* FROM actor_source_aliases previous JOIN actors a ON a.id=previous.actor_id "
                "WHERE previous.name=?", (str(name).strip(),),
            ).fetchone()
    else:
        raise ValueError("请选择演员")
    if row is None:
        raise LookupError("演员不存在")
    return dict(row)


def resolve_source_actor(conn: sqlite3.Connection, actor_id=None, name=None) -> dict:
    """Resolve a source tag without crossing its manually confirmed identity group."""
    return _actor(conn, actor_id, name)


def source_actor_names(conn: sqlite3.Connection, actor_id: int) -> list[str]:
    source = _actor(conn, actor_id)
    previous = conn.execute(
        "SELECT name FROM actor_source_aliases WHERE actor_id=? AND name!=? ORDER BY name",
        (source["id"], source["name"]),
    ).fetchall()
    return [source["name"], *[row[0] for row in previous]]


def remember_source_name(conn: sqlite3.Connection, actor_id: int, name: str) -> None:
    """Reserve a historical source name for its exact original tag, never a root."""
    source = _actor(conn, actor_id)
    name = str(name or "").strip()
    if not name:
        raise ValueError("来源名称不能为空")
    current = conn.execute("SELECT id FROM actors WHERE name=?", (name,)).fetchone()
    previous = conn.execute("SELECT actor_id FROM actor_source_aliases WHERE name=?", (name,)).fetchone()
    if ((current and current[0] != source["id"]) or
            (previous and previous[0] != source["id"])):
        raise ValueError("来源名称已属于其他演员，不能自动关联")
    conn.execute("INSERT OR IGNORE INTO actor_source_aliases(name,actor_id,created_at) VALUES(?,?,?)",
                 (name, source["id"], datetime.now().isoformat()))


def resolve_actor(conn: sqlite3.Connection, actor_id=None, name=None) -> dict:
    actor = _actor(conn, actor_id, name)
    if actor.get("canonical_actor_id") is None:
        return actor
    root = _actor(conn, actor["canonical_actor_id"])
    if root.get("canonical_actor_id") is not None:
        raise ValueError("演员身份关联异常，请重新核对")
    return root


def group_members(conn: sqlite3.Connection, actor_id: int) -> list[dict]:
    root = resolve_actor(conn, actor_id)
    rows = conn.execute(
        "SELECT * FROM actors WHERE id = ? OR canonical_actor_id = ? "
        "ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, id",
        (root["id"], root["id"], root["id"]),
    ).fetchall()
    return [dict(row) for row in rows]


def _member_video_ids(conn: sqlite3.Connection, members: list[dict]) -> list[int]:
    ids = [member["id"] for member in members]
    names = list(dict.fromkeys(name for member in members
                              for name in source_actor_names(conn, member["id"])))
    marks = ",".join("?" for _ in ids)
    name_marks = ",".join("?" for _ in names)
    rows = conn.execute(
        f"SELECT v.id FROM videos v WHERE v.actor_name IN ({name_marks}) "
        f"UNION SELECT va.video_id AS id FROM video_actors va "
        f"WHERE va.actor_id IN ({marks}) ORDER BY id",
        (*names, *ids),
    ).fetchall()
    return [row[0] for row in rows]


def group_video_ids(conn: sqlite3.Connection, actor_id: int) -> list[int]:
    return _member_video_ids(conn, group_members(conn, actor_id))


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _profile_urls(conn: sqlite3.Connection, members: list[dict]) -> list[dict]:
    profiles = []
    for member in members:
        row = conn.execute(
            "SELECT source_url FROM actor_external_profiles WHERE actor_id = ?",
            (member["id"],),
        ).fetchone()
        profiles.append({"actor_id": member["id"], "name": member["name"],
                         "xchina_url": (member.get("xchina_url") or "").strip(),
                         "profile_source_url": (row[0] or "").strip() if row else ""})
    return profiles


def _revision(conn: sqlite3.Connection, members: list[dict], video_ids: list[int]) -> str:
    # Sync timestamps and pagination progress are intentionally absent. A scan
    # completing while this dialog is open does not invalidate an unchanged plan.
    keys = ("id", "name", "canonical_actor_id", "tag_url", "video_count",
            "is_subscribed", "subscription_start_date", "xchina_url", "xchina_aliases")
    return _digest({"sources": [{**{key: row.get(key) for key in keys},
                                "source_aliases": source_actor_names(conn, row["id"])[1:]}
                               for row in members],
                    "video_ids": video_ids, "external_profiles": _profile_urls(conn, members)})


def _source_job_status(conn: sqlite3.Connection, actor_id: int) -> dict:
    """Latest durable status for this exact source, including jobs queued before a rename."""
    names = source_actor_names(conn, actor_id)
    marks = ",".join("?" for _ in names)
    history = conn.execute(
        f"SELECT status,result FROM background_jobs WHERE dedupe_key IN ({marks}) ORDER BY id DESC LIMIT 1",
        [f"backfill_actor:{name}" for name in names],
    ).fetchone()
    reconcile = conn.execute(
        f"SELECT status FROM background_jobs WHERE dedupe_key IN ({marks}) ORDER BY id DESC LIMIT 1",
        [f"reconcile_actor:{name}" for name in names],
    ).fetchone()
    return {"history_status": history["status"] if history else None,
            "history_result": history["result"] if history else None,
            "reconcile_status": reconcile["status"] if reconcile else None}


def describe_actor(conn: sqlite3.Connection, actor_id: int) -> dict:
    members = group_members(conn, actor_id)
    root = members[0]
    videos = _member_video_ids(conn, members)
    source_keys = ("id", "name", "tag_url", "video_count", "is_subscribed",
                   "subscription_start_date", "last_synced_at", "last_reconciled_at",
                   "history_complete", "history_next_page", "history_pages_scanned",
                   "history_last_page", "history_listed_count", "xchina_url")
    aliases = list(dict.fromkeys(name for member in members
                                for name in source_actor_names(conn, member["id"])
                                if name != root["name"]))
    return {**root, "canonical_actor_id": root["id"],
            "aliases": aliases,
            "identity_sources": [{**{key: member.get(key) for key in source_keys},
                                  "source_aliases": source_actor_names(conn, member["id"])[1:],
                                  **_source_job_status(conn, member["id"])}
                                 for member in members],
            "source_count": len(members), "local_video_count": len(videos),
            "identity_revision": _revision(conn, members, videos)}


def _subscription_union(members: list[dict]) -> dict:
    subscribed = [member for member in members if member.get("is_subscribed")]
    starts = [(member.get("subscription_start_date") or "").strip() for member in subscribed]
    start = None
    if subscribed:
        start = "all" if any(value in ("", "all") for value in starts) else min(starts)
    return {"is_subscribed": int(bool(subscribed)), "subscription_start_date": start,
            "source_names": [member["name"] for member in subscribed]}


def identity_preview(conn: sqlite3.Connection, source_id: int, target_id: int) -> dict:
    source = describe_actor(conn, source_id)
    target = describe_actor(conn, target_id)
    if source["id"] == target["id"]:
        raise ValueError("两个名字已经属于同一演员")
    source_members = group_members(conn, source_id)
    target_members = group_members(conn, target_id)
    source_videos = set(_member_video_ids(conn, source_members))
    target_videos = set(_member_video_ids(conn, target_members))
    profiles = _profile_urls(conn, [*target_members, *source_members])
    urls = {entry[key].rstrip("/") for entry in profiles
            for key in ("xchina_url", "profile_source_url") if entry[key]}
    conflicts = profiles if len(urls) > 1 else []
    works = {"source_total": len(source_videos), "target_total": len(target_videos),
             "overlap_count": len(source_videos & target_videos),
             "merged_total": len(source_videos | target_videos)}
    return {"source": source, "target": target, "source_actor": source, "target_actor": target,
            "source_sources": source["identity_sources"], "target_sources": target["identity_sources"],
            "canonical_actor_id": target["id"], "canonical_name": target["name"],
            "local_works": works, "source_video_count": works["source_total"],
            "target_video_count": works["target_total"], "overlap_video_count": works["overlap_count"],
            "merged_video_count": works["merged_total"],
            "subscription": _subscription_union([*target_members, *source_members]),
            "external_profile_conflicts": conflicts, "external_profile_conflict": bool(conflicts),
            "review_revision": _digest({"source": source["identity_revision"],
                                         "target": target["identity_revision"],
                                         "target_root_id": target["id"]})}


@contextmanager
def _atomic(conn: sqlite3.Connection):
    if not conn.in_transaction:
        conn.execute("BEGIN")
    conn.execute("SAVEPOINT actor_identity_mutation")
    try:
        yield
        conn.execute("RELEASE SAVEPOINT actor_identity_mutation")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT actor_identity_mutation")
        conn.execute("RELEASE SAVEPOINT actor_identity_mutation")
        raise


def _record_event(conn, event_type, source_id, target_id, source_root_id,
                  target_root_id, review_revision, before, after) -> int:
    result = conn.execute(
        "INSERT INTO actor_identity_events(event_type,source_actor_id,target_actor_id,"
        "source_root_id,target_root_id,review_revision,before_json,after_json,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (event_type, source_id, target_id, source_root_id, target_root_id, review_revision,
         json.dumps(before, ensure_ascii=False, sort_keys=True),
         json.dumps(after, ensure_ascii=False, sort_keys=True), datetime.now().isoformat()),
    )
    return result.lastrowid


def merge_identity(conn: sqlite3.Connection, source_id: int, target_id: int,
                   review_revision: str) -> dict:
    with _atomic(conn):
        before = identity_preview(conn, source_id, target_id)
        if not review_revision or review_revision != before["review_revision"]:
            raise ValueError("演员资料已变化，请重新预览后确认")
        source_root = before["source"]["id"]
        target_root = before["target"]["id"]
        members = group_members(conn, source_id)
        # Move aliases first so the source root never points through another alias.
        for member in [*members[1:], members[0]]:
            conn.execute("UPDATE actors SET canonical_actor_id=? WHERE id=?", (target_root, member["id"]))
        policy = before["subscription"]
        conn.execute(
            "UPDATE actors SET is_subscribed=?,subscription_start_date=? "
            "WHERE id=? OR canonical_actor_id=?",
            (policy["is_subscribed"], policy["subscription_start_date"], target_root, target_root),
        )
        after = describe_actor(conn, target_root)
        event_id = _record_event(conn, "merge", source_id, target_id, source_root, target_root,
                                 review_revision, before, after)
        return {**after, "identity_event_id": event_id}


def detach_identity(conn: sqlite3.Connection, source_id: int, review_revision: str) -> dict:
    with _atomic(conn):
        member = _actor(conn, source_id)
        if member.get("canonical_actor_id") is None:
            raise ValueError("主名称不能解除关联，请选择需要分离的别名")
        before = describe_actor(conn, source_id)
        if not review_revision or review_revision != before["identity_revision"]:
            raise ValueError("演员资料已变化，请刷新后重试")
        conn.execute("UPDATE actors SET canonical_actor_id=NULL WHERE id=?", (source_id,))
        after = describe_actor(conn, source_id)
        event_id = _record_event(conn, "detach", source_id, None, before["id"], None,
                                 review_revision, before, after)
        return {**after, "identity_event_id": event_id}
