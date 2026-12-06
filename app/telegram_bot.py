"""Opt-in Telegram Bot Long Polling listener for actor subscribe, film search, and status.

Strictly authorized by configured ``telegram_chat_id`` and optional
``telegram_allowed_chat_ids``. Uses bounded 30-minute short tokens for
inline keyboard callbacks so payloads never exceed 64 bytes and cannot forge URLs.
"""
from __future__ import annotations

from collections import OrderedDict
import html as html_lib
import json
import os
import re
import secrets
import threading
import time
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import quote

import requests

from app import source_search
from app.database import get_all_settings, get_db, get_setting, log_event
from app.network_proxy import proxy_map

_DIRECT_CODE_RE = re.compile(r"^(?:\d{1,4})?[a-z]{1,12}-?\d{1,8}(?:-\d{1,2})?$", re.IGNORECASE)
_SLASH_CMD_RE = re.compile(r"^/([a-z_]+)(?:@[a-z0-9_]+)?(?:\s+(.*))?$", re.IGNORECASE | re.S)
_BACKOFF_SECONDS = (5, 15, 30, 60)

_poller_lock = threading.Lock()
_poller_thread: Optional[threading.Thread] = None
_poller_stop: Optional[threading.Event] = None
_poller_token: str = ""


def allowed_chat_ids(settings: Optional[Mapping[str, Any]] = None) -> set[str]:
    """Return all authorized Telegram chat IDs as normalized strings."""
    cfg = settings if settings is not None else get_all_settings()
    allowed: set[str] = set()
    primary = str(cfg.get("telegram_chat_id") or "").strip()
    if primary:
        allowed.add(primary)
    extra = str(cfg.get("telegram_allowed_chat_ids") or "").strip()
    for part in re.split(r"[,，\s]+", extra):
        if part.strip():
            allowed.add(part.strip())
    return allowed


def parse_bot_command(text: str, *, is_private: bool = False) -> Optional[Dict[str, str]]:
    """Parse supported slash commands, Chinese shortcuts, direct codes, or private-chat queries."""
    raw = str(text or "").strip()
    if not raw or len(raw) > 200:
        return None
    m = _SLASH_CMD_RE.match(raw)
    if m:
        cmd = m.group(1).lower()
        arg = (m.group(2) or "").strip()
        if cmd in {"sub", "actor", "subscribe"}:
            return {"action": "sub", "query": arg}
        if cmd in {"search", "find", "video", "code"}:
            return {"action": "search", "query": arg}
        if cmd == "status":
            return {"action": "status", "query": ""}
        if cmd in {"help", "start"}:
            return {"action": "help", "query": ""}
        return None

    for prefix, action in (
        ("订阅", "sub"),
        ("关注", "sub"),
        ("搜演员", "sub"),
        ("查演员", "sub"),
        ("搜片", "search"),
        ("查片", "search"),
        ("搜索", "search"),
    ):
        if raw.startswith(prefix):
            rest = raw[len(prefix):].lstrip(" ：:").strip()
            if rest:
                return {"action": action, "query": rest}

    if _DIRECT_CODE_RE.fullmatch(raw):
        return {"action": "search", "query": raw}

    if (
        is_private
        and len(raw) <= 40
        and "\n" not in raw
        and not raw.startswith("/")
        and "http://" not in raw.lower()
        and "https://" not in raw.lower()
    ):
        return {"action": "smart", "query": raw}
    return None


class _ShortTokenStore:
    """Thread-safe bounded LRU + TTL token store for Telegram callback_data (<=64B)."""

    def __init__(self, *, max_entries: int = 500, ttl_seconds: int = 1800):
        self._max_entries = max(16, int(max_entries))
        self._ttl_seconds = max(30, int(ttl_seconds))
        self._lock = threading.Lock()
        self._items: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()

    def put(self, payload: Dict[str, Any]) -> str:
        token = secrets.token_hex(6)  # 12 ASCII chars
        expires_at = time.monotonic() + self._ttl_seconds
        with self._lock:
            self._prune_locked()
            self._items[token] = (expires_at, dict(payload))
            self._items.move_to_end(token)
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)
        return token

    def get(self, token: str) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            entry = self._items.get(token)
            if not entry:
                return None
            expires_at, payload = entry
            if expires_at < now:
                self._items.pop(token, None)
                return None
            self._items.move_to_end(token)
            return dict(payload)

    def _prune_locked(self) -> None:
        now = time.monotonic()
        expired = [k for k, (exp, _) in self._items.items() if exp < now]
        for k in expired:
            self._items.pop(k, None)


class TelegramBotService:
    """Stateless-friendly command & callback dispatcher with bounded short tokens."""

    def __init__(self, *, token_ttl_seconds: int = 1800):
        self.tokens = _ShortTokenStore(max_entries=500, ttl_seconds=token_ttl_seconds)

    def _bot_token(self) -> str:
        return str(get_setting("telegram_bot_token", "") or "").strip()

    def _api_post(self, method: str, payload: Dict[str, Any], *, timeout: int = 15) -> Dict[str, Any]:
        token = self._bot_token()
        if not token:
            raise ValueError("未配置 Telegram Bot Token")
        url = f"https://api.telegram.org/bot{token}/{method}"
        resp = requests.post(url, json=payload, proxies=proxy_map(), timeout=timeout)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code >= 400 or not isinstance(body, dict) or body.get("ok") is not True:
            desc = str(body.get("description") or f"HTTP {resp.status_code}")[:160]
            raise ValueError(f"Telegram {method} 失败: {desc}")
        return body

    def _api_post_multipart(
        self,
        method: str,
        form_data: Dict[str, Any],
        files: Dict[str, Any],
        *,
        timeout: int = 20,
    ) -> Dict[str, Any]:
        token = self._bot_token()
        if not token:
            raise ValueError("未配置 Telegram Bot Token")
        url = f"https://api.telegram.org/bot{token}/{method}"
        resp = requests.post(url, data=form_data, files=files, proxies=proxy_map(), timeout=timeout)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code >= 400 or not isinstance(body, dict) or body.get("ok") is not True:
            desc = str(body.get("description") or f"HTTP {resp.status_code}")[:160]
            raise ValueError(f"Telegram {method} 失败: {desc}")
        return body

    @staticmethod
    def _load_cover_jpeg(cover_url: str) -> Optional[bytes]:
        raw_url = str(cover_url or "").strip()
        if not raw_url.startswith(("https://", "http://")):
            return None
        try:
            from app import database as database_module
            from app.cover_cache import (
                cache_path,
                read_cached_cover,
                variant_cache_path,
                write_cached_cover,
            )
            from app.image_proxy import (
                fetch_cover_as_jpeg,
                resize_cover_as_jpeg,
                validate_cover_url,
            )
            validate_cover_url(raw_url)
            covers_dir = os.path.join(database_module.DATA_DIR, "covers")
            card_path = variant_cache_path(covers_dir, raw_url, "card")
            cached = read_cached_cover(card_path)
            if cached:
                return cached
            orig_path = cache_path(covers_dir, raw_url)
            orig = read_cached_cover(orig_path)
            if orig is None:
                orig = fetch_cover_as_jpeg(raw_url)
                write_cached_cover(orig_path, orig)
            card_bytes = resize_cover_as_jpeg(orig, "card")
            write_cached_cover(card_path, card_bytes)
            return card_bytes
        except Exception:
            return None

    def _send_photo_card(
        self,
        chat_id: str,
        caption_html: str,
        *,
        cover_url: str = "",
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> None:
        photo_bytes = self._load_cover_jpeg(cover_url) if cover_url else None
        if photo_bytes:
            spoiler = str(get_setting("telegram_spoiler", "false") or "").strip().lower() == "true"
            form_data: Dict[str, Any] = {
                "chat_id": chat_id,
                "caption": caption_html[:1000],
                "parse_mode": "HTML",
            }
            if spoiler:
                form_data["has_spoiler"] = "true"
            if reply_markup:
                form_data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
            try:
                self._api_post_multipart(
                    "sendPhoto",
                    form_data,
                    {"photo": ("cover.jpg", photo_bytes, "image/jpeg")},
                )
                return
            except Exception:
                pass
        self._send_html(chat_id, caption_html, reply_markup=reply_markup)

    def register_menu_commands(self) -> None:
        try:
            self._api_post("setMyCommands", {
                "commands": [
                    {"command": "sub", "description": "搜索原站演员并一键关注订阅"},
                    {"command": "search", "description": "按番号或片名搜索原站影视并转存"},
                    {"command": "status", "description": "查看 CNMuse 订阅与待处理简报"},
                    {"command": "help", "description": "查看交互指令帮助"},
                ]
            })
        except Exception:
            log_event("WARNING", "Telegram Bot 快捷菜单注册未完成，后续仍可正常收发指令", "telegram_bot")

    def _send_html(self, chat_id: str, html_text: str, *, reply_markup: Optional[Dict[str, Any]] = None) -> None:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": html_text[:3900],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self._api_post("sendMessage", payload)

    def _answer_callback(self, callback_id: str, text: str = "", *, show_alert: bool = False) -> None:
        if not callback_id:
            return
        try:
            self._api_post("answerCallbackQuery", {
                "callback_query_id": callback_id,
                "text": text[:180],
                "show_alert": show_alert,
            })
        except Exception:
            pass

    def handle_update(self, update: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(update, dict):
            return {"ignored": "invalid"}
        allowed = allowed_chat_ids()
        if not allowed:
            return {"ignored": "no_allowed_chat"}

        if isinstance(update.get("callback_query"), dict):
            return self._handle_callback_query(update["callback_query"], allowed)

        msg = update.get("message")
        if not isinstance(msg, dict):
            return {"ignored": "non_message"}
        chat_obj = msg.get("chat") or {}
        chat_id = str(chat_obj.get("id") or "").strip()
        if not chat_id or chat_id not in allowed:
            return {"ignored": "unauthorized"}

        is_private = str(chat_obj.get("type") or "").strip().lower() == "private"
        cmd = parse_bot_command(str(msg.get("text") or ""), is_private=is_private)
        if not cmd:
            return {"ignored": "unrecognized"}

        action = cmd["action"]
        query = cmd["query"]
        if action == "help":
            self._send_help(chat_id)
            return {"handled": "help"}
        if action == "status":
            self._send_status(chat_id)
            return {"handled": "status"}
        if action == "sub":
            self._handle_sub_search(chat_id, query)
            return {"handled": "sub"}
        if action == "search":
            self._handle_video_search(chat_id, query)
            return {"handled": "search"}
        if action == "smart":
            self._handle_smart_search(chat_id, query)
            return {"handled": "smart"}
        return {"ignored": "unknown"}

    def _send_help(self, chat_id: str) -> None:
        text = (
            "<b>🤖 CNMuse Telegram 指令指南</b>\n\n"
            "• <b>私聊直接发演员名/关键词</b>（如 <code>NANA</code>）：优先搜原站演员并弹出关注按钮，未命中演员则自动改搜影片\n"
            "• <code>/sub 演员名</code> 或 <code>订阅 演员名</code>：指定搜索原站演员并点按钮关注订阅\n"
            "• <code>/search 番号或片名</code> 或直接发番号（如 <code>TX-4165</code>）：搜原站影片并一键采集/转存 CD2\n"
            "• <code>/status</code>：查看当前订阅艺人数、Emby 入库与待处理概览\n\n"
            "<i>复杂合集拆分或元数据冲突仍请点击卡片按钮在工作台处理。</i>"
        )
        self._send_html(chat_id, text)

    def _send_status(self, chat_id: str) -> None:
        with get_db() as conn:
            sub_actors = conn.execute("SELECT COUNT(*) FROM actors WHERE is_subscribed=1 AND canonical_actor_id IS NULL").fetchone()[0]
            total_videos = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
            in_emby = conn.execute("SELECT COUNT(*) FROM videos WHERE in_emby=1").fetchone()[0]
            conflicts = conn.execute("SELECT COUNT(*) FROM videos WHERE mdc_status='metadata_conflict'").fetchone()[0]
            reviews = conn.execute("SELECT COUNT(*) FROM videos WHERE mdc_status='collection_review'").fetchone()[0]
        text = (
            "<b>📊 CNMuse 运行简报</b>\n\n"
            f"💃 <b>已关注艺人：</b>{sub_actors} 位\n"
            f"🎬 <b>片库总收录：</b>{total_videos} 部（Emby 已入库 {in_emby} 部）\n"
            f"⚠️ <b>待人工处理：</b>冲突 {conflicts} 项 · 合集确认 {reviews} 项"
        )
        public_url = str(get_setting("cnmuse_public_url", "") or "").strip().rstrip("/")
        markup = (
            {"inline_keyboard": [[{"text": "📋 打开工作台", "url": f"{public_url}/?tab=workbench"}]]}
            if public_url.startswith(("https://", "http://"))
            else None
        )
        self._send_html(chat_id, text, reply_markup=markup)

    def _build_actor_buttons(self, item: Dict[str, Any], public_url: str) -> List[List[Dict[str, Any]]]:
        rows: List[List[Dict[str, Any]]] = []
        if not item.get("is_subscribed"):
            tok = self.tokens.put({
                "kind": "actor",
                "name": item["name"],
                "tag_url": item["tag_url"],
                "wordpress_tag_id": item.get("wordpress_tag_id"),
                "tag_slug": item.get("tag_slug") or "",
                "video_count": item.get("video_count") or 0,
            })
            short_name = item["name"][:10]
            rows.append([
                {"text": f"⭐ 关注 {short_name}(今日起)", "callback_data": f"sub:{tok}:today"},
                {"text": "📅 近30天", "callback_data": f"sub:{tok}:30_days"},
                {"text": "📚 全部补录", "callback_data": f"sub:{tok}:all"},
            ])
        link_row: List[Dict[str, Any]] = []
        if str(item.get("tag_url") or "").startswith(("https://", "http://")):
            link_row.append({"text": "🔗 原站作品页", "url": item["tag_url"]})
        if public_url.startswith(("https://", "http://")) and item.get("exists_locally"):
            link_row.append({
                "text": "👤 CNMuse 档案",
                "url": f"{public_url}/?tab=actors&q={quote(str(item.get('canonical_name') or item['name']), safe='')}",
            })
        if link_row:
            rows.append(link_row)
        return rows

    def _send_actor_results(self, chat_id: str, query: str, items: List[Dict[str, Any]]) -> None:
        public_url = str(get_setting("cnmuse_public_url", "") or "").strip().rstrip("/")
        featured = items[:3]
        overflow = items[3:]

        for item in featured:
            name = html_lib.escape(item["name"])
            status_tag = (
                f"✅ 已关注（{html_lib.escape(item.get('subscription_start_date') or '默认')}）"
                if item.get("is_subscribed")
                else ("📦 本地已收录" if item.get("exists_locally") else "🆕 原站新发现")
            )
            lines = [f"💃 <b>{name}</b> · 原站 {item['video_count']} 部 · {status_tag}"]
            recent_works = item.get("recent_works") or []
            if recent_works:
                lines.append("\n🎬 <b>代表 / 近期作品：</b>")
                for w in recent_works[:3]:
                    w_code = html_lib.escape(str(w.get("code") or ""))
                    w_title = html_lib.escape(str(w.get("title") or w_code)[:34])
                    w_date = html_lib.escape(str(w.get("publish_time") or ""))
                    date_suffix = f" ({w_date})" if w_date else ""
                    if w_code:
                        lines.append(f"• <code>{w_code}</code> {w_title}{date_suffix}")
                    else:
                        lines.append(f"• {w_title}{date_suffix}")
            rows = self._build_actor_buttons(item, public_url)
            markup = {"inline_keyboard": rows} if rows else None
            self._send_photo_card(
                chat_id,
                "\n".join(lines),
                cover_url=str(item.get("cover_url") or ""),
                reply_markup=markup,
            )

        if overflow:
            lines = [f"<b>🔎 更多演员结果：{html_lib.escape(query)}</b>\n"]
            keyboard: List[List[Dict[str, Any]]] = []
            for idx, item in enumerate(overflow, len(featured) + 1):
                name = html_lib.escape(item["name"])
                status_tag = (
                    f"✅ 已关注（{html_lib.escape(item.get('subscription_start_date') or '默认')}）"
                    if item.get("is_subscribed")
                    else ("📦 本地已收录" if item.get("exists_locally") else "🆕 原站新发现")
                )
                lines.append(f"{idx}. <b>{name}</b> · 原站 {item['video_count']} 部 · {status_tag}")
                if not item.get("is_subscribed"):
                    keyboard.extend(self._build_actor_buttons(item, public_url)[:1])
            markup = {"inline_keyboard": keyboard} if keyboard else None
            self._send_html(chat_id, "\n".join(lines), reply_markup=markup)

    def _build_video_buttons(self, item: Dict[str, Any], public_url: str) -> List[Dict[str, Any]]:
        code = item["code"]
        row_btns: List[Dict[str, Any]] = []
        if not item.get("in_emby"):
            tok = self.tokens.put({"kind": "video", "detail_url": item["detail_url"], "code": code})
            row_btns.append({"text": f"📥 采集转存 {code[:14]}", "callback_data": f"vid:{tok}:push"})
            if not item.get("in_local"):
                row_btns.append({"text": "💾 仅入库", "callback_data": f"vid:{tok}:import"})
        elif public_url.startswith(("https://", "http://")):
            row_btns.append({"text": f"🎬 片库查看 {code[:14]}", "url": f"{public_url}/?tab=library&q={quote(code, safe='')}"})
        if str(item.get("detail_url") or "").startswith(("https://", "http://")):
            row_btns.append({"text": "🔗 原站", "url": item["detail_url"]})
        return row_btns

    def _send_video_results(self, chat_id: str, query: str, items: List[Dict[str, Any]]) -> None:
        public_url = str(get_setting("cnmuse_public_url", "") or "").strip().rstrip("/")
        featured = items[:3]
        overflow = items[3:]

        for item in featured:
            code = item["code"]
            actors_txt = "、".join(item.get("actors") or []) or "未知艺人"
            status_txt = "✅ 已入库 Emby" if item.get("in_emby") else ("📦 本地已收录" if item.get("in_local") else "🆕 未收录")
            exact_txt = " [精准]" if item.get("exact_code_match") else ""
            caption = (
                f"🎬 <b>{html_lib.escape(item['title'][:80])}</b>\n"
                f"🏷 <code>{html_lib.escape(code)}</code>{exact_txt} · 📅 {html_lib.escape(item.get('publish_time') or '-')}\n"
                f"💃 {html_lib.escape(actors_txt)} · {status_txt}"
            )
            row_btns = self._build_video_buttons(item, public_url)
            markup = {"inline_keyboard": [row_btns]} if row_btns else None
            self._send_photo_card(
                chat_id,
                caption,
                cover_url=str(item.get("cover_url") or ""),
                reply_markup=markup,
            )

        if overflow:
            lines = [f"<b>🎬 更多影视结果：{html_lib.escape(query)}</b>\n"]
            keyboard: List[List[Dict[str, Any]]] = []
            for idx, item in enumerate(overflow, len(featured) + 1):
                code = item["code"]
                actors_txt = "、".join(item.get("actors") or []) or "未知艺人"
                status_txt = "✅ 已入库 Emby" if item.get("in_emby") else ("📦 本地已收录" if item.get("in_local") else "🆕 未收录")
                lines.append(
                    f"{idx}. <code>{html_lib.escape(code)}</code> · {html_lib.escape(item['title'][:40])}\n"
                    f"   💃 {html_lib.escape(actors_txt)} · 📅 {html_lib.escape(item.get('publish_time') or '-')} · {status_txt}"
                )
                row_btns = self._build_video_buttons(item, public_url)
                if row_btns:
                    keyboard.append(row_btns)
            markup = {"inline_keyboard": keyboard} if keyboard else None
            self._send_html(chat_id, "\n".join(lines), reply_markup=markup)

    def _handle_smart_search(self, chat_id: str, query: str) -> None:
        try:
            actor_res = source_search.search_source_actors(query, limit=5)
        except (ValueError, source_search.SourceSearchUpstreamError) as exc:
            self._send_html(chat_id, f"⚠️ 搜索失败：{html_lib.escape(str(exc))}")
            return
        actor_items = actor_res.get("items") or []
        if actor_items:
            self._send_actor_results(chat_id, query, actor_items)
            return
        try:
            video_res = source_search.search_source_videos(query, limit=5)
        except (ValueError, source_search.SourceSearchUpstreamError) as exc:
            self._send_html(chat_id, f"⚠️ 搜索影视失败：{html_lib.escape(str(exc))}")
            return
        video_items = video_res.get("items") or []
        if video_items:
            self._send_video_results(chat_id, query, video_items)
            return
        self._send_html(chat_id, f"未在原站找到与「<b>{html_lib.escape(query)}</b>」匹配的演员或影片。")

    def _handle_sub_search(self, chat_id: str, query: str) -> None:
        if not query:
            self._send_html(chat_id, "请在指令后填写演员名称，例如：<code>/sub NANA</code>")
            return
        try:
            res = source_search.search_source_actors(query, limit=5)
        except (ValueError, source_search.SourceSearchUpstreamError) as exc:
            self._send_html(chat_id, f"⚠️ 搜索演员失败：{html_lib.escape(str(exc))}")
            return
        items = res.get("items") or []
        if not items:
            self._send_html(chat_id, f"未在原站找到与「<b>{html_lib.escape(query)}</b>」匹配的演员标签。")
            return
        self._send_actor_results(chat_id, query, items)

    def _handle_video_search(self, chat_id: str, query: str) -> None:
        if not query:
            self._send_html(chat_id, "请在指令后填写番号或片名，例如：<code>/search TX-4165</code>")
            return
        try:
            res = source_search.search_source_videos(query, limit=5)
        except (ValueError, source_search.SourceSearchUpstreamError) as exc:
            self._send_html(chat_id, f"⚠️ 搜索影视失败：{html_lib.escape(str(exc))}")
            return
        items = res.get("items") or []
        if not items:
            self._send_html(chat_id, f"未在原站找到与「<b>{html_lib.escape(query)}</b>」匹配的影片。")
            return
        self._send_video_results(chat_id, query, items)

    def _handle_callback_query(self, cb: Dict[str, Any], allowed: set[str]) -> Dict[str, Any]:
        cb_id = str(cb.get("id") or "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
        if not chat_id or chat_id not in allowed:
            return {"ignored": "unauthorized"}

        data = str(cb.get("data") or "").strip()
        parts = data.split(":")
        if len(parts) != 3 or parts[0] not in {"sub", "vid"}:
            self._answer_callback(cb_id, "无效操作")
            return {"handled": "callback_invalid"}

        prefix, token, mode = parts
        stored = self.tokens.get(token)
        if not stored:
            self._answer_callback(cb_id, "该操作已过期，请重新发送搜索指令", show_alert=True)
            return {"handled": "callback_expired"}

        if prefix == "sub" and stored.get("kind") == "actor":
            if mode not in {"today", "30_days", "all", "import"}:
                self._answer_callback(cb_id, "无效订阅模式")
                return {"handled": "callback_invalid"}
            self._answer_callback(cb_id, "正在处理关注订阅…")
            try:
                res = source_search.import_and_subscribe_actor(
                    name=stored["name"],
                    tag_url=stored["tag_url"],
                    wordpress_tag_id=stored.get("wordpress_tag_id"),
                    tag_slug=stored.get("tag_slug") or "",
                    video_count=stored.get("video_count") or 0,
                    subscribe=(mode != "import"),
                    start_date="today" if mode == "import" else mode,
                    backfill_history=(mode in {"30_days", "all"}),
                )
                label = {"today": "今日起", "30_days": "近 30 天", "all": "全部历史补录", "import": "仅收录"}.get(mode, mode)
                self._send_html(
                    chat_id,
                    f"✅ 已完成：<b>{html_lib.escape(res['name'])}</b>（{label}）"
                    + (f"\n同步任务：#{res['job_id']}" if res.get("job_id") else ""),
                )
            except (ValueError, source_search.SourceSearchUpstreamError) as exc:
                self._send_html(chat_id, f"⚠️ 关注失败：{html_lib.escape(str(exc))}")
            return {"handled": "callback_sub"}

        if prefix == "vid" and stored.get("kind") == "video":
            if mode not in {"push", "import"}:
                self._answer_callback(cb_id, "无效采集模式")
                return {"handled": "callback_invalid"}
            self._answer_callback(cb_id, "正在抓取原站详情并处理…")
            try:
                res = source_search.import_source_video(stored["detail_url"], auto_push=(mode == "push"))
                v = res.get("video") or {}
                code = html_lib.escape(str(v.get("code") or stored.get("code") or ""))
                title = html_lib.escape(str(v.get("title") or code))
                if res.get("pushed"):
                    status = "已采集入库并提交 CD2 转存 ✅"
                elif res.get("push_skipped_reason"):
                    status = f"已入库（未自动转存：{html_lib.escape(res['push_skipped_reason'])}）"
                else:
                    status = "已采集入库片库 ✅"
                self._send_html(chat_id, f"🎬 <b>{title}</b>\n🏷 <code>{code}</code>\n{status}")
            except (ValueError, source_search.SourceSearchUpstreamError) as exc:
                self._send_html(chat_id, f"⚠️ 采集失败：{html_lib.escape(str(exc))}")
            return {"handled": "callback_vid"}

        self._answer_callback(cb_id, "该操作已失效")
        return {"handled": "callback_expired"}


_bot_service = TelegramBotService()


def _poll_loop(stop_event: threading.Event, token: str) -> None:
    offset = 0
    backoff_idx = 0
    _bot_service.register_menu_commands()
    log_event("INFO", "Telegram Bot 交互长轮询已启动", "telegram_bot")
    while not stop_event.is_set():
        try:
            resp = requests.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={
                    "timeout": 25,
                    "offset": offset,
                    "allowed_updates": '["message","callback_query"]',
                },
                proxies=proxy_map(),
                timeout=35,
            )
            if resp.status_code != 200:
                delay = _BACKOFF_SECONDS[min(backoff_idx, len(_BACKOFF_SECONDS) - 1)]
                backoff_idx += 1
                log_event("WARNING", f"Telegram Bot 轮询返回 HTTP {resp.status_code}，{delay}s 后重试", "telegram_bot")
                stop_event.wait(delay)
                continue
            data = resp.json()
            if not isinstance(data, dict) or data.get("ok") is not True:
                delay = _BACKOFF_SECONDS[min(backoff_idx, len(_BACKOFF_SECONDS) - 1)]
                backoff_idx += 1
                stop_event.wait(delay)
                continue
            backoff_idx = 0
            for update in data.get("result") or []:
                if isinstance(update, dict):
                    uid = update.get("update_id")
                    if isinstance(uid, int):
                        offset = max(offset, uid + 1)
                    try:
                        _bot_service.handle_update(update)
                    except Exception:
                        log_event("WARNING", "Telegram Bot 指令处理异常，已忽略当前消息", "telegram_bot")
        except requests.RequestException:
            delay = _BACKOFF_SECONDS[min(backoff_idx, len(_BACKOFF_SECONDS) - 1)]
            backoff_idx += 1
            stop_event.wait(delay)
        except Exception:
            delay = _BACKOFF_SECONDS[min(backoff_idx, len(_BACKOFF_SECONDS) - 1)]
            backoff_idx += 1
            stop_event.wait(delay)
    log_event("INFO", "Telegram Bot 交互长轮询已停止", "telegram_bot")


def stop_telegram_bot_poller() -> None:
    global _poller_thread, _poller_stop, _poller_token
    with _poller_lock:
        stop_evt = _poller_stop
        thread = _poller_thread
        _poller_stop = None
        _poller_thread = None
        _poller_token = ""
    if stop_evt is not None:
        stop_evt.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)


def sync_telegram_bot_poller() -> bool:
    """Start, restart, or stop the single Telegram Bot poller based on current settings."""
    global _poller_thread, _poller_stop, _poller_token
    enabled = str(get_setting("telegram_bot_commands_enabled", "false") or "false").strip().lower() == "true"
    token = str(get_setting("telegram_bot_token", "") or "").strip()
    chats = allowed_chat_ids()
    should_run = enabled and bool(token) and bool(chats)

    with _poller_lock:
        if not should_run:
            stop_evt = _poller_stop
            _poller_stop = None
            _poller_thread = None
            _poller_token = ""
            if stop_evt is not None:
                stop_evt.set()
            return False

        if _poller_thread is not None and _poller_thread.is_alive() and _poller_token == token:
            return True

        if _poller_stop is not None:
            _poller_stop.set()
        stop_evt = threading.Event()
        thread = threading.Thread(
            target=_poll_loop,
            args=(stop_evt, token),
            name="cnmuse-telegram-bot-poller",
            daemon=True,
        )
        _poller_stop = stop_evt
        _poller_thread = thread
        _poller_token = token
        thread.start()
        return True
