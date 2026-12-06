import requests
import re
from datetime import datetime
from pathlib import PurePosixPath
from typing import Dict, Any, Optional
from app.database import get_db, get_setting, log_event
from app.mdc_slug_identity import chinese_slug, has_slug_syntax

_EXACT_CODE = re.compile(r"(?:\d{1,4})?[a-z]{1,12}-?\d{1,8}\Z", re.I)
_TOKEN_CODE = re.compile(r"(?<![a-z0-9])((?:\d{1,4})?[a-z]{1,12})-?(\d{1,8})(?![a-z0-9])", re.I)
_LEADING_CODE = re.compile(r"^\s*(?:\[\s*)?((?:\d{1,4})?[a-z]{1,12}-?\d{1,8})(?![a-z0-9])", re.I)
_NON_IDENTITY_PREFIXES = {"cd", "part", "s", "e", "h", "x264", "x265", "h264", "h265", "av1"}


def _canonical_code(value: str) -> str:
    value = str(value or "").strip()
    slug = chinese_slug(value)
    if slug:
        return slug
    if has_slug_syntax(value):
        return ''
    return value.lower().replace("-", "") if _EXACT_CODE.fullmatch(value) else ""


def _token_codes(value: str) -> set[str]:
    """Extract complete code tokens, never a prefix of a longer number.

    Numeric prefixes remain part of identity: ``91CM-105`` cannot identify
    ``CM105``, and ``TX-88`` must not match ``TX-884``. We use only fields
    that carry identity in Emby's response;
    free-form descriptions are deliberately not included.
    """
    value = re.sub(r'\S*%\S*', ' ', str(value or ''))
    return {
        _canonical_code(f"{letters}{digits}")
        for letters, digits in _TOKEN_CODE.findall(value)
        if letters.lower() not in _NON_IDENTITY_PREFIXES
    }


def _leading_code(value: str) -> str:
    if has_slug_syntax(value):
        return ''
    match = _LEADING_CODE.match(str(value or ""))
    return _canonical_code(match.group(1)) if match else ""


def _item_code(item: dict) -> str:
    """A conflicting Emby path/name cannot establish either movie's identity."""
    path = PurePosixPath(str(item.get("Path") or "").replace("\\", "/"))
    fields = (path.parent.name, path.stem, item.get("Name"), item.get("OriginalTitle"))
    path_slugs = [chinese_slug(value, allow_plain=False) for value in fields[:2]]
    def explicit_slug_name(value):
        return bool(chinese_slug(value, allow_plain=False) or (
            str(value or '').strip().startswith(('[', '%')) and has_slug_syntax(value)
        ))
    if (any(path_slugs) or any(has_slug_syntax(value) for value in fields[:2])
            or any(explicit_slug_name(value) for value in fields[2:])):
        # Chinese works require two explicit path identities. Free-form Chinese
        # Name/OriginalTitle cannot create a match or rescue a missing path.
        if not path_slugs[0] or path_slugs[0] != path_slugs[1]:
            return ''
        primary = path_slugs[0]
        for value in fields[2:]:
            named = chinese_slug(value, allow_plain=False)
            if (explicit_slug_name(value) and not named) or (named and named != primary):
                return ''
            ascii_named = _leading_code(value)
            if ascii_named and ascii_named != primary:
                return ''
        return primary
    path_codes = [_token_codes(value) for value in fields[:2]]
    path_primary = path_codes[0].pop() if len(path_codes[0]) == 1 else ""
    if path_primary and path_codes[1] != {path_primary}:
        path_primary = ""
    title_codes = set().union(*(_token_codes(value) for value in fields[2:]))
    title_leading = next((_leading_code(value) for value in fields[2:] if _leading_code(value)), "")
    if path_primary and title_leading and title_leading != path_primary:
        return ""
    counts: dict[str, int] = {}
    for value in fields:
        for code in _token_codes(value):
            counts[code] = counts.get(code, 0) + 1
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda pair: pair[1], reverse=True)
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return ""
    return ranked[0][0]


def _select_primary_emby_item(items: list[dict], identities: set[str]) -> Optional[str]:
    """Choose a primary item when companions are explicitly named CD2/part2.

    A single CNMuse title may legitimately produce ``CODE.strm`` plus
    ``CODE-cd2.strm``. Those are one logical work, not two independent Emby
    identities. We only collapse this narrow, filename-and-folder-proven
    pattern; arbitrary duplicate candidates remain ambiguous and are not
    auto-claimed.
    """
    if len(items) == 1:
        return str(items[0].get("Id") or "").strip() or None

    primaries: list[dict] = []
    for item in items:
        path = PurePosixPath(str(item.get("Path") or "").replace("\\", "/"))
        stem = path.stem
        if _canonical_code(stem) in identities:
            primaries.append(item)
    if len(primaries) != 1:
        return None

    primary = primaries[0]
    primary_path = PurePosixPath(str(primary.get("Path") or "").replace("\\", "/"))
    companion_re = re.compile(r"(?:^|[-_. ]+)(?:cd|disc|disk|part)[-_ ]*[2-9][0-9]*$", re.I)
    for item in items:
        if item is primary:
            continue
        path = PurePosixPath(str(item.get("Path") or "").replace("\\", "/"))
        if path.parent != primary_path.parent or not companion_re.search(path.stem):
            return None
    return str(primary.get("Id") or "").strip() or None


class EmbyClient:
    def __init__(self, server_url: Optional[str] = None, api_key: Optional[str] = None):
        self.server_url = (server_url or get_setting("emby_server_url", "http://localhost:8096")).rstrip("/")
        self.api_key = (api_key or get_setting("emby_api_key", "")).strip()

    def is_configured(self) -> bool:
        return bool(self.server_url and self.api_key)

    def get_item_paths(self, item_id) -> dict:
        """Read one already-bound item for an exact publication path mapping."""
        if not self.is_configured() or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', str(item_id or '')):
            return {}
        try:
            response = requests.get(f'{self.server_url}/emby/Items',
                headers={'X-Emby-Token': self.api_key}, params={'Ids': item_id, 'Fields': 'Path,MediaSources', 'Recursive': 'true'}, timeout=10)
            value = response.json() if response.status_code == 200 else {}
            items = value.get('Items') if isinstance(value, dict) else None
            return items[0] if isinstance(items, list) and len(items) == 1 and str(items[0].get('Id')) == str(item_id) else {}
        except (requests.RequestException, ValueError):
            return {}

    def test_connection(self) -> Dict[str, Any]:
        """测试 Emby 服务连接"""
        if not self.is_configured():
            return {"success": False, "error": "未配置 Emby 服务器地址或 API Key"}

        url = f"{self.server_url}/emby/System/Info"
        headers = {"X-Emby-Token": self.api_key}
        params = {"api_key": self.api_key}

        try:
            resp = requests.get(url, headers=headers, params=params, timeout=8)
            if resp.status_code == 200:
                data = resp.json()
                server_name = data.get("ServerName", "Emby Server")
                version = data.get("Version", "未知")
                os_name = data.get("OperatingSystem", "")
                log_event("INFO", f"Emby 连接成功: {server_name} (v{version})", "emby")
                return {
                    "success": True,
                    "server_name": server_name,
                    "version": version,
                    "os": os_name,
                    "message": f"已成功连接到 {server_name} (v{version})"
                }
            elif resp.status_code in (401, 403):
                return {"success": False, "error": "Emby API Key 无效或未授权"}
            else:
                return {"success": False, "error": f"Emby 返回 HTTP {resp.status_code}"}
        except requests.exceptions.RequestException as e:
            log_event("WARNING", f"Emby 连接失败: {e}", "emby")
            return {"success": False, "error": f"无法连接到 Emby 服务: {e}"}

    def check_item_in_library(self, code: str, title: str = "") -> Dict[str, Any]:
        """检查指定编号的影片是否已在 Emby 媒体库中"""
        expected = _canonical_code(code)
        if not self.is_configured():
            return {"in_library": False}

        from app import reviewed_media_bindings as reviewed
        with get_db() as conn:
            registered = reviewed.records(conn)
            reserved = {r['emby_item_id'] for r in registered.values()}
            video = conn.execute('SELECT * FROM videos WHERE lower(code)=?', (str(code).casefold(),)).fetchone()
            if not video and expected:
                aliases = conn.execute("SELECT * FROM videos WHERE lower(replace(code,'-',''))=?", (expected,)).fetchall()
                video = aliases[0] if len(aliases) == 1 else None
            binding = registered.get(video['id']) if video else None
            if binding:
                item = self.get_item_paths(binding['emby_item_id'])
                try:
                    if item:
                        item_id = reviewed.validate(conn, video, binding, item, reviewed.media_reader())
                        return {'in_library': True, 'item_id': item_id,
                                'item_name': item.get('Name', ''), 'path': item.get('Path', '')}
                except (reviewed.BindingConflict, reviewed.BindingUnavailable):
                    pass
                return {'in_library': False}
        if not expected:
            return {'in_library': False}

        url = f"{self.server_url}/emby/Items"
        headers = {"X-Emby-Token": self.api_key}
        params = {
            "api_key": self.api_key,
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode",
            "searchTerm": code,
            "Fields": "Path,Name,OriginalTitle"
        }

        try:
            resp = requests.get(url, headers=headers, params=params, timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("Items", [])
                for item in items:
                    if (isinstance(item, dict) and str(item.get('Id') or '') not in reserved
                            and _item_code(item) == expected):
                        return {
                            "in_library": True,
                            "item_id": item.get("Id"),
                            "item_name": item.get("Name", ""),
                            "path": item.get("Path", "")
                        }
        except Exception as e:
            log_event("DEBUG", f"Emby 检索 {code} 异常: {e}", "emby")
        return {"in_library": False}

    def refresh_library(self) -> Dict[str, Any]:
        """Request an Emby scan; do not claim that the asynchronous scan is complete."""
        if not self.is_configured():
            return {"success": False, "error": "未配置 Emby 服务地址或 API Key"}
        try:
            response = requests.post(
                f"{self.server_url}/emby/Library/Refresh",
                headers={"X-Emby-Token": self.api_key}, timeout=10,
            )
            if response.status_code not in (200, 204):
                return {"success": False, "error": f"Emby 刷新请求返回 HTTP {response.status_code}"}
            log_event("INFO", "已请求 Emby 媒体库刷新；入库需等待下一次完整比对确认", "emby")
            return {"success": True, "refresh_requested": True, "message": "已请求 Emby 扫库，入库状态待比对确认"}
        except requests.RequestException:
            log_event("WARNING", "请求 Emby 刷新失败", "emby")
            return {"success": False, "error": "Emby 刷新请求失败"}

    def sync_all_library_items(self) -> Dict[str, Any]:
        """Fetch every page, then atomically reconcile matched and removed items."""
        if not self.is_configured():
            return {"success": False, "error": "未配置 Emby 服务地址或 API Key"}
        url = f"{self.server_url}/emby/Items"
        limit = 500
        offset = 0
        items = []
        page_signatures = set()
        try:
            while True:
                response = requests.get(url, headers={"X-Emby-Token": self.api_key}, params={
                    "Recursive": "true", "IncludeItemTypes": "Movie,Episode",
                    "Fields": "Path,Name,OriginalTitle,MediaSources", "StartIndex": offset, "Limit": limit,
                }, timeout=30)
                if response.status_code != 200:
                    return {"success": False, "error": f"Emby 返回 HTTP {response.status_code}"}
                data = response.json()
                if not isinstance(data, dict):
                    return {"success": False, "error": "Emby 返回格式无效"}
                page = data.get("Items")
                if not isinstance(page, list):
                    return {"success": False, "error": "Emby 未返回有效媒体列表"}
                total = data.get("TotalRecordCount")
                signature = tuple(str(item.get("Id")) for item in page if isinstance(item, dict))
                if page and signature in page_signatures:
                    return {"success": False, "error": "Emby 返回重复分页，保留原入库状态"}
                page_signatures.add(signature)
                if len(items) + len(page) > 1_000_000:
                    return {"success": False, "error": "Emby 媒体条目超出安全上限，保留原入库状态"}
                items.extend(page)
                offset += len(page)
                if total is not None and offset >= int(total):
                    break
                if not page:
                    if total is not None and offset < int(total):
                        return {"success": False, "error": "Emby 分页未返回完整数据，保留原入库状态"}
                    break
                if total is None and len(page) < limit:
                    break

            # Keep every Emby identity candidate instead of letting a later
            # item overwrite an earlier one. A conflicting path/name must not
            # be assigned to a CNMuse record.
            matched_map: dict[str, list[dict]] = {}
            for item in items:
                if not isinstance(item, dict):
                    return {"success": False, "error": "Emby 媒体条目格式无效"}
                code = _item_code(item)
                item_id = str(item.get("Id") or "").strip()
                if code and item_id:
                    matched_map.setdefault(code, []).append(item)
            now = datetime.now().isoformat()
            matched_count = 0
            binding_conflicts = 0
            binding_unavailable = 0
            with get_db() as conn:
                from app import reviewed_media_bindings as reviewed
                reviewed.init_schema(conn)
                bindings = reviewed.records(conn)
                reserved = {r['emby_item_id'] for r in bindings.values()}
                by_id = {str(item.get('Id') or ''): item for item in items}
                read_media = reviewed.media_reader() if bindings else None
                videos = conn.execute("SELECT * FROM videos").fetchall()
                # A parser alias is only safe when it belongs to one local
                # record. This prevents two CNMuse rows sharing M-070 from
                # both being marked as the same Emby item.
                alias_owners: dict[str, set[int]] = {}
                for video in videos:
                    alias = _canonical_code(video["mdc_parser_code"])
                    if alias:
                        alias_owners.setdefault(alias, set()).add(int(video["id"]))

                # A failed or partial fetch never reaches this transaction.
                newly_imported: list[tuple[int, dict]] = []
                enqueued_any = False
                for video in videos:
                    binding = bindings.get(video['id'])
                    if binding:
                        item = by_id.get(binding['emby_item_id'])
                        item_id = None
                        if item:
                            try:
                                item_id = reviewed.validate(conn, video, binding, item, read_media)
                            except reviewed.BindingUnavailable:
                                # An external read failure is not evidence that
                                # an approved historical relationship changed.
                                binding_unavailable += 1
                                matched_count += bool(video['in_emby'])
                                continue
                            except reviewed.BindingConflict:
                                binding_conflicts += 1
                                conn.execute("UPDATE videos SET mdc_status='metadata_conflict' WHERE id=?",
                                             (video['id'],))
                        conn.execute("UPDATE videos SET in_emby=?,emby_item_id=?,emby_synced_at=? WHERE id=?",
                                     (1 if item_id else 0, item_id, now, video['id']))
                        if item_id and (not video['in_emby'] or video['emby_item_id'] != item_id):
                            from app.notifications import record
                            nid = record(conn, f"Emby 已确认入库：[{video['code']}]",
                                         '来源、文件及受审绑定均已核验，可在影视片库查看。',
                                         event_type='emby_imported', code=video['code'])
                            if nid:
                                newly_imported.append((nid, dict(video)))
                        matched_count += bool(item_id)
                        continue
                    primary = _canonical_code(video["code"])
                    parser_alias = _canonical_code(video["mdc_parser_code"])
                    lookup_codes = [primary] if primary else []
                    if (parser_alias and parser_alias != primary and '%' not in primary
                            and len(alias_owners.get(parser_alias, set())) == 1):
                        lookup_codes.append(parser_alias)
                    candidate_items: dict[str, dict] = {}
                    for lookup_code in lookup_codes:
                        for item in matched_map.get(lookup_code, []):
                            candidate_id = str(item.get("Id") or "").strip()
                            if candidate_id and candidate_id not in reserved:
                                candidate_items[candidate_id] = item
                    from app.supplement_publication import approved_library_items
                    primary_items = approved_library_items(conn, video['id'], list(candidate_items.values()))
                    item_id = _select_primary_emby_item(primary_items, set(lookup_codes))
                    # A replacement may now be a multi-file main. Only the
                    # recorded exact generation can establish that binding.
                    if not item_id:
                        from app.supplement_publication import replacement_library_item
                        item_id = replacement_library_item(conn, video['id'], list(candidate_items.values()))
                    conn.execute("""
                        UPDATE videos SET in_emby = ?, emby_item_id = ?, emby_synced_at = ? WHERE id = ?
                    """, (1 if item_id else 0, item_id, now, video["id"]))
                    if item_id and (not video['in_emby'] or video['emby_item_id'] != item_id):
                        from app.notifications import record
                        nid = record(conn, f"Emby 已确认入库：[{video['code']}]", '完整比对已确认唯一对应的媒体条目，可在影视片库查看。',
                                     event_type='emby_imported', code=video['code'])
                        if nid:
                            newly_imported.append((nid, dict(video)))
                    matched_count += bool(item_id)

                if newly_imported:
                    from app.notification_delivery import enqueue_deliveries
                    if len(newly_imported) < 5:
                        for nid, vdata in newly_imported:
                            code = str(vdata.get("code") or "")
                            title_text = str(vdata.get("title") or code or "未命名作品")
                            actor = str(vdata.get("actor_name") or "")
                            extra = {
                                "title": title_text,
                                "code": code,
                                "actor": actor,
                                "category": str(vdata.get("category") or ""),
                                "publish_time": str(vdata.get("publish_time") or "")[:10],
                                "detail_url": str(vdata.get("detail_url") or ""),
                            }
                            body = (
                                f"番号：{code}\n片名：{title_text}"
                                + (f"\n演员：{actor}" if actor else "")
                                + "\n完整比对已确认唯一对应的媒体条目，可在影视片库查看。"
                            )
                            if enqueue_deliveries(
                                conn,
                                nid,
                                event_type="emby_imported",
                                title=f"Emby 已确认入库：[{code}]",
                                content=body,
                                cover_url=vdata.get("cover_url") or None,
                                extra=extra,
                            ):
                                enqueued_any = True
                    else:
                        from app.notifications import record
                        samples = [
                            f"{v.get('code') or ''} {v.get('title') or ''}".strip()
                            for _, v in newly_imported[:8]
                        ]
                        actors = list(dict.fromkeys(
                            str(v.get("actor_name") or "").strip()
                            for _, v in newly_imported
                            if str(v.get("actor_name") or "").strip()
                        ))
                        overview = (
                            f"Emby 新入库：{len(newly_imported)} 部\n"
                            + "示例：" + " / ".join(samples)
                            + (f" 等 {len(newly_imported)} 部" if len(newly_imported) > 8 else "")
                        )
                        summary_title = "Emby 批量入库汇总"
                        summary_nid = record(
                            conn,
                            summary_title,
                            overview,
                            event_type="sync_summary",
                        )
                        if summary_nid and enqueue_deliveries(
                            conn,
                            summary_nid,
                            event_type="sync_summary",
                            title=summary_title,
                            content=overview,
                            extra={
                                "title": summary_title,
                                "actor": "、".join(actors[:6]) + (f" 等 {len(actors)} 位" if len(actors) > 6 else ""),
                                "overview": overview,
                                "summary_stats": {"imported": len(newly_imported)},
                            },
                        ):
                            enqueued_any = True
                from app.supplement_publication import reconcile_library
                reconcile_library(conn, items)
                conn.commit()
            if enqueued_any:
                try:
                    from app.scheduler import request_delivery_wakeup
                    request_delivery_wakeup()
                except Exception:
                    pass
            message = f"Emby 完整比对 {len(items)} 项，本地已入库 {matched_count} 部"
            log_event("INFO", message, "emby")
            return {"success": True, "total_emby_items": len(items), "matched_count": matched_count,
                    "reviewed_binding_conflicts": binding_conflicts,
                    "reviewed_binding_unavailable": binding_unavailable, "message": message}
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            log_event("WARNING", f"Emby 比对失败，保留原入库状态: {type(exc).__name__}", "emby")
            return {"success": False, "error": "Emby 比对未完成，保留原入库状态"}
