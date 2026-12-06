import requests
import urllib.request
import ssl
import certifi
import html as html_lib
import re
import time
import json
import hashlib
from datetime import datetime
from typing import List, Dict, Any, Optional
from bs4 import BeautifulSoup
from urllib.parse import urljoin, quote, unquote, urlsplit

from app.database import (
    get_db,
    get_setting,
    log_event,
    record_cd2_submission,
    sync_video_actor_links,
    sync_video_studio_links,
)
from app.cd2_client import CD2Client
from app.notifier import Notifier
from app.source_parser import parse_detail, parse_archive, validate_detail_url, validate_archive_url, SourceParseError, PARSER_VERSION
from app.source_metadata import resolve_detail_terms, load_detail_cache, save_detail_cache, transfer_metadata_matches
from app.source_urls import canonical_source_url
from app.media_classification import classify_media_title
from app.network_proxy import proxy_map, network_error_hint
from app.source_resources import extract_source_links, sync_source_links, source_links, submit_resources
from app.transfer_intent import reserve_single_transfer
from app.actor_identity import resolve_source_actor, remember_source_name, source_actor_names

class SourcePage(str):
    """String-compatible response carrying per-request identity, never shared state."""
    def __new__(cls, text, *, final_url, status_code=200):
        page = super().__new__(cls, text)
        page.final_url = final_url
        page.status_code = status_code
        return page


def _known_redirect_review(conn, existing, detail_url, *, base_url, aliases):
    """Read a work-bound cross-work source gate, never adopt the target work."""
    if existing is None:
        return False
    try:
        current = validate_detail_url(detail_url, base_url=base_url, aliases=aliases)
        stored = validate_detail_url(existing['detail_url'], base_url=base_url, aliases=aliases)
        if (current['url'].casefold() != stored['url'].casefold()
                or str(existing['code'] or '').casefold() != current['code'].casefold()):
            return False
        check = conn.execute('SELECT state,final_url FROM source_page_checks WHERE video_id=?',
                             (existing['id'],)).fetchone()
        if not check or check['state'] not in {'redirect', 'redirect_conflict'}:
            return False
        target = validate_detail_url(check['final_url'], base_url=base_url, aliases=aliases)
        return target['code'].casefold() != current['code'].casefold()
    except SourceParseError:
        return False


def persist_verified_video(
    video_info: Dict[str, Any],
    *,
    existing=None,
    ensure_unsubscribed_actors: bool = False,
) -> Optional[int]:
    """Persist a verified scraped detail record into videos, actors, links, and detail cache."""
    now = datetime.now().isoformat()
    with get_db() as conn:
        if ensure_unsubscribed_actors:
            base_url = get_setting("base_url", "https://madouqu.com").rstrip("/")
            aliases = get_setting("source_url_aliases", "madouqu.com,www.madouqu.com")
            for tag in video_info.get("raw_actor_tags") or []:
                if not isinstance(tag, dict):
                    continue
                t_name = str(tag.get("name") or "").strip()
                t_url = str(tag.get("url") or "").strip()
                if not t_name or not t_url:
                    continue
                canon_url = canonical_source_url(t_url, base_url, aliases)
                if not canon_url:
                    continue
                wp_id = tag.get("wordpress_tag_id")
                conn.execute(
                    """INSERT INTO actors (name, tag_url, wordpress_tag_id, is_subscribed, discovered_at)
                       VALUES (?, ?, ?, 0, ?)
                       ON CONFLICT(name) DO NOTHING""",
                    (t_name, canon_url, int(wp_id) if isinstance(wp_id, int) and wp_id > 0 else None, now),
                )
        conn.execute(
            """
            INSERT INTO videos (
                code, title, detail_url, actor_name, cover_url, publish_time, category,
                magnet, source, byte_muse_data, media_type, collection_count,
                download_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                title = CASE WHEN videos.source='manual' THEN videos.title ELSE excluded.title END,
                actor_name = CASE WHEN videos.source='manual' OR excluded.actor_name='' THEN videos.actor_name ELSE excluded.actor_name END,
                cover_url = CASE WHEN videos.source='manual' OR excluded.cover_url='' THEN videos.cover_url ELSE excluded.cover_url END,
                publish_time = CASE WHEN videos.source='manual' OR excluded.publish_time='' THEN videos.publish_time ELSE excluded.publish_time END,
                category = CASE WHEN videos.source='manual' OR excluded.category='' THEN videos.category ELSE excluded.category END,
                magnet = CASE WHEN videos.source = 'manual' THEN videos.magnet WHEN excluded.magnet != '' THEN excluded.magnet ELSE videos.magnet END,
                source = CASE WHEN videos.source = 'manual' THEN videos.source WHEN excluded.magnet != '' THEN excluded.source ELSE videos.source END,
                byte_muse_data = CASE WHEN videos.source='manual' THEN videos.byte_muse_data ELSE COALESCE(excluded.byte_muse_data, videos.byte_muse_data) END,
                media_type = CASE WHEN videos.source='manual' OR videos.resource_staging_folder IS NOT NULL THEN videos.media_type ELSE excluded.media_type END,
                collection_count = CASE WHEN videos.source='manual' OR videos.resource_staging_folder IS NOT NULL THEN videos.collection_count ELSE excluded.collection_count END,
                updated_at = excluded.updated_at
            """,
            (
                video_info["code"], video_info["title"], video_info["detail_url"],
                video_info["actor_name"], video_info["cover_url"], video_info["publish_time"],
                video_info["category"], video_info["magnet"], video_info["source"],
                video_info.get("byte_muse_data"), video_info.get("media_type", "movie"),
                video_info.get("collection_count"), now, now,
            ),
        )
        video_row = conn.execute("SELECT id FROM videos WHERE code = ?", (video_info["code"],)).fetchone()
        video_id = video_row["id"] if video_row else None
        save_detail_cache(conn, video_id, video_info)
        if not (existing and existing["source"] == "manual"):
            sync_source_links(conn, video_id, video_info.get("source_links") or [video_info.get("magnet") or ""])
            actor_names_for_video = video_info.get("actor_names") or ([video_info["actor_name"]] if video_info.get("actor_name") else [])
            sync_video_actor_links(
                conn,
                video_id,
                actor_names_for_video,
                primary_actor=video_info.get("actor_name") or "",
                replace=bool(actor_names_for_video),
            )
            sync_video_studio_links(
                conn,
                video_id,
                video_info.get("studio_names") or [video_info.get("category", "")],
                primary_studio=video_info.get("category", ""),
            )
        conn.commit()
    video_info["id"] = video_id
    return video_id


class MadouScraper:
    def __init__(self):
        self.session = requests.Session()
        self.update_session()

    def update_session(self):
        ua = get_setting("user_agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
        self.session.headers.update({
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        # Route proxies per request so runtime edits are picked up and environment
        # variables cannot override the application setting.
        self.session.proxies = {}

    def _get(self, url: str, timeout: int = 15) -> Optional[str]:
        delay = float(get_setting("request_delay", "0.5"))
        if delay > 0:
            time.sleep(delay)

        ua = get_setting("user_agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
        headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

        proxies = proxy_map()
        request_error = None
        base_url = get_setting("base_url", "https://madouqu.com").rstrip("/")
        aliases = get_setting("source_url_aliases", "madouqu.com,www.madouqu.com")
        path = urlsplit(url).path
        expected = None
        validator = None
        if path.startswith("/video/tag/"):
            validator = validate_archive_url
        elif path.startswith("/video/"):
            validator = validate_detail_url
        if validator:
            try:
                expected = validator(url, base_url=base_url, aliases=aliases)
            except SourceParseError:
                return None

        def redirect_allowed(target):
            if not validator:
                return urlsplit(target).hostname == urlsplit(url).hostname
            try:
                candidate = validator(target, base_url=base_url, aliases=aliases)
                keys = ("code",) if "code" in expected else ("tag_slug", "page_number")
                return all(str(candidate[key]).casefold() == str(expected[key]).casefold() for key in keys)
            except (SourceParseError, ValueError):
                return False

        # Redirects must pass the same work/archive identity before being requested.
        try:
            current = url
            for _ in range(4):
                resp = self.session.get(current, headers=headers, timeout=timeout,
                                        proxies=proxies, allow_redirects=False)
                if resp.status_code == 200:
                    return SourcePage(resp.text, final_url=resp.url if isinstance(resp.url, str) and resp.url else current)
                if resp.status_code == 404:
                    return None
                if resp.status_code in {301, 302, 303, 307, 308}:
                    target = urljoin(current, resp.headers.get("Location", ""))
                    if not redirect_allowed(target) or target == current:
                        return None
                    current = target
                    continue
                break
            else:
                return None
        except Exception as err:
            request_error = err

        # urllib cannot speak SOCKS. Never silently fall back to a direct request.
        if proxies and proxies["https"].startswith(("socks5://", "socks5h://")):
            reason = network_error_hint(request_error) if request_error else "来源返回非成功状态"
            log_event("ERROR", f"请求异常: {url} -> {reason}", "scraper")
            return None

        # 备选使用 urllib.request
        try:
            ctx = ssl.create_default_context(cafile=certifi.where())
            proxy = proxies.get("https", "")
            class CheckedRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    if not redirect_allowed(newurl):
                        raise ValueError("来源重定向身份不一致")
                    return super().redirect_request(req, fp, code, msg, headers, newurl)
            handlers = [urllib.request.HTTPSHandler(context=ctx), CheckedRedirect()]
            if proxy:
                handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                if resp.status == 200:
                    return SourcePage(resp.read().decode("utf-8", errors="ignore"), final_url=resp.geturl() if isinstance(resp.geturl(), str) else url)
                return None
        except Exception as e:
            log_event("ERROR", f"请求异常: {url} -> {network_error_hint(e)}", "scraper")
            return None

    def _fetch_actor_tags_rest(self, base_url: str, source_aliases: str) -> Dict[str, Any]:
        """Read the complete WordPress tag taxonomy before mutating the DB.

        The public ``/tags/`` page is a curated subset and currently omits valid
        actor archives.  WordPress REST pagination is the authoritative index we
        can exhaust deterministically.  All pages are collected in memory first
        so a mid-run failure never leaves a partial actor refresh in the DB.
        """
        endpoint = f"{base_url}/wp-json/wp/v2/tags"
        per_page = 100
        page = 1
        total_pages: Optional[int] = None
        expected_total: Optional[int] = None
        tags: List[Dict[str, Any]] = []
        delay = float(get_setting("request_delay", "0.5"))

        while True:
            if page > 1 and delay > 0:
                time.sleep(delay)
            response = self.session.get(
                endpoint,
                params={
                    "per_page": per_page,
                    "page": page,
                    "_fields": "id,count,name,link,slug",
                },
                headers={"Accept": "application/json"},
                proxies=proxy_map(),
                timeout=20,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise ValueError("WordPress 标签接口返回格式异常")

            if page == 1:
                try:
                    total_pages = max(1, int(response.headers.get("X-WP-TotalPages", "1")))
                    expected_total = max(0, int(response.headers.get("X-WP-Total", "0")))
                except (TypeError, ValueError):
                    total_pages = None
                    expected_total = None
                if total_pages is not None and total_pages > 1000:
                    raise ValueError("WordPress 标签页数异常")

            for item in payload:
                if not isinstance(item, dict):
                    continue
                name = html_lib.unescape(str(item.get("name") or "")).strip()
                link = str(item.get("link") or "").strip()
                if not name or not link:
                    continue
                try:
                    count = max(0, int(item.get("count") or 0))
                except (TypeError, ValueError):
                    count = 0
                try:
                    wordpress_tag_id = int(item.get("id"))
                except (TypeError, ValueError):
                    wordpress_tag_id = None
                tags.append({
                    "name": name,
                    "tag_url": canonical_source_url(link, base_url, source_aliases),
                    "count": count,
                    "wordpress_tag_id": wordpress_tag_id,
                    "tag_slug": str(item.get("slug") or "").strip(),
                    "latest_video_title": "",
                    "latest_video_url": "",
                })

            if total_pages is not None:
                if page >= total_pages:
                    break
            elif len(payload) < per_page:
                break
            page += 1

        # Duplicate display names would collide with the local actor key. Keep
        # the entry with the highest post count and preserve deterministic order.
        deduped: Dict[str, Dict[str, Any]] = {}
        for tag in tags:
            previous = deduped.get(tag["name"])
            if previous is None or tag["count"] > previous["count"]:
                deduped[tag["name"]] = tag
        result = list(deduped.values())
        if expected_total and len(tags) < expected_total:
            raise ValueError(f"WordPress 标签接口仅返回 {len(tags)}/{expected_total} 条")
        return {
            "tags": result,
            "pages": page,
            "reported_total": expected_total,
            "source": "wordpress_rest",
        }

    def _fetch_actor_tags_html(self, base_url: str, source_aliases: str) -> Dict[str, Any]:
        """Compatibility fallback for sites where the WordPress API is disabled."""
        tags_url = f"{base_url}/tags/"
        html = self._get(tags_url)
        if not html:
            raise RuntimeError("获取标签页面失败")
        pattern = r"<li><a class=name href=([^\s>]+)[^>]*>(.*?)</a><small>&times;(\d+)</small>(?:<p><a class=tit href=([^\s>]+)[^>]*>(.*?)</a></p>)?</li>"
        matches = re.findall(pattern, html)
        tags = []
        for href, name, count_str, post_href, post_title in matches:
            tags.append({
                "name": html_lib.unescape(name).strip(),
                "tag_url": canonical_source_url(href.strip(), base_url, source_aliases),
                "count": int(count_str) if count_str.isdigit() else 0,
                "wordpress_tag_id": None,
                "tag_slug": "",
                "latest_video_title": html_lib.unescape(post_title).strip() if post_title else "",
                "latest_video_url": canonical_source_url(
                    post_href.strip(), base_url, source_aliases,
                ) if post_href else "",
            })
        return {"tags": tags, "pages": 1, "reported_total": len(tags), "source": "html_fallback"}

    def _fetch_studios_rest(self, base_url: str) -> Dict[str, Any]:
        """Read the complete hierarchical WordPress category taxonomy.

        Madouqu uses categories for studios/labels and tags for actors. The
        complete REST pass is collected before any write so a transient error
        never replaces the local catalog with a partial category list.
        """
        endpoint = f"{base_url}/wp-json/wp/v2/categories"
        per_page = 100
        page = 1
        total_pages: Optional[int] = None
        expected_total: Optional[int] = None
        studios: List[Dict[str, Any]] = []
        delay = float(get_setting("request_delay", "0.5"))

        while True:
            if page > 1 and delay > 0:
                time.sleep(delay)
            response = self.session.get(
                endpoint,
                params={
                    "per_page": per_page,
                    "page": page,
                    "_fields": "id,count,name,link,slug,parent",
                },
                headers={"Accept": "application/json"},
                proxies=proxy_map(),
                timeout=20,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise ValueError("WordPress 分类接口返回格式异常")

            if page == 1:
                try:
                    total_pages = max(1, int(response.headers.get("X-WP-TotalPages", "1")))
                    expected_total = max(0, int(response.headers.get("X-WP-Total", "0")))
                except (TypeError, ValueError):
                    total_pages = None
                    expected_total = None
                if total_pages is not None and total_pages > 1000:
                    raise ValueError("WordPress 分类页数异常")

            for item in payload:
                if not isinstance(item, dict):
                    continue
                name = html_lib.unescape(str(item.get("name") or "")).strip()
                if not name:
                    continue
                try:
                    category_id = int(item.get("id"))
                except (TypeError, ValueError):
                    category_id = None
                try:
                    parent_id = max(0, int(item.get("parent") or 0))
                except (TypeError, ValueError):
                    parent_id = 0
                try:
                    count = max(0, int(item.get("count") or 0))
                except (TypeError, ValueError):
                    count = 0
                studios.append({
                    "name": name,
                    "slug": str(item.get("slug") or "").strip(),
                    "source_url": urljoin(base_url + "/", str(item.get("link") or "").strip()),
                    "wordpress_category_id": category_id,
                    "wordpress_parent_id": parent_id,
                    "source_video_count": count,
                })

            if total_pages is not None:
                if page >= total_pages:
                    break
            elif len(payload) < per_page:
                break
            page += 1

        if expected_total and len(studios) < expected_total:
            raise ValueError(f"WordPress 分类接口仅返回 {len(studios)}/{expected_total} 条")
        return {
            "studios": studios,
            "pages": page,
            "reported_total": expected_total,
            "source": "wordpress_rest",
        }

    def fetch_all_studios(self) -> Dict[str, Any]:
        """Synchronize the complete studio taxonomy without deleting history."""
        base_url = get_setting("base_url", "https://madouqu.com").rstrip("/")
        log_event("INFO", "开始通过 WordPress REST API 同步完整厂牌目录", "scraper")
        try:
            fetched = self._fetch_studios_rest(base_url)
        except Exception as exc:
            log_event("ERROR", f"厂牌目录同步失败: {type(exc).__name__}: {exc}", "scraper")
            return {"success": False, "error": str(exc), "source": "wordpress_rest"}

        now = datetime.now().isoformat()
        new_count = 0
        updated_count = 0
        new_names: List[str] = []
        with get_db() as conn:
            cursor = conn.cursor()
            baseline_import = cursor.execute(
                "SELECT COUNT(*) FROM studios WHERE wordpress_category_id IS NOT NULL"
            ).fetchone()[0] == 0
            for studio in fetched["studios"]:
                category_id = studio.get("wordpress_category_id")
                row = None
                if category_id is not None:
                    row = cursor.execute(
                        "SELECT id, name FROM studios WHERE wordpress_category_id = ?",
                        (category_id,),
                    ).fetchone()
                if row is None:
                    row = cursor.execute(
                        "SELECT id, name FROM studios WHERE name = ?", (studio["name"],)
                    ).fetchone()

                if row:
                    target_name = studio["name"]
                    if row["name"] != target_name:
                        collision = cursor.execute(
                            "SELECT id FROM studios WHERE name = ? AND id != ?",
                            (target_name, row["id"]),
                        ).fetchone()
                        if collision:
                            target_name = row["name"]
                    cursor.execute(
                        """UPDATE studios SET name = ?, slug = ?, source_url = ?,
                           wordpress_category_id = COALESCE(?, wordpress_category_id),
                           wordpress_parent_id = ?, source_video_count = ?,
                           last_seen_at = ?, updated_at = ? WHERE id = ?""",
                        (
                            target_name,
                            studio["slug"],
                            studio["source_url"],
                            category_id,
                            studio["wordpress_parent_id"],
                            studio["source_video_count"],
                            now,
                            now,
                            row["id"],
                        ),
                    )
                    updated_count += 1
                else:
                    cursor.execute(
                        """INSERT INTO studios(
                           name, slug, source_url, wordpress_category_id,
                           wordpress_parent_id, source_video_count, last_seen_at,
                           discovered_at, created_at, updated_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            studio["name"],
                            studio["slug"],
                            studio["source_url"],
                            category_id,
                            studio["wordpress_parent_id"],
                            studio["source_video_count"],
                            now,
                            None if baseline_import else now,
                            now,
                            now,
                        ),
                    )
                    new_count += 1
                    new_names.append(studio["name"])
            conn.commit()

        log_event(
            "INFO",
            f"厂牌目录同步完成: 共 {len(fetched['studios'])} 条，新增 {new_count} 条，"
            f"更新 {updated_count} 条，分页 {fetched['pages']} 页",
            "scraper",
        )
        return {
            "success": True,
            "total": len(fetched["studios"]),
            "new": new_count,
            "updated": updated_count,
            "new_names": new_names[:20],
            "pages": fetched["pages"],
            "reported_total": fetched.get("reported_total"),
            "source": fetched["source"],
            "complete": True,
        }

    def fetch_all_actors(self) -> Dict[str, Any]:
        """Synchronize every WordPress tag archive into the local actor index.

        A complete REST pass is intentionally used instead of fetching only the
        first page: WordPress sorts terms independently from creation time, so a
        newly created actor tag can appear on any of the 24+ pages.  The public
        ``/tags/`` index is fetched separately only to mark its curated/high-
        frequency subset; failure of that optional lookup never blocks complete
        actor discovery.
        """
        base_url = get_setting("base_url", "https://madouqu.com").rstrip("/")
        source_aliases = get_setting("source_url_aliases", "madouqu.com,www.madouqu.com")
        rest_url = f"{base_url}/wp-json/wp/v2/tags"
        log_event("INFO", f"开始通过 WordPress REST API 同步完整标签库: {rest_url}", "scraper")

        featured_names: Optional[set[str]] = None
        featured_complete = False
        try:
            fetched = self._fetch_actor_tags_rest(base_url, source_aliases)
            try:
                featured = self._fetch_actor_tags_html(base_url, source_aliases)
                featured_names = {
                    str(tag.get("name") or "").strip()
                    for tag in featured.get("tags", [])
                    if str(tag.get("name") or "").strip()
                }
                featured_complete = True
            except Exception as featured_exc:
                log_event(
                    "WARNING",
                    f"完整标签已同步，但高频标签索引读取失败 ({type(featured_exc).__name__})；保留上次分层",
                    "scraper",
                )
        except Exception as exc:
            # Keep the existing deployment usable if a mirror disables wp-json,
            # but make the reduced coverage explicit in both logs and result.
            log_event(
                "WARNING",
                f"WordPress REST 标签同步失败 ({type(exc).__name__})，回退 /tags/ 精选列表",
                "scraper",
            )
            try:
                fetched = self._fetch_actor_tags_html(base_url, source_aliases)
                featured_names = {
                    str(tag.get("name") or "").strip()
                    for tag in fetched.get("tags", [])
                    if str(tag.get("name") or "").strip()
                }
                featured_complete = True
            except Exception as fallback_exc:
                return {
                    "success": False,
                    "error": f"完整标签接口及页面回退均失败: {type(fallback_exc).__name__}",
                    "total": 0,
                    "new": 0,
                    "updated": 0,
                    "complete": False,
                }

        tags = [tag for tag in fetched["tags"] if tag.get("name") and tag.get("tag_url")]
        now = datetime.now().isoformat()
        new_count = 0
        updated_count = 0
        new_names: List[str] = []

        actor_warnings: List[str] = []
        with get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            cursor = conn.cursor()
            # A legacy installation may already contain the curated /tags/
            # subset but no stable WordPress term identities. Treat the first
            # REST identity backfill as the baseline, otherwise thousands of
            # long-tail terms would be mislabeled as recently discovered.
            baseline_import = cursor.execute(
                "SELECT COUNT(*) FROM actors WHERE wordpress_tag_id IS NOT NULL"
            ).fetchone()[0] == 0
            for tag in tags:
                name = tag["name"]
                wordpress_tag_id = tag.get("wordpress_tag_id")
                row = None
                if wordpress_tag_id is not None:
                    row = cursor.execute(
                        "SELECT id, name, is_featured, wordpress_tag_id FROM actors WHERE wordpress_tag_id = ?",
                        (wordpress_tag_id,),
                    ).fetchone()
                if row is None:
                    try:
                        row = resolve_source_actor(conn, name=name)
                    except LookupError:
                        row = None
                    if (row and wordpress_tag_id is not None and row.get('wordpress_tag_id') is not None
                            and row['wordpress_tag_id'] != wordpress_tag_id):
                        actor_warnings.append(f'来源名称与另一 WordPress 标签冲突，保留现有关联: {name}')
                        continue

                featured_value = (
                    1 if featured_names is not None and name in featured_names else
                    0 if featured_names is not None else
                    int(row["is_featured"] or 0) if row is not None else
                    (1 if int(tag.get("count") or 0) >= 5 else 0)
                )

                if row:
                    actor_id = int(row["id"])
                    stored_name = str(row["name"])
                    target_name = stored_name
                    if stored_name != name:
                        try:
                            collision = resolve_source_actor(conn, name=name)
                        except LookupError:
                            collision = None
                        if collision is None or collision['id'] == actor_id:
                            # Preserve original page attribution and compatibility-only
                            # rows before the stable WordPress tag changes its name.
                            for old_name in source_actor_names(conn, actor_id):
                                cursor.execute('''INSERT OR IGNORE INTO video_actors(video_id,actor_id,is_primary)
                                    SELECT id,?,1 FROM videos WHERE actor_name=?''', (actor_id,old_name))
                            remember_source_name(conn, actor_id, stored_name)
                            target_name = name
                        else:
                            actor_warnings.append(
                                f"WordPress 标签改名与现有艺人重名，保留本地名称: {stored_name} -> {name}")
                    # REST taxonomy does not expose the latest article. Preserve
                    # previously scraped latest-video fields instead of blanking
                    # them on every complete refresh.
                    latest_sql = ""
                    latest_params: List[Any] = []
                    if tag.get("latest_video_title") or tag.get("latest_video_url"):
                        latest_sql = ", latest_video_title = ?, latest_video_url = ?"
                        latest_params = [
                            tag.get("latest_video_title", ""),
                            tag.get("latest_video_url", ""),
                        ]
                    cursor.execute(
                        f"""UPDATE actors SET name = ?, tag_url = ?, video_count = ?,
                            wordpress_tag_id = COALESCE(?, wordpress_tag_id),
                            tag_slug = CASE WHEN ? != '' THEN ? ELSE tag_slug END,
                            is_featured = ?, last_seen_at = ?, updated_at = ?
                            {latest_sql}
                            WHERE id = ?""",
                        [
                            target_name, tag["tag_url"], tag["count"], wordpress_tag_id,
                            tag.get("tag_slug", ""), tag.get("tag_slug", ""),
                            featured_value, now, now,
                            *latest_params, actor_id,
                        ],
                    )
                    updated_count += 1
                else:
                    cursor.execute(
                        """INSERT INTO actors (
                           name, tag_url, video_count, wordpress_tag_id, tag_slug,
                           is_featured, last_seen_at, discovered_at, latest_video_title,
                           latest_video_url, is_subscribed, created_at, updated_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                        (
                            name, tag["tag_url"], tag["count"], wordpress_tag_id,
                            tag.get("tag_slug", ""), featured_value, now,
                            None if baseline_import else now,
                            tag.get("latest_video_title", ""),
                            tag.get("latest_video_url", ""), now, now,
                        ),
                    )
                    new_count += 1
                    new_names.append(name)
            conn.commit()

        for warning in actor_warnings:
            log_event('WARNING', warning, 'scraper')
        total = len(tags)
        complete = fetched["source"] == "wordpress_rest"
        new_summary = ""
        if new_names:
            preview = "、".join(new_names[:8])
            suffix = f" 等 {len(new_names)} 位" if len(new_names) > 8 else ""
            new_summary = f"；新发现：{preview}{suffix}"
        log_event(
            "INFO",
            f"标签库同步完成: 来源 {fetched['source']}，共 {total} 条，"
            f"新增 {new_count} 条，更新 {updated_count} 条，分页 {fetched['pages']} 页"
            f"{new_summary}",
            "scraper",
        )
        return {
            "success": True,
            "total": total,
            "new": new_count,
            "updated": updated_count,
            "new_names": new_names[:20],
            "pages": fetched["pages"],
            "reported_total": fetched.get("reported_total"),
            "source": fetched["source"],
            "complete": complete,
            "featured_complete": featured_complete,
            "featured_total": len(featured_names or []),
        }

    def fetch_video_detail(self, detail_url: str, actor_hint: str = "", supplement_magnet: bool = True) -> Optional[Dict[str, Any]]:
        """Read a verified main work; archive hints never create actor relations."""
        base_url = get_setting("base_url", "https://madouqu.com").rstrip("/")
        aliases = get_setting("source_url_aliases", "madouqu.com,www.madouqu.com")
        try:
            detail_url = validate_detail_url(detail_url, base_url=base_url, aliases=aliases)["url"]
        except SourceParseError as error:
            log_event("WARNING", f"作品详情地址被拒绝: {error.reason}", "scraper")
            return None
        html = self._get(detail_url)
        if not html:
            return None
        try:
            parsed = parse_detail(html, requested_url=detail_url,
                                  final_url=getattr(html, "final_url", detail_url),
                                  base_url=base_url, aliases=aliases)
        except SourceParseError as error:
            log_event("WARNING", f"作品详情解析被拒绝: {error.reason}", "scraper")
            return None
        with get_db() as conn:
            result = resolve_detail_terms(conn, parsed)
        body = BeautifulSoup(result.pop("body_html"), "html.parser")
        links = extract_source_links(body, verified_body=True)
        media_type, collection_count = classify_media_title(result["title"])
        result.update(magnet=links[0]["magnet"] if links else "", source_links=links,
                      source="madouqu", byte_muse_data=None,
                      media_type=media_type, collection_count=collection_count,
                      source_html_sha256=hashlib.sha256(html.encode()).hexdigest())
        if actor_hint and actor_hint not in result["actor_names"]:
            result["warnings"].append("archive_actor_not_confirmed")
        return result

    def fetch_actor_videos(self, actor_name: str, max_pages: Optional[int] = None, auto_push: Optional[bool] = None, *, backfill_history: bool = False, reconcile_history: bool = False, suppress_item_notify: bool = False, push_budget_remaining: Optional[int] = None) -> Dict[str, Any]:
        """
        抓取指定演员的所有/最新视频作品，解析磁力并入库
        如果已订阅且开启 auto_push，自动推送到 CloudDrive2
        """
        with get_db() as conn:
            try:
                actor_row = resolve_source_actor(conn, name=actor_name)
            except LookupError:
                actor_row = None
            if not actor_row:
                base_url = get_setting("base_url", "https://madouqu.com").rstrip("/")
                tag_url = f"{base_url}/video/tag/{quote(actor_name)}/"
                is_sub = 0
                sub_start_date = None
            else:
                actor_name = actor_row['name']
                tag_url = canonical_source_url(
                    actor_row["tag_url"],
                    get_setting("base_url", "https://madouqu.com").rstrip("/"),
                    get_setting("source_url_aliases", "madouqu.com,www.madouqu.com"),
                )
                is_sub = actor_row["is_subscribed"]
                sub_start_date = actor_row["subscription_start_date"] if "subscription_start_date" in actor_row.keys() else None

        base_url = get_setting("base_url", "https://madouqu.com").rstrip("/")
        source_aliases = get_setting("source_url_aliases", "madouqu.com,www.madouqu.com")
        try:
            tag_url = validate_archive_url(tag_url, base_url=base_url, aliases=source_aliases)["url"]
        except SourceParseError as error:
            raise ValueError("艺人来源归档地址未确认") from error
        full_scan = backfill_history or reconcile_history
        if full_scan and not actor_row:
            raise ValueError("全量核对艺人已不存在")
        if max_pages is None:
            max_pages = int(get_setting("max_pages_per_actor", "5"))
        # None means an automatic run: resolve the current policy now and keep
        # the mode so a later unsubscribe/setting change can stop future pushes
        # during a long-running scrape. True is reserved for an explicit manual
        # action from the UI; False is used by history backfill.
        automatic_push = auto_push is None
        if automatic_push:
            auto_push = get_setting("auto_push_download", "true").lower() == "true" and bool(is_sub)

        # History import is a separate, explicitly non-transfer operation. Never
        # silently claim completion at the normal daily-sync page limit.
        if full_scan:
            auto_push = False
            page_limit = 1000  # guard against malformed endless pagination
        else:
            page_limit = max_pages
        mode = '定期全量对账' if reconcile_history else ('历史补录' if backfill_history else f'最大翻页: {max_pages}')
        log_event("INFO", f"开始抓取演员 [{actor_name}] 的作品: {tag_url} ({mode})", "scraper")

        stored_pages_scanned = 0
        stored_listed_count = 0
        if backfill_history and not reconcile_history and actor_row:
            if bool(actor_row["history_complete"]):
                return {
                    "success": True, "complete": True, "partial": False,
                    "actor_name": actor_name, "total_found": 0, "new_count": 0,
                    "pushed_count": 0, "pages_scanned": int(actor_row["history_pages_scanned"] or 0),
                    "last_page": int(actor_row["history_last_page"] or 0),
                    "listed_count": int(actor_row["history_listed_count"] or 0),
                    "history_complete": True, "failed_page_count": 0, "failed_detail_count": 0,
                    "videos": [],
                }
            # Re-read archive indexes from page 1 after a partial run. Detail
            # pages are idempotent and existing rows are skipped, so this is a
            # safe checkpoint continuation that also reconciles pages before the
            # failure if the site reshuffled pagination.
            current_page = 1 if int(actor_row["history_next_page"] or 1) > 1 else 1
            stored_pages_scanned = max(0, int(actor_row["history_pages_scanned"] or 0))
            stored_listed_count = max(0, int(actor_row["history_listed_count"] or 0))
            last_page_seen = max(current_page, int(actor_row["history_last_page"] or 0), 1)
        else:
            current_page = 1
            last_page_seen = 1
        pages_scanned = 0
        listed_urls: set[str] = set()
        page_fingerprints: set[str] = set()
        found_videos = []
        new_video_count = 0
        discovered_new = 0
        metadata_updated = 0
        unchanged_count = 0
        pushed_count = 0
        guardrail_skipped = {"keyword_blacklist": 0, "max_actors": 0, "max_push_per_run": 0}
        try:
            max_actors_cap = max(0, int(get_setting("subscription_max_actors_per_video", "0") or 0))
        except (TypeError, ValueError):
            max_actors_cap = 0
        try:
            configured_push_cap = max(0, int(get_setting("subscription_max_push_per_run", "0") or 0))
        except (TypeError, ValueError):
            configured_push_cap = 0
        effective_push_cap = (
            max(0, int(push_budget_remaining))
            if push_budget_remaining is not None
            else configured_push_cap
        )
        enforce_push_cap = push_budget_remaining is not None or configured_push_cap > 0
        failed_pages: list[int] = []
        failed_details: list[str] = []
        skipped_reviews = 0

        cd2 = None if full_scan else CD2Client()

        while current_page <= page_limit:
            page_url = tag_url if current_page == 1 else f"{tag_url.rstrip('/')}/page/{current_page}/"
            log_event("DEBUG", f"正在抓取页面: {page_url}", "scraper")

            html = self._get(page_url)
            if not html:
                if full_scan:
                    log_event("WARNING", f"演员 [{actor_name}] 全量扫描未完成：第 {current_page} 页获取失败，请稍后重试", "scraper")
                    raise RuntimeError("全量页面获取失败，不能确认扫描完整")
                failed_pages.append(current_page)
                log_event("WARNING", f"演员 [{actor_name}] 日常同步未完成：第 {current_page} 页获取失败，将保留为待重试", "scraper")
                break

            try:
                archive = parse_archive(html, requested_url=page_url,
                    final_url=getattr(html, "final_url", page_url), base_url=base_url,
                    aliases=source_aliases, expected_tag_url=tag_url,
                    actor_tag_id=actor_row["wordpress_tag_id"] if actor_row else None)
                if archive["fingerprint"] in page_fingerprints and not archive["explicit_empty"]:
                    raise SourceParseError("repeated_archive_page", "归档重复返回此前的作品列表")
                page_fingerprints.add(archive["fingerprint"])
            except SourceParseError as error:
                if full_scan:
                    raise RuntimeError(f"第 {current_page} 页解析失败: {error.reason}，不能确认扫描完整") from error
                failed_pages.append(current_page)
                log_event("WARNING", f"演员 [{actor_name}] 日常同步未完成：第 {current_page} 页解析失败 ({error.reason})", "scraper")
                break
            last_page_seen = max(last_page_seen, archive["last_page"])
            if full_scan and last_page_seen > page_limit:
                raise RuntimeError("历史页数超过安全上限，未确认完整")
            card_links = [(card["url"], card["title"]) for card in archive["cards"]]
            if archive["explicit_empty"]:
                pages_scanned += 1
                break
            listed_urls.update(url for url, _ in card_links)

            # 黑名单过滤
            raw_blacklist = get_setting("keyword_blacklist", "")
            blackwords = [w.strip() for w in raw_blacklist.split(",") if w.strip()]

            for v_url, card_title in card_links:
                v_url = canonical_source_url(v_url, base_url, source_aliases)
                # Use the same identity as the archive/detail parsers. A
                # source slug can be Chinese and percent-encoded; an ASCII
                # filename pattern would turn that valid identity into ''.
                detail_identity = validate_detail_url(v_url, base_url=base_url, aliases=source_aliases)
                v_url, v_code = detail_identity["url"], detail_identity["code"]

                # 检查标题黑名单
                if not full_scan and any(bw in card_title for bw in blackwords):
                    log_event("INFO", f"作品 [{card_title}] 命中黑名单关键字，跳过", "scraper")
                    continue
                with get_db() as conn:
                    existing = conn.execute("SELECT * FROM videos WHERE code = ? OR detail_url = ?", (v_code, v_url)).fetchone()
                    source_review = _known_redirect_review(conn, existing, v_url,
                        base_url=base_url, aliases=source_aliases)
                    cached = load_detail_cache(conn, existing["id"], v_url) if not source_review and existing and existing["magnet"] else None

                if source_review:
                    if full_scan:
                        raise RuntimeError(f"第 {current_page} 页存在跨作品来源待核查，不能确认历史扫描完整")
                    skipped_reviews += 1
                    log_event('INFO', f"作品 [{v_code}] 已有跨作品来源待核查，跳过日常重复抓取；保留原编号和资源", 'scraper')
                    continue

                if cached:
                    video_info = dict(existing)
                    for key in ("actor_names", "verified_actor_ids", "identity", "parser_version", "warnings"):
                        video_info[key] = cached.get(key)
                    unchanged_count += 1
                else:
                    video_info = self.fetch_video_detail(
                        v_url, actor_hint=actor_name, supplement_magnet=not full_scan
                    )
                    if (not video_info or str(video_info.get("code", "")).casefold() != v_code.casefold()
                            or video_info.get("parser_version") != PARSER_VERSION
                            or not isinstance(video_info.get("identity"), dict)
                            or not video_info["identity"].get("verified")):
                        if full_scan:
                            raise RuntimeError(f"第 {current_page} 页存在详情获取失败的作品，不能确认扫描完整")
                        failed_details.append(v_url)
                        log_event("WARNING", f"作品详情获取失败，保留为待重试: {v_code}", "scraper")
                        continue

                    persist_verified_video(video_info, existing=existing)
                    new_video_count += 1
                    discovered_new += int(existing is None)
                    metadata_updated += int(existing is not None)

                found_videos.append(video_info)

                # 检查订阅起始时间，避免同时下载全部历史影片
                date_eligible = True
                if sub_start_date and sub_start_date != "all":
                    pub_d = (video_info.get("publish_time") or "")[:10]
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_d) or pub_d < sub_start_date:
                        date_eligible = False
                        log_event("INFO", f"作品 [{video_info['title']}] 发布时间 ({pub_d or '未知'}) 不在转存起始范围内，仅收录不推送下载", "scraper")

                verified_ids = video_info.get("verified_actor_ids")
                # Production detail parsing always provides stable source IDs.
                # Names from old relationship rows are never source confirmation.
                attribution_eligible = bool(actor_row and isinstance(verified_ids, list) and actor_row["id"] in verified_ids)
                is_collection = video_info.get("media_type") == "collection"
                with get_db() as conn:
                    multiple_links = len(source_links(conn, video_info['code'])) > 1
                    source_row = conn.execute('SELECT source FROM videos WHERE code=?', (video_info['code'],)).fetchone()
                multi_source = multiple_links and source_row and source_row['source'] != 'manual'
                if auto_push and date_eligible and is_collection and not multi_source:
                    count_text = f"{video_info.get('collection_count')} 部" if video_info.get("collection_count") else "多部"
                    log_event(
                        "INFO",
                        f"跳过合集自动转存: [{video_info['code']}] {count_text}；可在影视片库中手动归档",
                        "subscription",
                    )

                # Replacement transfer is queued explicitly and uses a new staging
                # generation. Never submit stale source data through this legacy path.
                with get_db() as conn:
                    managed_row = conn.execute("SELECT resource_staging_folder, mdc_status FROM videos WHERE code=?", (video_info["code"],)).fetchone()
                if managed_row and (managed_row["resource_staging_folder"] or managed_row["mdc_status"] == "duplicate_covered"):
                    continue
                if auto_push and date_eligible and attribution_eligible and (not is_collection or multi_source) and video_info.get("magnet"):
                    if automatic_push:
                        from app.subscription_guardrails import evaluate_auto_transfer_guardrails
                        # When an explicit cross-actor budget of 0 was passed in, block immediately.
                        if enforce_push_cap and effective_push_cap == 0:
                            guardrail_res = {"allowed": False, "reason": "max_push_per_run", "detail": "已达本轮自动转存上限"}
                        else:
                            guardrail_res = evaluate_auto_transfer_guardrails(
                                title=video_info.get("title") or "",
                                verified_actor_ids=verified_ids,
                                keyword_blacklist=get_setting("keyword_blacklist", ""),
                                max_actors_per_video=max_actors_cap,
                                pushed_so_far=pushed_count,
                                max_push_per_run=effective_push_cap if enforce_push_cap else 0,
                            )
                        if not guardrail_res["allowed"]:
                            reason_key = guardrail_res["reason"] or "keyword_blacklist"
                            guardrail_skipped[reason_key] = guardrail_skipped.get(reason_key, 0) + 1
                            log_event(
                                "INFO",
                                f"防爆仓护栏跳过自动转存 [{video_info['code']}]（作品仍已收录片库）：{guardrail_res['detail']}",
                                "subscription",
                            )
                            continue
                        # Re-read the policy immediately before an external
                        # transfer. This closes the unsubscribe/settings race
                        # for jobs that were already queued or running.
                        with get_db() as conn:
                            current_actor = conn.execute(
                                "SELECT is_subscribed, subscription_start_date FROM actors WHERE name = ?", (actor_name,)
                            ).fetchone()
                        if not current_actor or not bool(current_actor["is_subscribed"]):
                            log_event("INFO", f"演员 [{actor_name}] 已取消关注，停止自动转存后续作品", "subscription")
                            auto_push = False
                        elif get_setting("auto_push_download", "true").lower() != "true":
                            log_event("INFO", "自动转存开关已关闭，停止本次自动同步的后续转存", "cd2")
                            auto_push = False
                        else:
                            current_start = current_actor["subscription_start_date"]
                            pub_date = (video_info.get("publish_time") or "")[:10]
                            if current_start and current_start != "all" and (
                                not re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub_date)
                                or pub_date < current_start
                            ):
                                date_eligible = False
                                log_event("INFO", f"作品 [{video_info['code']}] 不在最新订阅日期范围，停止自动转存", "subscription")
                    with get_db() as conn:
                        confirmed = load_detail_cache(conn, video_info["id"], v_url)
                        transfer_row = conn.execute('SELECT * FROM videos WHERE id=?', (video_info["id"],)).fetchone()
                    attribution_eligible = bool(confirmed and actor_row and actor_row["id"] in confirmed.get("verified_actor_ids", [])
                                                and transfer_row and transfer_metadata_matches(dict(transfer_row), confirmed))
                    if auto_push and date_eligible and attribution_eligible and (not is_collection or multi_source) and video_info.get("magnet"):
                        if multi_source:
                            try:
                                result = submit_resources(video_info['code'])
                                pushed_count += int(result.get('submitted_count') or 0)
                                log_event('INFO', f"[{video_info['code']}] {result['message']}", 'cd2')
                            except ValueError as exc:
                                log_event('WARNING', f"[{video_info['code']}] 多磁链暂未转存: {exc}", 'cd2')
                            continue
                        with get_db() as conn:
                            current = conn.execute('SELECT * FROM videos WHERE code=?', (video_info['code'],)).fetchone()
                        if (not current or current['magnet'] != video_info['magnet']
                                or current['resource_staging_folder']):
                            log_event('WARNING', f"[{video_info['code']}] 资源已变化，未提交旧采集结果", 'cd2')
                            continue
                        transfer_video = dict(current)
                        intent_dest = cd2.format_dest_folder(actor=transfer_video['actor_name'] or actor_name,
                            code=transfer_video['code'], title=transfer_video['title'])
                        try:
                            intent = reserve_single_transfer(transfer_video, intent_dest)
                        except ValueError as exc:
                            log_event('WARNING', f"[{video_info['code']}] {exc}", 'cd2')
                            continue
                        if not intent['reserved']:
                            log_event('INFO', f"[{video_info['code']}] {intent['protection_result']['message']}", 'cd2')
                            continue
                        reservation_id = intent['task_id']
                        try:
                            push_res = cd2.add_offline_task(
                                magnet=transfer_video['magnet'],
                                actor=transfer_video['actor_name'] or actor_name,
                                code=transfer_video['code'],
                                title=transfer_video['title'],
                                cover_url=transfer_video['cover_url'] or '',
                                publish_time=transfer_video['publish_time'] or '',
                                category=transfer_video['category'] or '',
                                detail_url=transfer_video['detail_url'] or '',
                            )
                        except Exception:
                            # The remote request may have completed. Keep its
                            # committed intent protected, including on retry of
                            # the parent scrape, until a human checks CD2.
                            with get_db() as conn:
                                conn.execute("UPDATE download_tasks SET error_message=?,updated_at=? WHERE id=? AND status='pending'",
                                    ('CD2 提交结果未确认；请先核查远端任务及文件，本地预留保护保留', datetime.now().isoformat(), reservation_id))
                                conn.execute("UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'", (video_info['code'],))
                            raise
                        else:
                            task_now = datetime.now().isoformat()
                            with get_db() as conn:
                                conn.execute("""UPDATE download_tasks
                                    SET dest_folder=?,staging_folder=?,status=?,error_message=?,external_task_id=?,updated_at=?
                                    WHERE id=? AND status='pending'""",
                                    (push_res.get('dest_folder') or intent_dest, push_res.get('staging_folder') or None,
                                     push_res.get('status') or ('success' if push_res.get('success') else 'failed'),
                                     push_res.get('error'), push_res.get('task_id'), task_now, reservation_id))
                                if push_res.get("success"):
                                    record_cd2_submission(conn, video_info["code"], reset_mdc=not bool(push_res.get("already_present")))
                                elif push_res.get('status') == 'pending':
                                    conn.execute("UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'", (video_info['code'],))
                                conn.commit()
                            if push_res.get("success"):
                                pushed_count += 1
                                if not suppress_item_notify:
                                    Notifier.send_download_accepted(video_info, push_res)

            pages_scanned += 1
            if full_scan:
                cumulative_pages = max(stored_pages_scanned + pages_scanned, current_page)
                cumulative_listed = max(stored_listed_count, len(listed_urls))
                if backfill_history and not reconcile_history:
                    with get_db() as conn:
                        conn.execute(
                            """UPDATE actors SET history_next_page = ?, history_pages_scanned = ?,
                               history_last_page = ?, history_listed_count = ?, history_complete = 0
                               WHERE name = ?""",
                            (current_page + 1, cumulative_pages, last_page_seen, cumulative_listed, actor_name),
                        )
                        conn.commit()
                log_event("INFO", f"演员 [{actor_name}] {mode}进度：第 {current_page}/{last_page_seen} 页", "scraper")
                if current_page >= last_page_seen:
                    break
            else:
                if current_page >= archive["last_page"]:
                    break
            current_page += 1

        if full_scan:
            cumulative_pages = pages_scanned if reconcile_history else max(stored_pages_scanned + pages_scanned, current_page)
            cumulative_listed = len(listed_urls) if reconcile_history else max(stored_listed_count, len(listed_urls))
            if current_page < last_page_seen:
                raise RuntimeError("历史页数超过安全上限，未确认完整")
            # A stale tag count may be too high after remote deletions. Fail
            # closed rather than claiming a complete import from a broken pager.
            expected_count = int(actor_row['video_count'] or 0) if actor_row else 0
            if expected_count > cumulative_listed:
                log_event("WARNING", f"演员 [{actor_name}] {mode}待核对：标签数 {expected_count}，列表数 {cumulative_listed}；请更新艺人名录后重试", "scraper")
                raise RuntimeError("作品数少于标签页记录，未确认完整")
            with get_db() as conn:
                conn.execute(
                    """UPDATE actors SET history_next_page = ?, history_pages_scanned = ?,
                       history_last_page = ?, history_listed_count = ?, history_complete = 1,
                       last_reconciled_at = CASE WHEN ? THEN ? ELSE last_reconciled_at END
                       WHERE name = ?""",
                    (last_page_seen + 1, cumulative_pages, last_page_seen, cumulative_listed,
                     int(reconcile_history), datetime.now().isoformat(), actor_name),
                )
                conn.commit()

        partial = bool(failed_pages or failed_details)
        if not partial:
            sync_time = datetime.now().isoformat()
            with get_db() as conn:
                conn.execute("UPDATE actors SET last_synced_at = ? WHERE name = ?", (sync_time, actor_name))
                conn.commit()
        else:
            log_event(
                "WARNING",
                f"演员 [{actor_name}] 同步部分完成：已处理 {pages_scanned} 页、入库 {new_video_count} 部；"
                f"失败页面 {len(failed_pages)}，失败详情 {len(failed_details)}，等待重试",
                "scraper",
            )

        log_event("INFO" if not partial else "WARNING", f"演员 [{actor_name}] 作品抓取{'' if not partial else '部分'}完成: 扫描到 {len(found_videos)} 部作品，新入库/更新 {new_video_count} 部，已推送 CD2 下载 {pushed_count} 部", "scraper")
        return {
            "success": not partial,
            "complete": not partial,
            "partial": partial,
            "actor_name": actor_name,
            "total_found": len(found_videos),
            "new_count": new_video_count,
            "discovered_new": discovered_new,
            "metadata_updated": metadata_updated,
            "unchanged_count": unchanged_count,
            "pushed_count": pushed_count,
            "pages_scanned": cumulative_pages if full_scan else pages_scanned,
            "last_page": last_page_seen if full_scan else None,
            "listed_count": cumulative_listed if full_scan else None,
            "history_complete": full_scan,
            "reconciled": reconcile_history,
            "failed_page_count": len(failed_pages),
            "failed_detail_count": len(failed_details),
            "skipped": skipped_reviews,
            "review_required": skipped_reviews > 0,
            "guardrail_skipped": guardrail_skipped,
            "videos": found_videos
        }

    def sync_all_subscribed_actors(self, max_pages: Optional[int] = None) -> Dict[str, Any]:
        """同步所有已订阅演员的作品"""
        with get_db() as conn:
            sub_actors = conn.execute("SELECT name FROM actors WHERE is_subscribed = 1").fetchall()

        if not sub_actors:
            log_event("INFO", "当前无订阅演员，跳过同步", "scraper")
            return {"success": True, "message": "暂无已订阅的演员", "synced_actors": 0}

        log_event("INFO", f"开始同步已订阅的 {len(sub_actors)} 位演员作品", "scraper")
        results = []
        total_discovered = 0
        total_pushed = 0
        total_unchanged = 0
        failed_actors = 0
        failed_pages = 0
        failed_details = 0
        skipped_reviews = 0
        total_guardrail_skipped = {"keyword_blacklist": 0, "max_actors": 0, "max_push_per_run": 0}
        try:
            shared_push_cap = max(0, int(get_setting("subscription_max_push_per_run", "0") or 0))
        except (TypeError, ValueError):
            shared_push_cap = 0
        remaining_budget: Optional[int] = shared_push_cap if shared_push_cap > 0 else None
        actor_names = [row["name"] for row in sub_actors]
        for row in sub_actors:
            act_name = row["name"]
            # Automatic scheduler path: let fetch_actor_videos resolve the
            # current subscription and global auto-push policy at execution time.
            res = self.fetch_actor_videos(
                act_name,
                max_pages=max_pages,
                auto_push=None,
                suppress_item_notify=True,
                push_budget_remaining=remaining_budget,
            )
            results.append(res)
            actor_pushed = int(res.get("pushed_count") or 0)
            total_discovered += int(res.get("discovered_new") or 0)
            total_pushed += actor_pushed
            if remaining_budget is not None:
                remaining_budget = max(0, remaining_budget - actor_pushed)
            total_unchanged += int(res.get("unchanged_count") or 0)
            if res.get("partial") is True or res.get("success") is False:
                failed_actors += 1
            failed_pages += int(res.get("failed_page_count") or 0)
            failed_details += int(res.get("failed_detail_count") or 0)
            skipped_reviews += int(res.get("skipped") or 0)
            for gk, gv in (res.get("guardrail_skipped") or {}).items():
                total_guardrail_skipped[gk] = total_guardrail_skipped.get(gk, 0) + int(gv or 0)

        # 只有显式启用 Emby 集成且打开自动同步时，订阅同步才触发全量对账。
        # 连接配置只代表“可连接”，不再隐式打开后台任务。
        if (get_setting("emby_enabled", "false").lower() == "true"
                and get_setting("emby_auto_sync", "true").lower() == "true"):
            try:
                from app.emby_client import EmbyClient
                client = EmbyClient()
                if client.is_configured():
                    client.sync_all_library_items()
            except Exception as e:
                log_event("DEBUG", f"自动同步 Emby 状态跳过: {e}", "scraper")

        partial = failed_actors > 0
        if partial:
            log_event("WARNING", f"关注同步部分完成：{failed_actors}/{len(sub_actors)} 位艺人存在失败页面或失败详情，等待重试", "scraper")
        Notifier.send_sync_summary(
            "订阅艺人定时同步",
            {
                "actors": actor_names,
                "new_found": total_discovered,
                "submitted": total_pushed,
                "skipped": total_unchanged,
                "review_required": skipped_reviews,
                "failed": failed_actors,
                "guardrail_skipped": total_guardrail_skipped,
            },
            defer=True,
        )
        return {
            "success": not partial,
            "complete": not partial,
            "partial": partial,
            "synced_actors": len(sub_actors),
            "total_pushed": total_pushed,
            "failed": failed_actors,
            "failed_page_count": failed_pages,
            "failed_detail_count": failed_details,
            "skipped": skipped_reviews,
            "review_required": skipped_reviews > 0,
            "details": results
        }
