import sqlite3
from contextlib import contextmanager, nullcontext
import os
import json
import html
from app.media_classification import classify_media_title
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Iterable
from urllib.parse import quote

DATA_DIR = os.getenv("DATA_DIR", os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data")))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "madou_crawler.db")

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    with get_db() as conn:
        cursor = conn.cursor()
        
        # 演员标签表
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS actors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            tag_url TEXT NOT NULL,
            video_count INTEGER DEFAULT 0,
            latest_video_title TEXT,
            latest_video_url TEXT,
            is_subscribed INTEGER DEFAULT 0,
            last_synced_at TEXT,
            last_reconciled_at TEXT,
            wordpress_tag_id INTEGER,
            tag_slug TEXT,
            is_featured INTEGER NOT NULL DEFAULT 0,
            last_seen_at TEXT,
            discovered_at TEXT,
            xchina_url TEXT,
            xchina_aliases TEXT NOT NULL DEFAULT '[]',
            created_at TEXT,
            updated_at TEXT
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_actors_sub ON actors(is_subscribed);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_actors_name ON actors(name);")

        # xChina is an auxiliary inventory, never a second writer to videos/subscriptions.
        cursor.executescript("""
        CREATE TABLE IF NOT EXISTS actor_external_profiles (
            actor_id INTEGER PRIMARY KEY REFERENCES actors(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL, profile_json TEXT NOT NULL DEFAULT '{}',
            avatar_file TEXT, avatar_selected INTEGER NOT NULL DEFAULT 0,
            avatar_auto_select INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT, error TEXT, job_id INTEGER
        );
        CREATE TABLE IF NOT EXISTS actor_external_scans (
            id TEXT PRIMARY KEY, actor_id INTEGER NOT NULL REFERENCES actors(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
            pages_scanned INTEGER NOT NULL DEFAULT 0, total_pages INTEGER,
            job_id INTEGER, error TEXT, created_at TEXT NOT NULL, finished_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_external_scans_actor ON actor_external_scans(actor_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS actor_external_pages (
            scan_id TEXT NOT NULL REFERENCES actor_external_scans(id) ON DELETE CASCADE,
            page INTEGER NOT NULL, fingerprint TEXT NOT NULL,
            PRIMARY KEY(scan_id, page), UNIQUE(scan_id, fingerprint)
        );
        CREATE TABLE IF NOT EXISTS actor_external_works (
            scan_id TEXT NOT NULL REFERENCES actor_external_scans(id) ON DELETE CASCADE,
            url TEXT NOT NULL, title TEXT NOT NULL, code TEXT,
            PRIMARY KEY(scan_id, url)
        );
        """)

        profile_columns = {row[1] for row in cursor.execute("PRAGMA table_info(actor_external_profiles)")}
        if "avatar_auto_select" not in profile_columns:
            cursor.execute("ALTER TABLE actor_external_profiles ADD COLUMN avatar_auto_select INTEGER NOT NULL DEFAULT 0")

        # WordPress 分类目录对应作品厂牌。与演员标签分开保存：演员回答
        # “谁出演”，厂牌回答“谁出品”，两者只通过作品发生关系。
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS studios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            slug TEXT,
            source_url TEXT,
            wordpress_category_id INTEGER,
            wordpress_parent_id INTEGER NOT NULL DEFAULT 0,
            source_video_count INTEGER NOT NULL DEFAULT 0,
            last_seen_at TEXT,
            discovered_at TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        """)
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_studios_wordpress_category_id "
            "ON studios(wordpress_category_id) WHERE wordpress_category_id IS NOT NULL"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_studios_count ON studios(source_video_count DESC, name);")

        # 视频作品表
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            detail_url TEXT UNIQUE NOT NULL,
            actor_name TEXT,
            cover_url TEXT,
            publish_time TEXT,
            category TEXT,
            magnet TEXT,
            source TEXT DEFAULT 'madouqu',
            byte_muse_data TEXT,
            media_type TEXT NOT NULL DEFAULT 'movie',
            collection_count INTEGER,
            download_status TEXT DEFAULT 'pending',
            created_at TEXT,
            updated_at TEXT
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_code ON videos(code);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_actor ON videos(actor_name);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(download_status);")

        from app.source_metadata import init_schema as init_source_metadata_schema
        init_source_metadata_schema(conn)

        # 一个视频可以属于多个艺人。actor_name 继续保留为主艺人/兼容字段，
        # 关系表负责筛选、统计与删除时的真实多对多归属。
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS video_actors (
            video_id INTEGER NOT NULL,
            actor_id INTEGER NOT NULL,
            is_primary INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (video_id, actor_id),
            FOREIGN KEY (video_id) REFERENCES videos(id) ON DELETE CASCADE,
            FOREIGN KEY (actor_id) REFERENCES actors(id) ON DELETE CASCADE
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_video_actors_actor ON video_actors(actor_id, video_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_video_actors_video ON video_actors(video_id, actor_id);")

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS video_studios (
            video_id INTEGER NOT NULL,
            studio_id INTEGER NOT NULL,
            is_primary INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (video_id, studio_id),
            FOREIGN KEY (video_id) REFERENCES videos(id) ON DELETE CASCADE,
            FOREIGN KEY (studio_id) REFERENCES studios(id) ON DELETE CASCADE
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_video_studios_studio ON video_studios(studio_id, video_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_video_studios_video ON video_studios(video_id, studio_id);")

        # Human review is independent of replaceable external scan snapshots.
        # It must never update videos, transfer tasks, or subscription coverage.
        cursor.executescript("""
        CREATE TABLE IF NOT EXISTS actor_external_matches (
            actor_id INTEGER NOT NULL REFERENCES actors(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            work_url TEXT NOT NULL,
            video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
            decision TEXT NOT NULL CHECK(decision IN ('confirmed','rejected')),
            external_fingerprint TEXT NOT NULL,
            local_fingerprint TEXT NOT NULL,
            local_code TEXT NOT NULL,
            local_media_type TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(actor_id, source_url, work_url, video_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_external_match_confirmed
            ON actor_external_matches(actor_id, source_url, work_url) WHERE decision='confirmed';
        """)

        # 幂等迁移旧数据：历史上只有 videos.actor_name，首次启动时补成关系。
        cursor.execute("""
        INSERT OR IGNORE INTO video_actors(video_id, actor_id, is_primary)
        SELECT v.id, a.id, 1
        FROM videos v
        JOIN actors a ON a.name = v.actor_name
        WHERE v.actor_name IS NOT NULL AND TRIM(v.actor_name) != ''
        """)

        # 旧版只在 videos.category 保存厂牌文字。首次升级时将已有片库
        # 幂等回填为结构化厂牌及作品关系，不改变原字段和已有展示。
        migration_now = datetime.now().isoformat()
        cursor.execute("""
        INSERT OR IGNORE INTO studios(
            name, source_video_count, created_at, updated_at
        )
        SELECT DISTINCT TRIM(category), 0, ?, ?
        FROM videos
        WHERE category IS NOT NULL AND TRIM(category) != ''
        """, (migration_now, migration_now))
        cursor.execute("""
        INSERT OR IGNORE INTO video_studios(video_id, studio_id, is_primary)
        SELECT v.id, s.id, 1
        FROM videos v
        JOIN studios s ON s.name = TRIM(v.category)
        WHERE v.category IS NOT NULL AND TRIM(v.category) != ''
        """)

        # 下载推送任务表
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS download_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER,
            video_code TEXT,
            video_title TEXT,
            actor_name TEXT,
            magnet TEXT NOT NULL,
            dest_folder TEXT,
            staging_folder TEXT,
            downloader TEXT DEFAULT 'cd2',
            status TEXT DEFAULT 'pending', -- pending, success, failed, dry_run, skipped
            error_message TEXT,
            external_task_id TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_magnet ON download_tasks(magnet);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_code ON download_tasks(video_code);")

        cursor.executescript("""
        CREATE TABLE IF NOT EXISTS video_source_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
            identity TEXT NOT NULL, magnet TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
            UNIQUE(video_id,identity)
        );
        CREATE INDEX IF NOT EXISTS idx_source_links_identity ON video_source_links(identity);
        CREATE TABLE IF NOT EXISTS video_resource_batches (
            video_code TEXT PRIMARY KEY REFERENCES videos(code) ON DELETE CASCADE,
            root TEXT NOT NULL, dest_folder TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'review', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS video_resource_members (
            video_code TEXT NOT NULL REFERENCES video_resource_batches(video_code) ON DELETE CASCADE,
            link_id INTEGER NOT NULL REFERENCES video_source_links(id) ON DELETE CASCADE,
            staging_folder TEXT NOT NULL, task_id INTEGER,
            included INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL DEFAULT 'unsubmitted', error TEXT,
            PRIMARY KEY(video_code,link_id)
        );
        CREATE TABLE IF NOT EXISTS collection_review_snapshots (
            video_code TEXT PRIMARY KEY REFERENCES videos(code) ON DELETE CASCADE,
            task_id INTEGER NOT NULL,
            source_revision TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """)

        # A single CD2 resource may contain several logical videos, CD parts,
        # or multiple collections. Keep the unselected candidates durable
        # instead of leaving them as invisible files in the staging folder.
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS collection_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
            video_code TEXT NOT NULL,
            candidate_path TEXT NOT NULL,
            name TEXT NOT NULL,
            size INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending_review',
            part_number INTEGER,
            assigned_code TEXT,
            note TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(video_id, candidate_path)
        );
        """)
        candidate_columns = {row[1] for row in cursor.execute("PRAGMA table_info(collection_candidates)")}
        # Older local/OVH databases may have been created before cross-number
        # resource review existed. Keep the migration additive and idempotent.
        if "assigned_code" not in candidate_columns:
            cursor.execute("ALTER TABLE collection_candidates ADD COLUMN assigned_code TEXT")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_collection_candidates_video_state ON collection_candidates(video_id, state);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_collection_candidates_code_state ON collection_candidates(video_code, state);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_collection_candidates_assigned_state ON collection_candidates(assigned_code, state);")

        # Immutable evidence for explicit staged-resource replacement.
        cursor.execute("""CREATE TABLE IF NOT EXISTS video_resource_replacements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_code TEXT NOT NULL,
            old_magnet TEXT NOT NULL,
            new_magnet TEXT NOT NULL,
            expected_revision TEXT NOT NULL,
            old_snapshot TEXT NOT NULL,
            new_staging_folder TEXT NOT NULL,
            job_id INTEGER,
            created_at TEXT NOT NULL,
            UNIQUE(video_code, expected_revision)
        )""")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_resource_replacement_epoch ON video_resource_replacements(video_code,created_at)")

        # Independent review state for an old resource after its owner changes
        # magnet. Keep the original immutable candidate rows in the audit too.
        retained_exists = cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='retained_resource_candidates'").fetchone()
        cursor.execute("""CREATE TABLE IF NOT EXISTS retained_resource_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            resource_id INTEGER NOT NULL REFERENCES video_resource_replacements(id),
            video_code TEXT NOT NULL,
            candidate_path TEXT NOT NULL,
            name TEXT NOT NULL,
            size INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending_review',
            part_number INTEGER,
            assigned_code TEXT,
            note TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(resource_id,candidate_path)
        )""")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_retained_candidates_assigned ON retained_resource_candidates(assigned_code,state)")
        if not retained_exists:
            # Upgrade earlier replacements once; never reset later decisions.
            for audit in cursor.execute('SELECT id,old_snapshot FROM video_resource_replacements').fetchall():
                from app.collection_resources import retain_candidates
                retain_candidates(conn, audit['id'], json.loads(audit['old_snapshot']))

        # 系统设置表
        from app.source_review import init_schema as init_source_review_schema
        init_source_review_schema(conn)
        from app.supplement_publication import init_schema as init_publication_schema
        init_publication_schema(conn)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT
        );
        """)

        # 系统日志表
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS system_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            level TEXT NOT NULL,
            message TEXT NOT NULL,
            module TEXT,
            created_at TEXT
        );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_logs_created ON system_logs(id DESC);")

        # 可恢复的本地后台任务队列。长任务不再依赖请求生命周期；容器
        # 重启后 queued 任务继续执行，running 任务标记失败待人工核查。
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS background_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_type TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'queued',
            dedupe_key TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 1,
            result TEXT,
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            available_at TEXT
        );
        """)
        job_columns = {row[1] for row in cursor.execute("PRAGMA table_info(background_jobs)")}
        if "available_at" not in job_columns:
            cursor.execute("ALTER TABLE background_jobs ADD COLUMN available_at TEXT")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_background_jobs_status ON background_jobs(status, id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_background_jobs_dedupe_history ON background_jobs(dedupe_key, id DESC);")
        cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_background_jobs_active_dedupe
        ON background_jobs(dedupe_key)
        WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'running');
        """)

        # A scheduled full reconciliation dispatches per-actor jobs. Its next
        # period must begin when those children finish, not when they are queued.
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS background_job_children (
            parent_job_id INTEGER NOT NULL REFERENCES background_jobs(id) ON DELETE CASCADE,
            child_job_id INTEGER NOT NULL REFERENCES background_jobs(id) ON DELETE CASCADE,
            PRIMARY KEY (parent_job_id, child_job_id)
        );
        """)

        # MDC-NG watch-directory publication is deliberately single-flight.
        # The row survives scheduler overlap and container restarts, preventing
        # multiple FlareSolverr-backed scrapes from sharing one browser session.
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS mdc_publish_gate (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            owner_code TEXT,
            acquired_at TEXT,
            last_published_at TEXT,
            updated_at TEXT
        );
        """)
        cursor.execute(
            "INSERT OR IGNORE INTO mdc_publish_gate (id, updated_at) VALUES (1, ?)",
            (datetime.now().isoformat(),),
        )

        # 控制台登录凭据。环境变量仅作为首次启动/数据库丢失时的引导凭据；
        # 用户在设置中修改后，仅保存不可逆密码哈希。
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS auth_credentials (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            username TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            session_version INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );
        """)
        from app.notifications import init_schema as init_notification_schema
        init_notification_schema(conn)
        from app.ngi_pipeline import init_schema as init_ngi_schema
        init_ngi_schema(conn)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS staging_probes (
            video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
            task_id INTEGER NOT NULL DEFAULT 0,
            last_probed_at TEXT NOT NULL,
            dir_readable INTEGER NOT NULL DEFAULT 0,
            candidate_count INTEGER NOT NULL DEFAULT 0,
            probe_status TEXT NOT NULL DEFAULT 'unknown',
            probe_error TEXT NOT NULL DEFAULT '',
            consecutive_empty INTEGER NOT NULL DEFAULT 0,
            next_probe_at TEXT,
            PRIMARY KEY (video_id, task_id)
        );
        """)
        
        # 兼容数据库升级
        cursor.execute("PRAGMA table_info(actors);")
        actor_cols = [c[1] for c in cursor.fetchall()]
        if "subscription_start_date" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN subscription_start_date TEXT;")
        if "history_next_page" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN history_next_page INTEGER DEFAULT 1;")
        if "history_pages_scanned" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN history_pages_scanned INTEGER DEFAULT 0;")
        if "history_last_page" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN history_last_page INTEGER DEFAULT 0;")
        if "history_listed_count" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN history_listed_count INTEGER DEFAULT 0;")
        if "history_complete" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN history_complete INTEGER DEFAULT 0;")
        if "last_reconciled_at" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN last_reconciled_at TEXT;")
        if "wordpress_tag_id" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN wordpress_tag_id INTEGER;")
        if "tag_slug" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN tag_slug TEXT;")
        if "is_featured" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN is_featured INTEGER NOT NULL DEFAULT 0;")
        if "last_seen_at" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN last_seen_at TEXT;")
        if "discovered_at" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN discovered_at TEXT;")
        if "xchina_url" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN xchina_url TEXT;")
        if "xchina_aliases" not in actor_cols:
            cursor.execute("ALTER TABLE actors ADD COLUMN xchina_aliases TEXT NOT NULL DEFAULT '[]';")
        from app.actor_identity import init_schema as init_actor_identity_schema
        init_actor_identity_schema(conn)
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_actors_wordpress_tag_id "
            "ON actors(wordpress_tag_id) WHERE wordpress_tag_id IS NOT NULL"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_actors_featured_count ON actors(is_featured, video_count);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_actors_discovered_at ON actors(discovered_at);")

        cursor.execute("PRAGMA table_info(download_tasks);")
        task_cols = [c[1] for c in cursor.fetchall()]
        if "staging_folder" not in task_cols:
            cursor.execute("ALTER TABLE download_tasks ADD COLUMN staging_folder TEXT;")

        if "status" not in task_cols:
            cursor.execute("ALTER TABLE download_tasks ADD COLUMN status TEXT DEFAULT 'pending';")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_video_magnet_status ON download_tasks(video_code, magnet, status);")

        cursor.execute("PRAGMA table_info(videos);")
        video_cols = [c[1] for c in cursor.fetchall()]
        if "resource_staging_folder" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN resource_staging_folder TEXT")
        if "mdc_status" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN mdc_status TEXT DEFAULT 'none';")
        if "in_emby" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN in_emby INTEGER DEFAULT 0;")
        if "emby_item_id" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN emby_item_id TEXT;")
        if "emby_synced_at" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN emby_synced_at TEXT;")
        if "media_type" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN media_type TEXT NOT NULL DEFAULT 'movie';")
        if "collection_count" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN collection_count INTEGER;")
        if "mdc_parser_code" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN mdc_parser_code TEXT;")
        if "mdc_override_url" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN mdc_override_url TEXT;")
        if "mdc_override_saved_at" not in video_cols:
            cursor.execute("ALTER TABLE videos ADD COLUMN mdc_override_saved_at TEXT;")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_mdc_parser_code ON videos(mdc_parser_code);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_emby ON videos(in_emby);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_media_type ON videos(media_type);")


        # Existing collection pages used to be stored as ordinary movies. The
        # deterministic title classifier upgrades them without touching files,
        # download tasks, or MDC-NG state.
        for video in cursor.execute(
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
                cursor.execute(
                    f"UPDATE videos SET {', '.join(changes)} WHERE id = ?",
                    params,
                )

        # 旧数据库可能在上面的建表语句运行前就已存在；再次补迁移可确保
        # 关系表和历史关系在每次启动时都保持幂等一致。
        cursor.execute("""
        INSERT OR IGNORE INTO video_actors(video_id, actor_id, is_primary)
        SELECT v.id, a.id, 1
        FROM videos v
        JOIN actors a ON a.name = v.actor_name
        WHERE v.actor_name IS NOT NULL AND TRIM(v.actor_name) != ''
        """)

        cursor.execute("""
        INSERT OR IGNORE INTO video_actors(video_id, actor_id, is_primary)
        SELECT v.id, previous.actor_id, 1
        FROM videos v JOIN actor_source_aliases previous ON previous.name=v.actor_name
        WHERE v.actor_name IS NOT NULL AND TRIM(v.actor_name) != ''
        """)

        cursor.execute("""
        INSERT OR IGNORE INTO video_studios(video_id, studio_id, is_primary)
        SELECT v.id, s.id, 1
        FROM videos v
        JOIN studios s ON s.name = TRIM(v.category)
        WHERE v.category IS NOT NULL AND TRIM(v.category) != ''
        """)

        # Retired credential/mode keys must not remain readable in a migrated DB.
        cursor.execute('''CREATE TABLE IF NOT EXISTS shared_group_receipts (
            request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL)''')
        # Compatibility links are backfilled once without touching existing tasks
        # or claiming that the rest of a historical source page was inspected.
        from app.source_resources import sync_source_links
        for video in conn.execute("SELECT id,magnet FROM videos WHERE COALESCE(magnet,'')!='' AND NOT EXISTS (SELECT 1 FROM video_source_links l WHERE l.video_id=videos.id)").fetchall():
            sync_source_links(conn, video['id'], [video['magnet']])
        cursor.execute("DELETE FROM system_settings WHERE key IN ('mdcng_ssh_host', 'mdcng_ssh_port', 'mdcng_ssh_user', 'mdcng_ssh_password', 'mdcng_ssh_key', 'mdcng_bridge_mode', 'mdcng_container_name', 'mdcng_path_map_from', 'mdcng_path_map_to', 'cd2_dry_run')")
        conn.commit()

def sync_video_actor_links(
    conn: sqlite3.Connection,
    video_id: Optional[int],
    actor_names: Iterable[str],
    primary_actor: Optional[str] = None,
) -> List[str]:
    """Ensure actor rows/relations for one video using the caller's transaction.

    ``actor_name`` on videos remains the compatibility/primary field; this helper
    only owns the normalized many-to-many links. It deliberately accepts an open
    connection so scraper upserts and relation writes stay atomic.
    """
    if not video_id:
        return []

    names: List[str] = []
    for raw_name in actor_names or []:
        name = str(raw_name or "").strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return []

    now = datetime.now().isoformat()
    base_url_row = conn.execute(
        "SELECT value FROM system_settings WHERE key = 'base_url'"
    ).fetchone()
    base_url = (base_url_row["value"] if base_url_row else "https://madouqu.com").rstrip("/")
    from app.actor_identity import resolve_source_actor
    for name in names:
        try:
            row = resolve_source_actor(conn, name=name)
        except LookupError:
            row = None
        if not row:
            tag_url = f"{base_url}/video/tag/{quote(name)}/"
            conn.execute(
                """INSERT OR IGNORE INTO actors
                   (name, tag_url, video_count, is_subscribed, created_at, updated_at)
                   VALUES (?, ?, 0, 0, ?, ?)""",
                (name, tag_url, now, now),
            )
            row = conn.execute("SELECT id FROM actors WHERE name = ?", (name,)).fetchone()
        if row:
            conn.execute(
                "INSERT OR IGNORE INTO video_actors(video_id, actor_id, is_primary) VALUES (?, ?, 0)",
                (video_id, row["id"]),
            )

    chosen = (primary_actor or "").strip()
    if chosen not in names:
        chosen = names[0]
    conn.execute("UPDATE video_actors SET is_primary = 0 WHERE video_id = ?", (video_id,))
    try:
        primary_row = resolve_source_actor(conn, name=chosen)
    except LookupError:
        primary_row = None
    if primary_row:
        conn.execute(
            "UPDATE video_actors SET is_primary = 1 WHERE video_id = ? AND actor_id = ?",
            (video_id, primary_row["id"]),
        )
    return names


def sync_video_studio_links(
    conn: sqlite3.Connection,
    video_id: Optional[int],
    studio_names: Iterable[str],
    primary_studio: Optional[str] = None,
) -> List[str]:
    """Ensure normalized studio relations while preserving videos.category.

    Detail pages normally expose one leaf category, but WordPress represents
    categories as an array. Keeping a relation table prevents the data model
    from becoming lossy if a title later belongs to more than one studio.
    """
    if not video_id:
        return []

    names: List[str] = []
    for raw_name in studio_names or []:
        name = str(raw_name or "").strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return []

    now = datetime.now().isoformat()
    for name in names:
        row = conn.execute("SELECT id FROM studios WHERE name = ?", (name,)).fetchone()
        if not row:
            conn.execute(
                """INSERT OR IGNORE INTO studios
                   (name, source_video_count, created_at, updated_at)
                   VALUES (?, 0, ?, ?)""",
                (name, now, now),
            )
            row = conn.execute("SELECT id FROM studios WHERE name = ?", (name,)).fetchone()
        if row:
            conn.execute(
                "INSERT OR IGNORE INTO video_studios(video_id, studio_id, is_primary) VALUES (?, ?, 0)",
                (video_id, row["id"]),
            )

    chosen = str(primary_studio or "").strip()
    if chosen not in names:
        chosen = names[0]
    conn.execute("UPDATE video_studios SET is_primary = 0 WHERE video_id = ?", (video_id,))
    primary_row = conn.execute("SELECT id FROM studios WHERE name = ?", (chosen,)).fetchone()
    if primary_row:
        conn.execute(
            "UPDATE video_studios SET is_primary = 1 WHERE video_id = ? AND studio_id = ?",
            (video_id, primary_row["id"]),
        )
    return names


def log_event(level: str, message: str, module: str = "system"):
    now = datetime.now().isoformat()
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO system_logs (level, message, module, created_at) VALUES (?, ?, ?, ?)",
                (level.upper(), message, module, now)
            )
            # 保留最近 1000 条日志
            conn.execute("DELETE FROM system_logs WHERE id NOT IN (SELECT id FROM system_logs ORDER BY id DESC LIMIT 1000)")
            conn.commit()
    except Exception as e:
        print(f"[{level.upper()}] {message} (log err: {e})")

# Settings Helpers
# These are exposed to the UI as editable starting points. Keeping them separate
# from DEFAULT_SETTINGS lets an empty value continue to mean “use the built-in
# formatter” while still giving first-time users a useful template to start from.
DEFAULT_TELEGRAM_TEMPLATES = {
    "telegram_template_download": (
        "<b>🎞 {{title}} · {{transfer_label}}</b>\n"
        "{% if code %}🏷 <b>番号：</b><code>{{code}}</code>\n{% endif %}"
        "{% if actor %}💃 <b>演员：</b>{{actor}}\n{% endif %}"
        "{% if category %}🎬 <b>厂牌：</b>{{category}}\n{% endif %}"
        "{% if publish_time %}📅 <b>发布日期：</b>{{publish_time}}\n{% endif %}"
        "{% if dest_folder %}📂 <b>存储路径：</b><code>{{dest_folder}}</code>\n{% endif %}"
        "{% if detail_url %}🔗 <b>原站链接：</b><a href=\"{{detail_url}}\">打开详情页</a>\n{% endif %}"
        "{% if overview %}\n🍿 <b>作品简介：</b>\n<blockquote>{{overview}}</blockquote>\n{% endif %}"
        "<i>文件落盘、MDC-NG 刮削和 Emby 入库将分别核验。</i>"
    ),
    "telegram_template_subscription": (
        "<b>⭐ {{title}}</b>\n"
        "{% if actor %}💃 <b>艺人：</b>{{actor}}\n{% endif %}"
        "{% if subscription_range %}📅 <b>关注范围：</b>{{subscription_range}}\n{% endif %}"
        "{% if history_mode %}📚 <b>历史补录：</b>{{history_mode}}\n{% endif %}"
        "{% if sync_mode %}🔄 <b>同步状态：</b>{{sync_mode}}\n{% endif %}"
        "<i>范围内发现新作品后，会另行发送 CD2 转存通知。</i>"
    ),
    "telegram_template_mdc_success": (
        "<b>✅ {{title}} · MDC-NG 刮削成功</b>\n"
        "{% if code %}🏷 <b>番号：</b><code>{{code}}</code>\n{% endif %}"
        "{% if actor %}💃 <b>演员：</b>{{actor}}\n{% endif %}"
        "{% if detail_url %}🔗 <a href=\"{{detail_url}}\">打开原站页面</a>\n{% endif %}"
        "<i>Emby 入库仍需刷新媒体库后核验。</i>"
    ),
    "telegram_template_clean": (
        "<b>🧼 {{title}} · 洗版归档完成</b>\n"
        "{% if code %}🏷 <b>番号：</b><code>{{code}}</code>\n{% endif %}"
        "{% if actor %}💃 <b>演员：</b>{{actor}}\n{% endif %}"
        "{% if dest_folder %}📂 <b>归档目录：</b><code>{{dest_folder}}</code>\n{% endif %}"
        "<i>主视频已整理；请在媒体库核对 NFO、海报及入库状态。</i>"
    ),
    "telegram_template_fallback": (
        "<b>🛡️ {{title}} · MDC-NG 失败，已执行兜底</b>\n"
        "{% if code %}🏷 <b>番号：</b><code>{{code}}</code>\n{% endif %}"
        "{% if actor %}💃 <b>演员：</b>{{actor}}\n{% endif %}"
        "{% if overview %}⚠️ <b>处理详情：</b>\n<blockquote>{{overview}}</blockquote>\n{% endif %}"
        "<i>主视频已整理；海报、NFO 和 Emby 入库请继续核验。</i>"
    ),
}

DEFAULT_SETTINGS = {
    "base_url": "https://madouqu.com",
    # Historical source hosts whose /video/ URLs may be rewritten to base_url.
    "source_url_aliases": "madouqu.com,www.madouqu.com",
    "request_delay": "1.0",
    "source_recheck_enabled": "true",
    "source_recheck_interval_hours": "4",
    "source_recheck_batch_size": "32",
    "max_pages_per_actor": "5",
    "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "proxy": "",
    
    # 过滤与黑名单
    "keyword_blacklist": "预告,花絮,解说",
    "sync_on_subscribe": "true",

    # 消息通知 (Apple 规范通知系统: Bark / 企业微信 / Telegram / 飞书 / 钉钉 / Server酱)
    "webhook_enabled": "false",
    "webhook_type": "bark",
    "webhook_url": "",
    "bark_server_url": "https://api.day.app",
    "bark_key": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "dingtalk_access_token": "",
    "feishu_webhook_url": "",
    "serverchan_sendkey": "",
    # Telegram HTML templates; an empty field uses the built-in formatter.
    "telegram_template_download": "",
    "telegram_template_subscription": "",
    "telegram_template_mdc_success": "",
    "telegram_template_clean": "",
    "telegram_template_fallback": "",

    # Emby 媒体库
    "emby_enabled": "false",
    "emby_server_url": "http://localhost:8096",
    # Optional browser-only address. Backend API traffic always uses emby_server_url.
    "emby_public_url": "",
    "emby_api_key": "",
    "emby_auto_sync": "true",
    "emby_sync_interval_minutes": "10",

    # CD2
    "cd2_enabled": "true",
    "cd2_server_url": "http://localhost:19798",
    # Optional browser-only address. Backend API traffic always uses cd2_server_url.
    "cd2_public_url": "",
    "cd2_auth_type": "token", # "token" or "user_pass"
    "cd2_token": "",
    "cd2_username": "",
    "cd2_password": "",
    "cd2_dest_folder": "/115/麻豆影视/{actor}/[{code}] {title}",
    "cd2_staging_folder": "",  # opt-in; must be outside the MDC-NG watch tree
    "cd2_collection_folder": "/115/麻豆影视合集/{actor}/[{code}] {title}",
    # Keep this aligned with MDC-NG 设置 -> 命名 -> 分集后缀模板.
    "mdcng_part_suffix_template": "-cd{part}",
    
    # MDC-NG 联动与自动兜底
    "mdcng_enabled": "false",
    "mdcng_server_url": "",
    # Optional browser-only address. Probes and automation always use mdcng_server_url.
    "mdcng_public_url": "",
    "mdcng_api_key": "",
    "mdcng_auto_trigger": "true",
    "mdcng_fallback_clean": "true",
    "mdcng_publish_cooldown_seconds": "60",
    "mdcng_publish_lock_timeout_seconds": "900",
    # MDC-NG success callbacks are not trusted until the resulting NFO is verified.
    "mdcng_require_metadata_verification": "true",
    # Optional path visible to CNMuse for local read-only NFO verification.
    "mdcng_nfo_root": "",

    # 定时调度
    "scheduler_enabled": "true",
    "actor_update_interval_hours": "24",
    "video_sync_interval_hours": "4",
    "subscription_reconcile_interval_hours": "24",
    "flaresolverr_url": "",
    "auto_push_download": "true"
}

def get_setting(key: str, default: Any = None) -> Any:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM system_settings WHERE key = ?", (key,)).fetchone()
        if row:
            return row["value"]
    return DEFAULT_SETTINGS.get(key, default)

SECRET_SETTING_KEYS = frozenset({
    "proxy",  # Proxy URLs may include authentication credentials.
    "webhook_url", "bark_key", "telegram_bot_token", "telegram_chat_id",
    "dingtalk_access_token", "feishu_webhook_url", "serverchan_sendkey",
    "emby_api_key", "cd2_token", "cd2_password", "mdcng_api_key",
})


def get_public_settings() -> Dict[str, str]:
    settings = get_all_settings()
    # The editor should not look empty on a fresh install. An empty persisted
    # value still remains meaningful to the notifier: it selects the legacy
    # built-in formatter until the user saves a custom template.
    for key, template in DEFAULT_TELEGRAM_TEMPLATES.items():
        if not str(settings.get(key) or "").strip():
            settings[key] = template
    for key in SECRET_SETTING_KEYS:
        settings[f"{key}_configured"] = bool(settings.get(key))
        settings[key] = ""
    return settings


def get_all_settings() -> Dict[str, str]:
    settings = dict(DEFAULT_SETTINGS)
    with get_db() as conn:
        rows = conn.execute("SELECT key, value FROM system_settings").fetchall()
        for r in rows:
            if r["key"] in DEFAULT_SETTINGS:
                settings[r["key"]] = r["value"]
    return settings

def record_cd2_submission(conn: sqlite3.Connection, code: str, *, reset_mdc: bool = False):
    """Record CD2 acceptance without claiming that a media file is already published.

    A genuinely new/retried transfer must re-enter the staging workflow even if
    an older attempt left ``ready_for_mdc`` or ``success`` behind.  Callers that
    only rediscovered an already-published final file may keep the prior scrape
    state by leaving ``reset_mdc`` false.
    """
    conn.execute("""
        UPDATE videos SET download_status = 'success',
            mdc_status = CASE
                WHEN ? THEN 'pending'
                WHEN mdc_status IS NULL OR mdc_status IN ('none', 'pending', 'failed') THEN 'pending'
                ELSE mdc_status END
        WHERE code = ?
    """, (1 if reset_mdc else 0, code))


def record_collection_review(conn: sqlite3.Connection, code: str, candidate_count: int) -> bool:
    """Persist a multi-video review state without declaring the title a collection."""
    count = max(2, min(int(candidate_count or 2), 10_000))
    row = conn.execute(
        "SELECT mdc_status FROM videos WHERE code = ? LIMIT 1", (code,)
    ).fetchone()
    if not row or str(row["mdc_status"] or "") not in {"pending", "ready_for_mdc", "collection_review"}:
        return False
    transitioned = str(row["mdc_status"] or "") != "collection_review"
    conn.execute(
        "UPDATE videos SET mdc_status = 'collection_review', collection_count = ? WHERE code = ?",
        (count, code),
    )
    conn.commit()
    return transitioned


def sync_collection_candidates(conn: sqlite3.Connection, code: str, candidates: Iterable[Dict[str, Any]], *, expected_task_id: int | None = None) -> list[sqlite3.Row]:
    """Persist the current live candidate manifest without resetting decisions."""
    video = conn.execute("SELECT id, code FROM videos WHERE code = ? LIMIT 1", (code,)).fetchone()
    if not video:
        return []
    if expected_task_id is not None:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT id FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1", (code,)).fetchone()
        if not current or current['id'] != expected_task_id:
            raise ValueError("资源已变化，请重新打开候选窗口")
    now = datetime.now().isoformat()
    for candidate in candidates or []:
        path = str(candidate.get("path") or "").strip()
        name = str(candidate.get("name") or path).strip()
        if not path:
            continue
        conn.execute(
            """INSERT INTO collection_candidates
                 (video_id, video_code, candidate_path, name, size, first_seen_at, last_seen_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(video_id, candidate_path) DO UPDATE SET
                 name = excluded.name,
                 size = excluded.size,
                 last_seen_at = excluded.last_seen_at,
                 updated_at = excluded.updated_at""",
            (video["id"], video["code"], path, name, int(candidate.get("size") or 0), now, now, now),
        )
    return conn.execute(
        "SELECT * FROM collection_candidates WHERE video_id = ? ORDER BY id ASC", (video["id"],)
    ).fetchall()


def mark_collection_candidates(
    conn: sqlite3.Connection,
    code: str,
    paths: Iterable[str],
    state: str,
    *,
    part_numbers: Optional[Dict[str, int]] = None,
    note: Optional[str] = None,
) -> int:
    """Record an explicit review decision for selected candidates only."""
    normalized = [str(path or "").strip() for path in paths if str(path or "").strip()]
    if not normalized:
        return 0
    now = datetime.now().isoformat()
    changed = 0
    for path in normalized:
        cursor = conn.execute(
            """UPDATE collection_candidates
               SET state = ?, part_number = ?, note = COALESCE(?, note), updated_at = ?
               WHERE video_code = ? AND candidate_path = ?""",
            (state, (part_numbers or {}).get(path), note, now, code, path),
        )
        changed += cursor.rowcount
    return changed


def list_collection_candidates(conn: sqlite3.Connection, code: str, *, pending_only: bool = False) -> list[sqlite3.Row]:
    # assigned_pending is still actionable: it is a saved grouping decision,
    # not a published/consumed candidate. Keeping it visible prevents a shared
    # torrent from disappearing between grouping and confirmation.
    clause = " AND state IN ('pending_review', 'assigned_pending')" if pending_only else ""
    return conn.execute(
        f"SELECT * FROM collection_candidates WHERE video_code = ?{clause} ORDER BY id ASC", (code,)
    ).fetchall()


def set_setting(key: str, value: str):
    now = datetime.now().isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, str(value), now)
        )
        conn.commit()

def update_settings(new_settings: Dict[str, Any]):
    """Persist one validated snapshot atomically."""
    now = datetime.now().isoformat()
    unknown = set(new_settings) - set(DEFAULT_SETTINGS)
    if unknown:
        raise ValueError(f"未知设置项: {sorted(unknown)[0]}")
    with get_db() as conn:
        conn.executemany(
            """
            INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            [(key, str(value), now) for key, value in new_settings.items()],
        )
        conn.commit()



def get_auth_credentials() -> Optional[Dict[str, Any]]:
    """Return the single local account record without exposing it via settings APIs."""
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT username, password_hash, session_version, updated_at FROM auth_credentials WHERE id = 1"
            ).fetchone()
        return dict(row) if row else None
    except sqlite3.OperationalError:
        # The first request cannot normally arrive before init_db, but keeping
        # bootstrap lookup resilient makes CLI/testing startup fail closed.
        return None


def save_auth_credentials(username: str, password_hash: str) -> int:
    """Store a password verifier and rotate the session generation atomically."""
    now = datetime.now().isoformat()
    with get_db() as conn:
        existing = conn.execute("SELECT session_version FROM auth_credentials WHERE id = 1").fetchone()
        version = (int(existing[0]) + 1) if existing else 1
        conn.execute("""
            INSERT INTO auth_credentials (id, username, password_hash, session_version, updated_at)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                username = excluded.username,
                password_hash = excluded.password_hash,
                session_version = excluded.session_version,
                updated_at = excluded.updated_at
        """, (username, password_hash, version, now))
        conn.commit()
    return version


def enqueue_background_job(job_type: str, payload: Dict[str, Any] | None = None,
                           dedupe_key: str | None = None, *, max_attempts: int = 1,
                           conn: sqlite3.Connection | None = None) -> Dict[str, Any]:
    """Queue once; an uncertain external side effect is never retried automatically."""
    now = datetime.now().isoformat()
    payload_json = json.dumps(payload or {}, ensure_ascii=False)
    owns_connection = conn is None
    with (get_db() if owns_connection else nullcontext(conn)) as conn:
        try:
            cursor = conn.execute(
                """
                INSERT INTO background_jobs
                    (job_type, payload, status, dedupe_key, attempts, max_attempts, created_at, updated_at)
                VALUES (?, ?, 'queued', ?, 0, ?, ?, ?)
                """,
                (job_type, payload_json, dedupe_key, max(1, min(int(max_attempts), 5)), now, now),
            )
            job_id = cursor.lastrowid
            if owns_connection:
                conn.commit()
            return {"id": job_id, "status": "queued", "duplicate": False}
        except sqlite3.IntegrityError:
            if not dedupe_key:
                raise
            row = conn.execute(
                "SELECT id, status FROM background_jobs WHERE dedupe_key = ? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1",
                (dedupe_key,),
            ).fetchone()
            if not row:
                raise
            return {"id": row["id"], "status": row["status"], "duplicate": True}


def link_background_job_children(parent_id: int, child_ids: Iterable[int]) -> None:
    """Link a reconciliation to every child, including already-deduplicated jobs."""
    with get_db() as conn:
        parent = conn.execute(
            "SELECT job_type, status FROM background_jobs WHERE id=?", (parent_id,)
        ).fetchone()
        if not parent or parent["job_type"] != "reconcile_subscriptions" or parent["status"] != "running":
            raise ValueError("订阅对账父任务状态不匹配")
        conn.executemany(
            "INSERT OR IGNORE INTO background_job_children(parent_job_id, child_job_id) VALUES(?,?)",
            [(parent_id, int(child_id)) for child_id in set(child_ids)],
        )


def recover_stale_background_jobs() -> int:
    """Fail every orphaned running job at single-worker startup, without replaying writes.

    The worker is deliberately single-process: after its process dies, even a job
    claimed a moment earlier may have performed an external side effect. It must
    be reviewed before a human explicitly retries it.
    """
    now = datetime.now().isoformat()
    with get_db() as conn:
        interrupted = conn.execute("SELECT * FROM background_jobs WHERE status='running'").fetchall()
        conn.execute(
            """UPDATE background_jobs
               SET status = 'failed',
                   error_message = '进程中断；请核查外部操作结果后再手动重试',
                   updated_at = ?, finished_at = ?
               WHERE status = 'running'""",
            (now, now),
        )
        changed = conn.execute("SELECT changes()").fetchone()[0]
        from app.notifications import record_job_result
        for job in interrupted:
            record_job_result(conn, job, False, None, '进程中断；请核查外部操作结果后再手动重试')
        conn.execute("""UPDATE supplement_members SET status='uncertain',
            error='进程中断，提交结果未确认；请先核查落盘，不自动重交',updated_at=? WHERE status='pending'""", (now,))
        conn.execute("""UPDATE supplement_publications SET state='needs_review',
            error='进程中断，请核查发布记录后继续；不会自动重放文件写入',updated_at=?
            WHERE state='publishing' OR (state='queued' AND job_id IS NOT NULL AND
                EXISTS (SELECT 1 FROM background_jobs j WHERE j.id=supplement_publications.job_id AND j.status='failed'))""", (now,))
        conn.commit()
    return int(changed)


def claim_background_job() -> Optional[Dict[str, Any]]:
    """Atomically claim the oldest queued job across workers/processes."""
    now = datetime.now().isoformat()
    conn = sqlite3.connect(DB_PATH, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT j.* FROM background_jobs j
               WHERE j.status = 'queued' AND (j.available_at IS NULL OR j.available_at <= ?)
                 AND NOT (
                   j.job_type IN ('resolve_collection_main_video', 'resolve_collection_parts', 'repair_mdc_code_only')
                   AND EXISTS (
                     SELECT 1 FROM background_jobs earlier
                     WHERE earlier.id < j.id AND earlier.status IN ('queued', 'running')
                       AND earlier.job_type IN ('resolve_collection_main_video', 'resolve_collection_parts', 'repair_mdc_code_only')
                   )
                 )
               ORDER BY j.id LIMIT 1""", (now,)
        ).fetchone()
        if not row:
            conn.execute("COMMIT")
            return None
        conn.execute(
            """
            UPDATE background_jobs
            SET status = 'running', attempts = attempts + 1, started_at = ?, updated_at = ?, error_message = NULL, available_at = NULL
            WHERE id = ? AND status = 'queued'
            """,
            (now, now, row["id"]),
        )
        if conn.execute("SELECT changes()").fetchone()[0] != 1:
            conn.execute("ROLLBACK")
            return None
        claimed = conn.execute("SELECT * FROM background_jobs WHERE id = ?", (row["id"],)).fetchone()
        conn.execute("COMMIT")
        result = dict(claimed)
        result["payload"] = json.loads(result.get("payload") or "{}")
        return result
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def defer_background_job(job_id: int, seconds: int, *, consume_attempt: bool = False) -> str:
    """Requeue a running job after a safe wait.

    Publish-lock contention does not consume an attempt; a bounded transient
    network retry does, so it cannot loop forever.
    """
    seconds = max(5, min(int(seconds), 120))
    now = datetime.now()
    available_at = (now + timedelta(seconds=seconds)).isoformat()
    with get_db() as conn:
        conn.execute(
            """UPDATE background_jobs
               SET status = 'queued', attempts = CASE WHEN ? THEN attempts ELSE MAX(0, attempts - 1) END,
                   started_at = NULL, finished_at = NULL, updated_at = ?,
                   available_at = ?, error_message = NULL
               WHERE id = ? AND status = 'running'""",
            (1 if consume_attempt else 0, now.isoformat(), available_at, job_id),
        )
        if conn.execute("SELECT changes()").fetchone()[0] != 1:
            raise RuntimeError("后台任务状态已变化，未延后执行")
    return available_at


def has_queued_manual_publication() -> bool:
    """Give explicit review priority over automated watch-tree publication."""
    with get_db() as conn:
        return conn.execute(
            """SELECT 1 FROM background_jobs
               WHERE status IN ('queued', 'running')
                 AND job_type IN ('resolve_collection_main_video', 'resolve_collection_parts', 'repair_mdc_code_only', 'publish_supplement')
               LIMIT 1"""
        ).fetchone() is not None


def finish_background_job(job_id: int, success: bool, result: Any = None, error: str | None = None) -> None:
    now = datetime.now().isoformat()
    result_json = json.dumps(result, ensure_ascii=False, default=str) if result is not None else None
    with get_db() as conn:
        conn.execute(
            """UPDATE background_jobs
               SET status = ?, result = ?, error_message = ?, updated_at = ?, finished_at = ?
               WHERE id = ? AND status = 'running'""",
            ("success" if success else "failed", result_json, error, now, now, job_id),
        )
        changed = conn.execute("SELECT changes()").fetchone()[0]
        row = conn.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone() if changed else None
        if row:
            from app.notifications import record_job_result
            record_job_result(conn, row, success, result, error)
        conn.commit()
    if row:
        try:
            from app.scheduler import background_job_finished
            background_job_finished(row["job_type"])
        except Exception:
            # Completion is durable; the existing timer/restart derives the same
            # deadline. Never turn an external success into a failed/retried job.
            log_event("WARNING", "后台任务已完成；下次周期时间等待调度巡检校正", "scheduler")


def retry_background_job(job_id: int) -> Dict[str, Any]:
    """Requeue only a terminal failure after an explicit control-plane request."""
    now = datetime.now().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, status, dedupe_key,job_type,payload,created_at FROM background_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if not row:
            raise LookupError("后台任务不存在")
        if row["status"] != "failed":
            raise ValueError("只能重新排队失败的后台任务")
        from app.resource_replacement import assert_job_resource_current
        assert_job_resource_current(conn, dict(row))
        if row["job_type"] in {
            "xchina_screenshot", "xchina_profile", "xchina_scan_page",
            "xchina_source_notice", "xchina_source_probe", "cache_xchina_screenshots",
        }:
            raise ValueError("xChina 外站功能已停用，无需重新排队")
        if row["dedupe_key"] and conn.execute(
            "SELECT 1 FROM background_jobs WHERE dedupe_key = ? AND status IN ('queued','running') LIMIT 1",
            (row["dedupe_key"],),
        ).fetchone():
            raise ValueError("已有同类任务在排队或执行，请先核查")
        conn.execute(
            """UPDATE background_jobs SET status = 'queued', attempts = 0,
               error_message = NULL, started_at = NULL, finished_at = NULL, available_at = NULL, updated_at = ?
               WHERE id = ? AND status = 'failed'""",
            (now, job_id),
        )
        conn.commit()
    return {"id": job_id, "status": "queued"}


def get_background_job_summary() -> Dict[str, int]:
    with get_db() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS count FROM background_jobs GROUP BY status").fetchall()
    return {row["status"]: int(row["count"]) for row in rows}


_STAGING_PROBE_BACKOFF_SECONDS = (0, 0, 300, 1800, 21600, 86400)


def record_staging_probe(
    conn: sqlite3.Connection,
    video_id: int,
    task_id: Optional[int],
    *,
    dir_readable: bool,
    candidate_count: int = 0,
    probe_status: str = "unknown",
    probe_error: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Persist one CD2 staging probe observation with stepped empty-dir backoff.

    Fast downloads keep normal 60s cadence for the first two probes; repeated
    empty directories back off 5m -> 30m -> 6h -> 24h so dead tasks do not
    starve fresh work.
    """
    tid = int(task_id or 0)
    stamp_dt = now or datetime.now()
    stamp = stamp_dt.isoformat()
    existing = conn.execute(
        "SELECT consecutive_empty FROM staging_probes WHERE video_id = ? AND task_id = ?",
        (video_id, tid),
    ).fetchone()
    prev_empty = int(existing["consecutive_empty"]) if existing else 0
    if probe_status == "waiting":
        empty_count = prev_empty + 1
        backoff = _STAGING_PROBE_BACKOFF_SECONDS[
            min(empty_count - 1, len(_STAGING_PROBE_BACKOFF_SECONDS) - 1)
        ]
        next_at = (stamp_dt + timedelta(seconds=backoff)).isoformat() if backoff > 0 else None
    else:
        empty_count = 0
        next_at = None
    conn.execute(
        """INSERT INTO staging_probes(
               video_id, task_id, last_probed_at, dir_readable, candidate_count,
               probe_status, probe_error, consecutive_empty, next_probe_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(video_id, task_id) DO UPDATE SET
               last_probed_at = excluded.last_probed_at,
               dir_readable = excluded.dir_readable,
               candidate_count = excluded.candidate_count,
               probe_status = excluded.probe_status,
               probe_error = excluded.probe_error,
               consecutive_empty = excluded.consecutive_empty,
               next_probe_at = excluded.next_probe_at""",
        (
            video_id,
            tid,
            stamp,
            1 if dir_readable else 0,
            max(0, int(candidate_count or 0)),
            str(probe_status or "unknown"),
            str(probe_error or "")[:300],
            empty_count,
            next_at,
        ),
    )
    return {
        "video_id": video_id,
        "task_id": tid,
        "last_probed_at": stamp,
        "dir_readable": bool(dir_readable),
        "candidate_count": max(0, int(candidate_count or 0)),
        "probe_status": str(probe_status or "unknown"),
        "probe_error": str(probe_error or "")[:300],
        "consecutive_empty": empty_count,
        "next_probe_at": next_at,
    }



def get_background_job_status(job_id: int) -> Dict[str, Any] | None:
    """A small, authenticated status view independent of the latest-job list.

    The count describes older active jobs, not an ETA: available_at and the
    MDC publish gate can delay a manual publication beyond that count.
    """
    with get_db() as conn:
        row = conn.execute(
            """SELECT id, job_type, status, payload, result, error_message,
                      created_at, updated_at, started_at, finished_at, available_at
               FROM background_jobs WHERE id = ?""", (job_id,),
        ).fetchone()
        if row is None:
            return None
        earlier = conn.execute(
            """SELECT COUNT(*) FROM background_jobs
               WHERE id < ? AND status IN ('queued', 'running')""", (job_id,),
        ).fetchone()[0] if row["status"] == "queued" else 0
    try:
        payload = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        result = json.loads(row["result"]) if row["result"] else None
    except (TypeError, ValueError):
        result = None
    def elapsed(start: str | None, end: str | None) -> int | None:
        if not start:
            return None
        try:
            finish = datetime.fromisoformat(end) if end else datetime.now()
            return max(0, int((finish - datetime.fromisoformat(start)).total_seconds()))
        except (TypeError, ValueError):
            return None

    # A deferred publication keeps its original created_at, so queue_seconds
    # includes the time spent waiting for the publish gate before final start.
    queue_seconds = elapsed(row["created_at"], row["started_at"] if row["status"] != "queued" else None)
    run_seconds = elapsed(row["started_at"], row["finished_at"]) if row["status"] != "queued" else None
    return {
        "id": row["id"], "job_type": row["job_type"], "status": row["status"],
        "payload": {key: str(payload[key])[:100] for key in ("code", "name") if payload.get(key)},
        "result": result if isinstance(result, dict) else None,
        "error_message": row["error_message"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "started_at": row["started_at"], "finished_at": row["finished_at"],
        "available_at": row["available_at"], "earlier_active_count": int(earlier),
        "queue_seconds": queue_seconds, "run_seconds": run_seconds,
    }


def list_background_jobs(limit: int = 50) -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM background_jobs ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 200)),)
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.get("payload") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        try:
            item["result"] = json.loads(item["result"]) if item.get("result") else None
        except json.JSONDecodeError:
            item["result"] = None
        result.append(item)
    return result
