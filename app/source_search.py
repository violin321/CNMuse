"""Live WordPress REST search against the configured source site plus safe import/subscribe."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import html as html_lib
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import requests

from app.actor_identity import group_members, resolve_actor
from app.cd2_client import CD2Client
from app.database import enqueue_background_job, get_db, get_setting, log_event, record_cd2_submission
from app.network_proxy import proxy_map
from app.notifier import Notifier
from app.scraper import MadouScraper, persist_verified_video
from app.source_parser import PARSER_VERSION, SourceParseError, validate_detail_url
from app.source_resources import source_links, submit_resources
from app.source_urls import canonical_source_url, source_host_aliases
from app.transfer_intent import reserve_single_transfer

_CODE_QUERY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,28}$", re.IGNORECASE)
_ALPHA_NUM_SPLIT_RE = re.compile(r"^([a-z]{1,12})-?(\d{1,8})(.*)$", re.IGNORECASE)
_IMG_ATTR_RE = re.compile(
    r"""(?:data-original|data-src|src)\s*=\s*['"](https?://[^'"\s<>]+\.(?:webp|jpe?g|png)(?:\?[^'"\s<>]*)?)['"]""",
    re.IGNORECASE,
)
_THUMB_DIM_RE = re.compile(r"-\d{2,4}x\d{2,4}\.(?:webp|jpe?g|png)(?:\?.*)?$", re.IGNORECASE)


def _extract_cover_from_wp_post(post: Dict[str, Any], *, prefer_host_suffix: str = "") -> str:
    """Extract the best full-resolution cover URL from a WordPress REST post object."""
    if not isinstance(post, dict):
        return ""
    embedded = post.get("_embedded")
    if isinstance(embedded, dict):
        fm = embedded.get("wp:featuredmedia")
        if isinstance(fm, list) and fm and isinstance(fm[0], dict):
            src = str(fm[0].get("source_url") or "").strip()
            if src.startswith(("https://", "http://")):
                return src
    yoast = post.get("yoast_head_json")
    if isinstance(yoast, dict):
        og_imgs = yoast.get("og_image")
        if isinstance(og_imgs, list) and og_imgs and isinstance(og_imgs[0], dict):
            src = str(og_imgs[0].get("url") or "").strip()
            if src.startswith(("https://", "http://")):
                return src
    raw_content = post.get("content")
    rendered = raw_content.get("rendered") if isinstance(raw_content, dict) else raw_content
    if not rendered:
        return ""
    matches = _IMG_ATTR_RE.findall(str(rendered))
    if not matches:
        return ""
    cleaned_list = [html_lib.unescape(c).strip() for c in matches if c and html_lib.unescape(c).strip()]
    if not cleaned_list:
        return ""
    full_size = [u for u in cleaned_list if not _THUMB_DIM_RE.search(u)] or cleaned_list
    suffix = prefer_host_suffix.lower().lstrip(".")
    if suffix:
        for u in full_size:
            host = (urlsplit(u).hostname or "").lower()
            if host == suffix or host.endswith("." + suffix):
                return u
    return full_size[0]


def _fetch_remote_actor_recent_works(
    scraper: MadouScraper,
    base_url: str,
    aliases: str,
    wp_tag_id: int,
    *,
    limit: int = 3,
) -> List[Dict[str, Any]]:
    """Fetch latest posts for a WP tag directly from source REST API (immune to local DB pollution)."""
    base_host = (urlsplit(base_url).hostname or "").lower()
    prefer_suffix = ".".join(base_host.split(".")[-2:]) if "." in base_host else base_host
    try:
        payload = _wp_get_json(
            scraper,
            f"{base_url}/wp-json/wp/v2/posts",
            {
                "tags": str(wp_tag_id),
                "per_page": max(3, min(int(limit) + 2, 6)),
                "_fields": "id,slug,title,link,date,tags,content",
            },
            timeout=8,
        )
    except SourceSearchUpstreamError:
        return []
    if not isinstance(payload, list):
        return []
    works: List[Dict[str, Any]] = []
    for post in payload:
        if not isinstance(post, dict):
            continue
        raw_link = str(post.get("link") or "").strip()
        if not raw_link:
            continue
        try:
            ident = validate_detail_url(raw_link, base_url=base_url, aliases=aliases)
        except SourceParseError:
            continue
        raw_title = post.get("title")
        title_rendered = raw_title.get("rendered") if isinstance(raw_title, dict) else raw_title
        clean_title = html_lib.unescape(re.sub(r"<[^>]+>", "", str(title_rendered or ""))).strip()
        tag_ids = [t for t in (post.get("tags") or []) if isinstance(t, int)]
        works.append({
            "code": ident["code"],
            "title": clean_title or ident["code"],
            "publish_time": str(post.get("date") or "")[:10],
            "detail_url": ident["url"],
            "cover_url": _extract_cover_from_wp_post(post, prefer_host_suffix=prefer_suffix),
            "tag_count": len(tag_ids) if tag_ids else 1,
        })
    return works[:limit]


class SourceSearchUpstreamError(RuntimeError):
    """Raised when the configured source site REST search is unreachable or returns HTTP error."""


def _source_policy() -> tuple[str, str]:
    base_url = str(get_setting("base_url", "https://madouqu.com") or "https://madouqu.com").strip().rstrip("/")
    aliases = str(get_setting("source_url_aliases", "madouqu.com,www.madouqu.com") or "")
    return base_url, aliases


def _validate_tag_url(tag_url: str, *, base_url: str, aliases: str) -> str:
    raw = str(tag_url or "").strip()
    if not raw:
        raise ValueError("缺少有效的演员标签地址")
    parsed = urlsplit(raw)
    allowed = source_host_aliases(base_url, aliases)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not host or host not in allowed:
        raise ValueError("演员标签地址不属于当前配置的来源站点")
    if parsed.username or parsed.password:
        raise ValueError("演员标签地址不能包含凭据")
    if "/tag/" not in (parsed.path or "").lower():
        raise ValueError("演员标签地址格式无效")
    return canonical_source_url(raw, base_url, aliases)


def code_slug_variants(query: str) -> List[str]:
    """Build normalized WordPress post slug probes when query looks like a video code."""
    text = str(query or "").strip().lower()
    if not text or not _CODE_QUERY_RE.fullmatch(text):
        return []
    variants: List[str] = [text]
    no_hyphen = text.replace("-", "")
    if no_hyphen and no_hyphen not in variants:
        variants.append(no_hyphen)
    m = _ALPHA_NUM_SPLIT_RE.match(text)
    if m:
        prefix, digits, suffix = m.group(1), m.group(2), m.group(3)
        hyphenated = f"{prefix}-{digits}{suffix}"
        if hyphenated not in variants:
            variants.append(hyphenated)
    return variants[:4]


def _wp_get_json(scraper: MadouScraper, endpoint: str, params: Dict[str, Any], *, timeout: int = 15) -> Any:
    try:
        response = scraper.session.get(
            endpoint,
            params=params,
            headers={"Accept": "application/json"},
            proxies=proxy_map(),
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        detail = f"HTTP {status}" if status else "网络连接超时或不可达"
        raise SourceSearchUpstreamError(f"原站搜索请求失败（{detail}）") from None
    except ValueError as exc:
        raise SourceSearchUpstreamError("原站搜索返回格式异常") from exc


def search_source_actors(q: str, *, limit: int = 20, preview_limit: int = 3) -> Dict[str, Any]:
    """Query configured source site WP REST tags API and annotate local state, covers & recent works."""
    keyword = str(q or "").strip()
    if not keyword or len(keyword) > 80:
        raise ValueError("搜索关键词长度需在 1–80 个字符之间")
    limit = max(1, min(int(limit or 20), 50))
    preview_limit = max(0, min(int(preview_limit or 0), 5))
    base_url, aliases = _source_policy()
    scraper = MadouScraper()
    payload = _wp_get_json(
        scraper,
        f"{base_url}/wp-json/wp/v2/tags",
        {
            "search": keyword,
            "per_page": limit,
            "orderby": "count",
            "order": "desc",
            "_fields": "id,count,name,link,slug",
        },
    )
    if not isinstance(payload, list):
        raise SourceSearchUpstreamError("原站演员搜索返回格式异常")

    items: List[Dict[str, Any]] = []
    with get_db() as conn:
        local_actors = [dict(r) for r in conn.execute("SELECT * FROM actors").fetchall()]
        by_id = {a["id"]: a for a in local_actors}
        by_wp_id = {a["wordpress_tag_id"]: a for a in local_actors if a.get("wordpress_tag_id")}
        by_url = {canonical_source_url(a["tag_url"], base_url, aliases).casefold(): a for a in local_actors if a.get("tag_url")}
        by_name = {str(a["name"] or "").casefold(): a for a in local_actors}
        for row in conn.execute("SELECT actor_id, name FROM actor_source_aliases").fetchall():
            if row["actor_id"] in by_id:
                by_name.setdefault(str(row["name"] or "").casefold(), by_id[row["actor_id"]])

        counts_by_actor: Dict[int, tuple[int, int]] = {}
        for row in conn.execute(
            """SELECT COALESCE(a.canonical_actor_id, a.id) AS root_id,
                      COUNT(DISTINCT v.id) AS local_cnt,
                      COUNT(DISTINCT CASE WHEN v.in_emby=1 THEN v.id END) AS emby_cnt
               FROM actors a
               JOIN video_actors va ON va.actor_id = a.id
               JOIN videos v ON v.id = va.video_id
               GROUP BY COALESCE(a.canonical_actor_id, a.id)"""
        ).fetchall():
            counts_by_actor[int(row["root_id"])] = (int(row["local_cnt"] or 0), int(row["emby_cnt"] or 0))

        matched_root_ids: set[int] = set()
        raw_rows: List[tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            name = html_lib.unescape(str(entry.get("name") or "")).strip()
            raw_link = str(entry.get("link") or "").strip()
            if not name or not raw_link:
                continue
            try:
                canon_url = _validate_tag_url(raw_link, base_url=base_url, aliases=aliases)
            except ValueError:
                continue
            wp_id = int(entry["id"]) if isinstance(entry.get("id"), int) else None
            matched = (
                (by_wp_id.get(wp_id) if wp_id is not None else None)
                or by_url.get(canon_url.casefold())
                or by_name.get(name.casefold())
            )
            root = by_id.get(matched["canonical_actor_id"], matched) if matched and matched.get("canonical_actor_id") else matched
            if root:
                matched_root_ids.add(int(root["id"]))
            raw_rows.append(({
                "wordpress_tag_id": wp_id,
                "name": name,
                "tag_slug": str(entry.get("slug") or "").strip(),
                "tag_url": canon_url,
                "video_count": max(0, int(entry.get("count") or 0)),
            }, root))

        local_recent_by_root: Dict[int, List[Dict[str, Any]]] = {}
        if matched_root_ids:
            slots = ",".join("?" for _ in matched_root_ids)
            for row in conn.execute(
                f"""WITH v_counts AS (
                        SELECT video_id, COUNT(DISTINCT actor_id) AS actor_cnt
                        FROM video_actors
                        GROUP BY video_id
                    )
                    SELECT DISTINCT COALESCE(a.canonical_actor_id, a.id) AS root_id,
                           v.code, v.title, v.publish_time, v.detail_url, v.cover_url,
                           CASE WHEN LOWER(COALESCE(v.actor_name, '')) = LOWER(a.name) THEN 0 ELSE 1 END AS primary_rank,
                           COALESCE(vc.actor_cnt, 1) AS actor_cnt
                    FROM actors a
                    JOIN video_actors va ON va.actor_id = a.id
                    JOIN videos v ON v.id = va.video_id
                    LEFT JOIN v_counts vc ON vc.video_id = v.id
                    WHERE COALESCE(a.canonical_actor_id, a.id) IN ({slots})
                      AND (COALESCE(vc.actor_cnt, 1) <= 3 OR LOWER(COALESCE(v.actor_name, '')) = LOWER(a.name))
                    ORDER BY primary_rank ASC, actor_cnt ASC, COALESCE(v.publish_time, '') DESC, v.id DESC""",
                list(matched_root_ids),
            ).fetchall():
                rid = int(row["root_id"])
                bucket = local_recent_by_root.setdefault(rid, [])
                if len(bucket) < 3:
                    bucket.append({
                        "code": row["code"] or "",
                        "title": row["title"] or row["code"] or "",
                        "publish_time": str(row["publish_time"] or "")[:10],
                        "detail_url": row["detail_url"] or "",
                        "cover_url": row["cover_url"] or "",
                    })

        for base_item, root in raw_rows:
            local_cnt, emby_cnt = counts_by_actor.get(root["id"], (0, 0)) if root else (0, 0)
            recent_works = list(local_recent_by_root.get(root["id"], [])) if root else []
            cover_url = ""
            for w in recent_works:
                if w.get("cover_url"):
                    cover_url = w["cover_url"]
                    break
            items.append({
                **base_item,
                "exists_locally": root is not None,
                "actor_id": root["id"] if root else None,
                "canonical_name": root["name"] if root else None,
                "is_subscribed": bool(root and root.get("is_subscribed")),
                "subscription_start_date": root.get("subscription_start_date") if root else None,
                "local_video_count": local_cnt,
                "emby_video_count": emby_cnt,
                "cover_url": cover_url,
                "recent_works": recent_works,
            })

    # For top `preview_limit` live search hits, always prefer authoritative remote WP posts
    # for that exact tag (preferring solo-tag works for the cover) so legacy local video_actors
    # pollution can never show another actor's cover or works.
    fetched = 0
    for item in items:
        if fetched >= preview_limit:
            break
        wp_id = item.get("wordpress_tag_id")
        if not wp_id or item.get("video_count", 0) <= 0:
            continue
        fetched += 1
        remote_works = _fetch_remote_actor_recent_works(scraper, base_url, aliases, wp_id, limit=3)
        if remote_works:
            solo_cover = next((w["cover_url"] for w in remote_works if w.get("cover_url") and w.get("tag_count", 1) <= 1), "")
            any_cover = next((w["cover_url"] for w in remote_works if w.get("cover_url")), "")
            item["recent_works"] = [
                {k: v for k, v in w.items() if k != "tag_count"}
                for w in remote_works
            ]
            if solo_cover or any_cover:
                item["cover_url"] = solo_cover or any_cover

    return {"success": True, "query": keyword, "items": items, "total": len(items)}


def _normalize_start_date(raw_date: Optional[str]) -> str:
    raw = str(raw_date or "today").strip()
    if raw == "today":
        return datetime.now().strftime("%Y-%m-%d")
    if raw in {"30_days", "30d"}:
        return (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    if raw in {"90_days", "90d"}:
        return (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    if raw == "all":
        return "all"
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("关注起始日期格式应为 YYYY-MM-DD") from exc
    if parsed > date.today():
        raise ValueError("关注起始日期不能晚于今天")
    return parsed.isoformat()


def import_and_subscribe_actor(
    *,
    name: str,
    tag_url: str,
    wordpress_tag_id: Optional[int] = None,
    tag_slug: str = "",
    video_count: int = 0,
    subscribe: bool = True,
    start_date: str = "today",
    backfill_history: bool = False,
) -> Dict[str, Any]:
    """Validate and upsert a remote source actor, optionally subscribing and queuing sync."""
    clean_name = html_lib.unescape(str(name or "")).strip()
    if not clean_name or len(clean_name) > 120:
        raise ValueError("演员名称无效")
    base_url, aliases = _source_policy()
    canon_url = _validate_tag_url(tag_url, base_url=base_url, aliases=aliases)
    start_date_val = _normalize_start_date(start_date) if subscribe else None
    now = datetime.now().isoformat()

    backfill_jobs: List[Dict[str, Any]] = []
    queued_jobs: List[Dict[str, Any]] = []
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = None
        if isinstance(wordpress_tag_id, int) and wordpress_tag_id > 0:
            existing = conn.execute("SELECT * FROM actors WHERE wordpress_tag_id = ?", (wordpress_tag_id,)).fetchone()
        if not existing:
            existing = conn.execute("SELECT * FROM actors WHERE tag_url = ? OR name = ?", (canon_url, clean_name)).fetchone()

        if existing:
            conn.execute(
                """UPDATE actors
                   SET tag_url = COALESCE(NULLIF(?, ''), tag_url),
                       wordpress_tag_id = COALESCE(?, wordpress_tag_id),
                       tag_slug = COALESCE(NULLIF(?, ''), tag_slug),
                       video_count = MAX(COALESCE(video_count, 0), ?)
                   WHERE id = ?""",
                (canon_url, wordpress_tag_id if isinstance(wordpress_tag_id, int) and wordpress_tag_id > 0 else None,
                 str(tag_slug or "").strip(), max(0, int(video_count or 0)), existing["id"]),
            )
            actor_id = existing["id"]
        else:
            actor_id = conn.execute(
                """INSERT INTO actors (name, tag_url, wordpress_tag_id, tag_slug, video_count, is_subscribed, discovered_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (
                    clean_name,
                    canon_url,
                    wordpress_tag_id if isinstance(wordpress_tag_id, int) and wordpress_tag_id > 0 else None,
                    str(tag_slug or "").strip(),
                    max(0, int(video_count or 0)),
                    now,
                ),
            ).lastrowid

        root = resolve_actor(conn, actor_id=actor_id)
        sources = group_members(conn, root["id"])
        canonical_name = root["name"]
        if subscribe:
            conn.execute(
                "UPDATE actors SET is_subscribed = 1, subscription_start_date = ? WHERE id = ? OR canonical_actor_id = ?",
                (start_date_val, root["id"], root["id"]),
            )
            for source in sources:
                src_name = source["name"]
                if backfill_history:
                    backfill_jobs.append({
                        **enqueue_background_job(
                            "backfill_actor",
                            {"name": src_name, "transfer_history": True},
                            dedupe_key=f"backfill_actor:{src_name}",
                            conn=conn,
                        ),
                        "name": src_name,
                    })
                if get_setting("sync_on_subscribe", "true").lower() == "true":
                    queued_jobs.append({
                        **enqueue_background_job(
                            "sync_actor",
                            {"name": src_name, "max_pages": int(get_setting("max_pages_per_actor", "5")), "automatic": True},
                            dedupe_key=f"sync_actor:{src_name}",
                            conn=conn,
                        ),
                        "name": src_name,
                    })
        conn.commit()
        actor_row = dict(conn.execute("SELECT * FROM actors WHERE id = ?", (root["id"],)).fetchone())

    backfill_job = backfill_jobs[0] if backfill_jobs else None
    queued_job = queued_jobs[0] if queued_jobs else None
    if subscribe:
        log_event("INFO", f"通过原站搜索关注艺人: {canonical_name} (起始范围: {start_date_val})", "subscription")
        Notifier.send_subscription_changed(
            canonical_name,
            True,
            start_date_val,
            backfill_queued=bool(backfill_job),
            sync_queued=bool(queued_job),
        )
    else:
        log_event("INFO", f"通过原站搜索收录艺人: {canonical_name}", "subscription")

    return {
        "success": True,
        "actor": actor_row,
        "name": canonical_name,
        "is_subscribed": int(actor_row.get("is_subscribed") or 0),
        "subscription_start_date": actor_row.get("subscription_start_date"),
        "job_id": queued_job["id"] if queued_job else None,
        "backfill_job_id": backfill_job["id"] if backfill_job else None,
    }


def search_source_videos(q: str, *, limit: int = 20) -> Dict[str, Any]:
    """Dual-mode WP REST video search: exact code/slug probe first, then keyword search."""
    keyword = str(q or "").strip()
    if not keyword or len(keyword) > 100:
        raise ValueError("搜索关键词长度需在 1–100 个字符之间")
    limit = max(1, min(int(limit or 20), 30))
    base_url, aliases = _source_policy()
    scraper = MadouScraper()
    endpoint = f"{base_url}/wp-json/wp/v2/posts"

    merged_posts: List[tuple[bool, Dict[str, Any]]] = []
    seen_ids: set[Any] = set()

    slugs = code_slug_variants(keyword)
    if slugs:
        exact_payload = _wp_get_json(
            scraper,
            endpoint,
            {
                "slug": ",".join(slugs),
                "per_page": min(limit, 10),
                "_fields": "id,slug,title,link,date,tags,categories,content",
            },
        )
        if isinstance(exact_payload, list):
            for post in exact_payload:
                if isinstance(post, dict) and post.get("id") not in seen_ids:
                    seen_ids.add(post.get("id"))
                    merged_posts.append((True, post))

    search_payload = _wp_get_json(
        scraper,
        endpoint,
        {
            "search": keyword,
            "per_page": limit,
            "_fields": "id,slug,title,link,date,tags,categories,content",
        },
    )
    if isinstance(search_payload, list):
        for post in search_payload:
            if isinstance(post, dict) and post.get("id") not in seen_ids:
                seen_ids.add(post.get("id"))
                merged_posts.append((False, post))

    merged_posts = merged_posts[:limit]

    # Resolve tag IDs from local actors first, then 1 single batch lookup for unknown IDs.
    all_tag_ids: set[int] = set()
    for _, post in merged_posts:
        for tid in post.get("tags") or []:
            if isinstance(tid, int) and tid > 0:
                all_tag_ids.add(tid)

    tag_name_map: Dict[int, str] = {}
    with get_db() as conn:
        if all_tag_ids:
            slots = ",".join("?" for _ in all_tag_ids)
            for row in conn.execute(
                f"SELECT wordpress_tag_id, name FROM actors WHERE wordpress_tag_id IN ({slots})",
                list(all_tag_ids),
            ).fetchall():
                tag_name_map[int(row["wordpress_tag_id"])] = row["name"]

        unknown_ids = sorted(tid for tid in all_tag_ids if tid not in tag_name_map)
        if unknown_ids:
            try:
                tag_payload = _wp_get_json(
                    scraper,
                    f"{base_url}/wp-json/wp/v2/tags",
                    {
                        "include": ",".join(str(tid) for tid in unknown_ids[:100]),
                        "per_page": 100,
                        "_fields": "id,name,link",
                    },
                    timeout=10,
                )
                if isinstance(tag_payload, list):
                    for t in tag_payload:
                        if isinstance(t, dict) and isinstance(t.get("id"), int):
                            tname = html_lib.unescape(str(t.get("name") or "")).strip()
                            if tname:
                                tag_name_map[t["id"]] = tname
            except SourceSearchUpstreamError:
                pass

        # Prepare items and cross-reference local videos in one query
        parsed_candidates: List[Dict[str, Any]] = []
        codes_to_lookup: set[str] = set()
        urls_to_lookup: set[str] = set()
        for exact, post in merged_posts:
            raw_link = str(post.get("link") or "").strip()
            if not raw_link:
                continue
            try:
                ident = validate_detail_url(raw_link, base_url=base_url, aliases=aliases)
            except SourceParseError:
                continue
            raw_title = post.get("title")
            title_rendered = raw_title.get("rendered") if isinstance(raw_title, dict) else raw_title
            clean_title = html_lib.unescape(re.sub(r"<[^>]+>", "", str(title_rendered or ""))).strip()
            pub_date = str(post.get("date") or "")[:10]
            actors = [
                tag_name_map[tid]
                for tid in (post.get("tags") or [])
                if isinstance(tid, int) and tid in tag_name_map
            ]
            codes_to_lookup.add(ident["code"])
            urls_to_lookup.add(ident["url"])
            base_host = (urlsplit(base_url).hostname or "").lower()
            prefer_suffix = ".".join(base_host.split(".")[-2:]) if "." in base_host else base_host
            parsed_candidates.append({
                "code": ident["code"],
                "title": clean_title or ident["code"],
                "detail_url": ident["url"],
                "publish_time": pub_date,
                "actors": actors,
                "exact_code_match": exact,
                "remote_cover_url": _extract_cover_from_wp_post(post, prefer_host_suffix=prefer_suffix),
            })

        local_by_code: Dict[str, Dict[str, Any]] = {}
        local_by_url: Dict[str, Dict[str, Any]] = {}
        if codes_to_lookup or urls_to_lookup:
            c_list = sorted(codes_to_lookup)
            u_list = sorted(urls_to_lookup)
            clauses = []
            params: List[Any] = []
            if c_list:
                clauses.append(f"code IN ({','.join('?' for _ in c_list)})")
                params.extend(c_list)
            if u_list:
                clauses.append(f"detail_url IN ({','.join('?' for _ in u_list)})")
                params.extend(u_list)
            for row in conn.execute(
                f"SELECT code, detail_url, in_emby, download_status, mdc_status, cover_url FROM videos WHERE {' OR '.join(clauses)}",
                params,
            ).fetchall():
                d = dict(row)
                local_by_code[str(d["code"]).casefold()] = d
                if d.get("detail_url"):
                    local_by_url[str(d["detail_url"]).casefold()] = d

    results: List[Dict[str, Any]] = []
    for cand in parsed_candidates:
        remote_cover = cand.pop("remote_cover_url", "")
        local = local_by_code.get(cand["code"].casefold()) or local_by_url.get(cand["detail_url"].casefold())
        results.append({
            **cand,
            "in_local": local is not None,
            "local_code": local["code"] if local else None,
            "in_emby": bool(local and local.get("in_emby")),
            "download_status": (local.get("download_status") or "pending") if local else "none",
            "mdc_status": (local.get("mdc_status") or "none") if local else "none",
            "cover_url": ((local.get("cover_url") or "") if local else "") or remote_cover,
        })

    return {"success": True, "query": keyword, "items": results, "total": len(results)}


def import_source_video(detail_url: str, *, auto_push: bool = False) -> Dict[str, Any]:
    """Fetch, verify, and persist a single source film; optionally submit CD2 transfer safely."""
    base_url, aliases = _source_policy()
    try:
        ident = validate_detail_url(detail_url, base_url=base_url, aliases=aliases)
    except SourceParseError as exc:
        raise ValueError(f"作品详情地址不受信任或格式无效（{exc.reason}）") from exc
    canonical_url = ident["url"]
    expected_code = ident["code"]

    with get_db() as conn:
        existing = conn.execute(
            "SELECT * FROM videos WHERE code = ? OR detail_url = ?",
            (expected_code, canonical_url),
        ).fetchone()
    existed_before = existing is not None

    scraper = MadouScraper()
    detail = scraper.fetch_video_detail(canonical_url, supplement_magnet=True)
    if (
        not detail
        or str(detail.get("code", "")).casefold() != expected_code.casefold()
        or detail.get("parser_version") != PARSER_VERSION
        or not isinstance(detail.get("identity"), dict)
        or not detail["identity"].get("verified")
    ):
        raise SourceSearchUpstreamError("无法从原站获取或校验该影片详情页，请稍后重试")

    persist_verified_video(detail, existing=existing, ensure_unsubscribed_actors=True)
    with get_db() as conn:
        video = dict(conn.execute("SELECT * FROM videos WHERE code = ?", (detail["code"],)).fetchone())
        links = source_links(conn, video["code"])

    pushed = False
    push_result: Optional[Dict[str, Any]] = None
    push_skipped_reason = ""

    if auto_push:
        if video.get("in_emby"):
            push_skipped_reason = "该影片已在 Emby 入库，跳过重复转存"
        elif video.get("mdc_status") == "duplicate_covered":
            push_skipped_reason = "该影片已标记为重复条目，跳过转存"
        elif video.get("media_type") == "collection":
            push_skipped_reason = "该作品为多部合集，已保存元信息，请在片库或工作台手动归档"
        elif not str(video.get("magnet") or "").strip():
            push_skipped_reason = "原站页面暂未解析到可用磁力/ED2K 链接，已仅保存元信息"
        elif len(links) > 1:
            try:
                push_result = submit_resources(video["code"])
                pushed = bool(push_result.get("submitted_count", 0) > 0)
                if not pushed:
                    push_skipped_reason = push_result.get("message") or "多链接资源等待进一步核查"
            except ValueError as exc:
                push_skipped_reason = str(exc)
        else:
            cd2 = CD2Client()
            intent_dest = cd2.format_dest_folder(
                actor=video.get("actor_name") or "",
                code=video["code"],
                title=video.get("title") or video["code"],
            )
            try:
                intent = reserve_single_transfer(video, intent_dest)
            except ValueError as exc:
                push_skipped_reason = str(exc)
            else:
                if not intent["reserved"]:
                    push_skipped_reason = intent["protection_result"].get("message") or "已有活跃转存或受保护记录，跳过重复提交"
                else:
                    reservation_id = intent["task_id"]
                    try:
                        push_res = cd2.add_offline_task(
                            magnet=video["magnet"],
                            actor=video.get("actor_name") or "",
                            code=video["code"],
                            title=video.get("title") or video["code"],
                            cover_url=video.get("cover_url") or "",
                            publish_time=video.get("publish_time") or "",
                            category=video.get("category") or "",
                            detail_url=video.get("detail_url") or "",
                        )
                    except Exception:
                        with get_db() as conn:
                            conn.execute(
                                "UPDATE download_tasks SET error_message=?, updated_at=? WHERE id=? AND status='pending'",
                                ("CD2 请求结果未确认；请核查后再试", datetime.now().isoformat(), reservation_id),
                            )
                            conn.commit()
                        push_res = {"success": False, "status": "pending", "error": "CD2 请求结果未确认；请核查后再试"}
                    task_now = datetime.now().isoformat()
                    with get_db() as conn:
                        conn.execute(
                            """UPDATE download_tasks
                               SET dest_folder=?, staging_folder=?, status=?, error_message=?, external_task_id=?, updated_at=?
                               WHERE id=? AND status='pending'""",
                            (
                                push_res.get("dest_folder") or intent_dest,
                                push_res.get("staging_folder") or None,
                                push_res.get("status") or ("success" if push_res.get("success") else "failed"),
                                push_res.get("error"),
                                push_res.get("task_id"),
                                task_now,
                                reservation_id,
                            ),
                        )
                        if push_res.get("success"):
                            record_cd2_submission(conn, video["code"], reset_mdc=not bool(push_res.get("already_present")))
                        elif push_res.get("status") == "pending":
                            conn.execute(
                                "UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'",
                                (video["code"],),
                            )
                        conn.commit()
                    push_result = push_res
                    if push_res.get("success"):
                        pushed = True
                        Notifier.send_download_accepted(video, push_res)
                    else:
                        push_skipped_reason = push_res.get("error") or "CD2 转存未成功"

    with get_db() as conn:
        refreshed_video = dict(conn.execute("SELECT * FROM videos WHERE code = ?", (video["code"],)).fetchone())

    return {
        "success": True,
        "video": refreshed_video,
        "created": not existed_before,
        "pushed": pushed,
        "push_result": push_result,
        "push_skipped_reason": push_skipped_reason,
    }
