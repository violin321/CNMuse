import requests
import json
import html
import os
import re
import urllib.parse
from app.network_proxy import proxy_map
from datetime import datetime
from typing import Optional, Dict, Any
from app.database import DEFAULT_TELEGRAM_TEMPLATES, get_setting, log_event

class Notifier:
    @staticmethod
    def _html_escape(text: str) -> str:
        return html.escape(str(text or ""), quote=True)

    @classmethod
    def _parse_content_kv(cls, text: str) -> Dict[str, str]:
        res = {}
        if not text:
            return res
        lines = text.strip().split(chr(10))
        overview_lines = []
        in_overview = False

        for l in lines:
            line = l.strip()
            if not line:
                continue
            if line.startswith("•") or line.startswith("-"):
                line = line.lstrip("•-").strip()

            if any(line.startswith(k) for k in ["简介", "详情", "作品简介", "剧情简介", "处理详情", "告警原因", "兜底处理"]):
                in_overview = True
                overview_lines.append(line)
                continue

            if ":" in line or "：" in line:
                parts = re.split(r"[:：]", line, maxsplit=1)
                k = parts[0].strip()
                v = parts[1].strip()
                res[k] = v
            elif in_overview:
                overview_lines.append(line)

        if overview_lines:
            res["overview"] = chr(10).join(overview_lines)
        return res

    @classmethod
    def _render_template(cls, template: str, values: Dict[str, Any]) -> str:
        """Render a small, safe Telegram-HTML template language.

        Supported syntax is ``{{field}}`` and ``{% if field %}...{% endif %}``.
        Values are escaped; static HTML in the template remains available for
        links, bold labels and blockquotes. Unknown fields render empty.
        """
        rendered = str(template or "")
        conditional = re.compile(r"\{%\s*if\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*%\}(.*?)\{%\s*endif\s*%\}", re.S)
        while True:
            updated = conditional.sub(
                lambda m: m.group(2) if values.get(m.group(1)) else "", rendered
            )
            if updated == rendered:
                break
            rendered = updated
        for key, value in values.items():
            escaped = cls._html_escape(value)
            rendered = re.sub(r"\{\{\s*" + re.escape(key) + r"\s*\}\}", escaped, rendered)
        rendered = re.sub(r"\{\{[^{}]+\}\}", "", rendered)
        return rendered.strip()[:3900]

    @classmethod
    def format_telegram_message(cls, title: str, content: str, event_type: str = "info", extra: Optional[Dict[str, Any]] = None) -> str:
        """
        将通知内容格式化为现代高颜值 Telegram HTML 卡片消息
        """
        extra = extra or {}
        parsed = cls._parse_content_kv(content)

        code = extra.get("code") or parsed.get("番号") or parsed.get("code") or ""
        actor = extra.get("actor") or extra.get("actor_name") or parsed.get("演员") or parsed.get("艺人") or ""
        video_title = extra.get("title") or parsed.get("片名") or ""
        dest_folder = extra.get("dest_folder") or parsed.get("路径") or parsed.get("目标网盘") or parsed.get("归档目录") or ""
        detail_url = extra.get("detail_url") or parsed.get("原站") or parsed.get("链接") or parsed.get("详情页") or ""
        category = extra.get("category") or parsed.get("分类") or ""
        publish_time = extra.get("publish_time") or parsed.get("发布") or parsed.get("发布日期") or parsed.get("发布时间") or ""
        magnet = extra.get("magnet") or parsed.get("磁力") or parsed.get("磁力链接") or ""
        overview = extra.get("overview") or parsed.get("overview") or parsed.get("简介") or parsed.get("剧情简介") or ""

        clean_title = title.strip()

        template_key = {
            "download_push": "telegram_template_download",
            "subscription": "telegram_template_subscription",
            "mdc_success": "telegram_template_mdc_success",
            "clean_organize": "telegram_template_clean",
            "mdc_fallback": "telegram_template_fallback",
        }.get(event_type)
        configured_template = (
            get_setting(template_key, "") or DEFAULT_TELEGRAM_TEMPLATES.get(template_key, "")
            if template_key else ""
        )
        if configured_template:
            values = {
                "title": video_title or clean_title,
                "title_year": (str(publish_time)[:4] if publish_time else ""),
                "code": code, "actor": actor, "username": extra.get("username", ""),
                "category": category, "publish_time": publish_time,
                "dest_folder": dest_folder, "detail_url": detail_url,
                "overview": overview, "magnet": magnet,
                "transfer_label": extra.get("transfer_label", ""),
                "subscription_range": extra.get("subscription_range", ""),
                "history_mode": extra.get("history_mode", ""),
                "sync_mode": extra.get("sync_mode", ""),
                "event": event_type,
            }
            return cls._render_template(configured_template, values)

        lines = []

        if event_type == "download_push" or "推送下载" in clean_title or "已推送" in clean_title:
            display_title = video_title or clean_title.replace("已推送下载:", "").strip()
            lines.append(f"🎞 <b>{cls._html_escape(display_title)} 已推送转存</b>" + chr(10))
            if code:
                lines.append(f"🏷 <b>番号：</b><code>{cls._html_escape(code)}</code>")
            if actor:
                lines.append(f"💃 <b>演员：</b>{cls._html_escape(actor)}")
            if category:
                lines.append(f"🎬 <b>厂牌：</b>{cls._html_escape(category)}")
            if publish_time:
                lines.append(f"📅 <b>发布：</b>{cls._html_escape(publish_time)}")
            if dest_folder:
                lines.append(f"📂 <b>网盘：</b><code>{cls._html_escape(dest_folder)}</code>")
            if detail_url:
                lines.append(f'🔗 <b>原站：</b><a href="{cls._html_escape(detail_url)}">打开 Madouqu 页面</a>')
            if magnet:
                lines.append(f"🧲 <b>磁力：</b><code>{cls._html_escape(magnet[:48])}...</code>")
            if overview:
                ov_text = overview.replace("简介:", "").replace("简介：", "").strip()
                lines.append(chr(10) + f"🍿 <b>作品简介：</b>" + chr(10) + f"<blockquote>{cls._html_escape(ov_text)}</blockquote>")

        elif event_type == "clean_organize" or "洗版完成" in clean_title:
            display_title = video_title or clean_title.replace("影片洗版完成:", "").strip()
            lines.append(f"🧼 <b>{cls._html_escape(display_title)} 洗版归档就绪</b>" + chr(10))
            if code:
                lines.append(f"🏷 <b>番号：</b><code>{cls._html_escape(code)}</code>")
            if actor:
                lines.append(f"💃 <b>演员：</b>{cls._html_escape(actor)}")
            junk = parsed.get("广告清理") or parsed.get("去广告清理") or "已粉碎广告垃圾与非视频外链"
            lines.append(f"🧹 <b>去广告清理：</b>{cls._html_escape(junk)}")
            main_v = parsed.get("主视频") or parsed.get("主视频文件") or ""
            if main_v:
                lines.append(f"🎬 <b>主视频文件：</b><code>{cls._html_escape(main_v)}</code>")
            lines.append(f"🗂 <b>媒体资料：</b>请在媒体库核对 NFO 与海报保存结果")
            if dest_folder:
                lines.append(f"📂 <b>归档目录：</b><code>{cls._html_escape(dest_folder)}</code>")
            lines.append(chr(10) + f"🍿 <b>媒体中心：</b>" + chr(10) + f"<blockquote>主视频已整理；Emby / Jellyfin 入库仍需扫描并核对。</blockquote>")

        elif event_type == "mdc_success" or "MDC-NG 刮削" in clean_title:
            lines.append(f"🎉 <b>{cls._html_escape(clean_title)}</b>" + chr(10))
            if code:
                lines.append(f"🏷 <b>番号：</b><code>{cls._html_escape(code)}</code>")
            if video_title:
                lines.append(f"🎬 <b>片名：</b>{cls._html_escape(video_title)}")
            if actor:
                lines.append(f"💃 <b>演员：</b>{cls._html_escape(actor)}")
            lines.append(f"⚙️ <b>MDC-NG 处理：</b>已收到刮削成功回调")
            lines.append(f"⏳ <b>媒体联动：</b>Emby 入库状态待单独比对确认")
            if overview:
                lines.append(chr(10) + f"🍿 <b>处理详情：</b>" + chr(10) + f"<blockquote>{cls._html_escape(overview)}</blockquote>")

        elif event_type == "mdc_fallback" or "洗版兜底" in clean_title:
            lines.append(f"🛡️ <b>MDC-NG 异常 · CNMuse 洗版兜底接管</b>" + chr(10))
            if code:
                lines.append(f"🏷 <b>番号：</b><code>{cls._html_escape(code)}</code>")
            if video_title:
                lines.append(f"🎬 <b>片名：</b>{cls._html_escape(video_title)}")
            if actor:
                lines.append(f"💃 <b>演员：</b>{cls._html_escape(actor)}")
            err = parsed.get("告警原因") or "元数据抓取异常"
            lines.append(f"⚠️ <b>告警原因：</b><code>{cls._html_escape(err)}</code>")
            lines.append(f"🛡️ <b>兜底处理：</b>已确认主视频并完成目录洗版；海报与 NFO 请在媒体库核对")
            lines.append(f"⏳ <b>入库状态：</b>仍需 Emby / Jellyfin 独立扫描确认")

        elif event_type == "test":
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            lines.append(f"🎉 <b>CNMuse 消息通知通道测试</b>" + chr(10))
            lines.append(f"📡 <b>通知通道：</b><code>Telegram Bot</code>")
            lines.append(f"⏰ <b>发送时间：</b><code>{now_str}</code>")
            lines.append(f"🤖 <b>调度引擎：</b>CNMuse 影视资产调度中心")
            lines.append(chr(10) + f"✨ <b>系统状态：</b>" + chr(10) + f"<blockquote>这仅验证 Telegram 消息通道；转存、刮削与 Emby 入库需分别核验。</blockquote>")

        else:
            lines.append(f"<b>{cls._html_escape(clean_title)}</b>" + chr(10))
            raw_lines = content.strip().split(chr(10))
            for rl in raw_lines:
                rl = rl.strip()
                if not rl:
                    continue
                if rl.startswith("•") or rl.startswith("-"):
                    rl = rl.lstrip("•-").strip()
                if ":" in rl or "：" in rl:
                    k, v = re.split(r"[:：]", rl, maxsplit=1)
                    lines.append(f"• <b>{cls._html_escape(k.strip())}：</b><code>{cls._html_escape(v.strip())}</code>")
                else:
                    lines.append(f"{cls._html_escape(rl)}")

        lines.append(chr(10) + f"🤖 <i>CNMuse 影视资产调度中心</i>")
        return chr(10).join(lines)

    @staticmethod
    def _post_checked(url: str, *, json_data=None, form_data=None, files_data=None, channel: str) -> None:
        response = requests.post(
            url, json=json_data if files_data is None else None,
            data=form_data, files=files_data, timeout=8,
            # Only Telegram uses the outbound proxy; LAN/custom webhooks stay unchanged.
            **({"proxies": proxy_map()} if channel == "telegram" else {}),
        )
        # Telegram returns a useful JSON description even for HTTP 4xx. Read it
        # before raise_for_status so diagnostics stay actionable without logging
        # the token-bearing request URL.
        try:
            body = response.json()
        except ValueError:
            body = {}
        if getattr(response, "status_code", 200) >= 400:
            if channel == "telegram" and isinstance(body, dict):
                description = str(body.get("description") or f"HTTP {response.status_code}")[:180]
                raise ValueError(f"Telegram 返回失败：{description}")
            response.raise_for_status()
        if not isinstance(body, dict):
            raise ValueError(f"{channel} 返回了无效响应")
        if channel == "telegram" and body.get("ok") is not True:
            description = str(body.get("description") or "未知原因")[:180]
            raise ValueError(f"Telegram 返回失败：{description}")
        if channel in ("wecom", "dingtalk") and body.get("errcode", 0) != 0:
            raise ValueError(f"{channel} 返回失败")
        if channel == "feishu" and body.get("code", 0) != 0:
            raise ValueError("飞书返回失败")
        if channel == "serverchan" and body.get("code", 0) != 0:
            raise ValueError("Server酱返回失败")
        if channel == "bark" and body.get("code", 200) not in (200, 0):
            raise ValueError("Bark 返回失败")

    @staticmethod
    def _cached_cover_bytes(cover_url: str) -> Optional[bytes]:
        """Read an already validated UI cover cache entry for Telegram upload."""
        if not cover_url or not cover_url.startswith(("https://", "http://")):
            return None
        try:
            from app import database as database_module
            from app.cover_cache import cache_path, read_cached_cover
            covers_dir = os.path.join(database_module.DATA_DIR, "covers")
            return read_cached_cover(cache_path(covers_dir, cover_url))
        except Exception:
            return None

    @classmethod
    def send_notification(cls, title: str, content: str, cover_url: Optional[str] = None, event_type: str = "info", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Return the provider's actual acknowledgement; never claim success on exception."""
        from app.notifications import record_event
        record_event(title, content, event_type=event_type, code=(extra or {}).get('code', ''))
        if get_setting("webhook_enabled", "false").lower() != "true":
            return {"success": False, "error": "通知未启用"}
        channel = get_setting("webhook_type", "bark").lower()
        try:
            if channel == "telegram":
                token = get_setting("telegram_bot_token", "").strip()
                chat_id = get_setting("telegram_chat_id", "").strip()
                if not token or not chat_id:
                    raise ValueError("未配置 Telegram Bot Token 或 Chat ID")
                msg = cls.format_telegram_message(title, content, event_type, extra)
                # Keep rich HTML for normal messages. Very long messages fall back to
                # safely escaped, bounded plain content rather than invalid nested HTML.
                if len(msg) > 3900:
                    msg = f"<b>{cls._html_escape(title[:180])}</b>\n{cls._html_escape(content[:3000])}…"
                url = f"https://api.telegram.org/bot{token}"
                photo_sent = False
                if cover_url and cover_url.startswith(("https://", "http://")):
                    caption = msg if len(msg) <= 900 else f"<b>{cls._html_escape(title[:180])}</b>"
                    try:
                        cls._post_checked(f"{url}/sendPhoto", json_data={
                            "chat_id": chat_id, "photo": cover_url, "caption": caption, "parse_mode": "HTML"
                        }, channel=channel)
                        photo_sent = True
                    except (requests.RequestException, ValueError) as exc:
                        reason = str(exc) if isinstance(exc, ValueError) else "网络或 HTTP 请求失败"
                        cached_cover = cls._cached_cover_bytes(cover_url)
                        if cached_cover:
                            log_event(
                                "WARNING",
                                f"Telegram 无法拉取远程封面（{reason}），改用 CNMuse 缓存上传",
                                "notifier",
                            )
                            try:
                                cls._post_checked(
                                    f"{url}/sendPhoto",
                                    form_data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
                                    files_data={"photo": ("cover.jpg", cached_cover, "image/jpeg")},
                                    channel=channel,
                                )
                                photo_sent = True
                            except (requests.RequestException, ValueError) as upload_exc:
                                upload_reason = str(upload_exc) if isinstance(upload_exc, ValueError) else "网络或 HTTP 请求失败"
                                log_event(
                                    "WARNING",
                                    f"Telegram 缓存封面上传失败（{upload_reason}），尝试文字消息",
                                    "notifier",
                                )
                        else:
                            log_event(
                                "WARNING",
                                f"Telegram 无法拉取远程封面（{reason}），且本地无缓存，尝试文字消息",
                                "notifier",
                            )
                if not photo_sent or len(msg) > 900:
                    cls._post_checked(f"{url}/sendMessage", json_data={
                        "chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True
                    }, channel=channel)
            elif channel == "bark":
                key = get_setting("bark_key", "").strip()
                if not key:
                    raise ValueError("未配置 Bark Key")
                payload = {"title": title, "body": content, "group": "CNMuse", "badge": 1}
                if cover_url:
                    payload.update(icon=cover_url, image=cover_url)
                cls._post_checked(f"{get_setting('bark_server_url', 'https://api.day.app').rstrip('/')}/{key}", json_data=payload, channel=channel)
            elif channel == "wecom":
                url = get_setting("webhook_url", "").strip()
                if not url:
                    raise ValueError("未配置企业微信 Webhook")
                text = f"### {title}\n{content}"
                if cover_url:
                    text += f"\n\n![封面]({cover_url})"
                cls._post_checked(url, json_data={"msgtype": "markdown", "markdown": {"content": text}}, channel=channel)
            elif channel == "feishu":
                url = get_setting("feishu_webhook_url", "").strip() or get_setting("webhook_url", "").strip()
                if not url:
                    raise ValueError("未配置飞书 Webhook")
                cls._post_checked(url, json_data={"msg_type": "interactive", "card": {
                    "header": {"title": {"tag": "plain_text", "content": title}},
                    "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
                }}, channel=channel)
            elif channel == "dingtalk":
                url = get_setting("dingtalk_access_token", "").strip() or get_setting("webhook_url", "").strip()
                if not url:
                    raise ValueError("未配置钉钉 Webhook")
                cls._post_checked(url, json_data={"msgtype": "markdown", "markdown": {
                    "title": title, "text": f"### {title}\n\n{content}"
                }}, channel=channel)
            elif channel == "serverchan":
                key = get_setting("serverchan_sendkey", "").strip()
                if not key:
                    raise ValueError("未配置 Server酱 SendKey")
                cls._post_checked(f"https://sctapi.ftqq.com/{key}.send", form_data={"title": title, "desp": content}, channel=channel)
            elif channel == "generic":
                url = get_setting("webhook_url", "").strip()
                if not url:
                    raise ValueError("未配置 Webhook URL")
                cls._post_checked(url, json_data={"title": title, "content": content, "cover_url": cover_url,
                    "event_type": event_type, "timestamp": datetime.now().isoformat(), "extra": extra or {}}, channel=channel)
            else:
                raise ValueError("未知通知通道")
            log_event("INFO", f"[{channel}] 通知已由服务端接收: {title}", "notifier")
            return {"success": True, "message": f"{channel} 服务端已接收通知"}
        except (requests.RequestException, ValueError) as exc:
            # Requests exceptions may contain token-bearing URLs: never log the raw exception.
            reason = str(exc) if isinstance(exc, ValueError) else "网络或 HTTP 请求失败"
            log_event("WARNING", f"[{channel}] 通知发送失败: {reason}", "notifier")
            record_event('外部通知发送失败', f'通知渠道：{channel}\n原因：{reason}\n原消息已保留在站内通知中。', event_type='delivery_failed')
            return {"success": False, "error": reason}

    @classmethod
    def _send_nonblocking(cls, title: str, content: str, *, cover_url: Optional[str] = None,
                          event_type: str = "info", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Best-effort event delivery; notification failures never undo completed work."""
        try:
            return cls.send_notification(
                title=title, content=content, cover_url=cover_url,
                event_type=event_type, extra=extra,
            )
        except Exception:
            # Notification is a side channel. Do not turn a committed subscription
            # or accepted CD2 task into a failed user action because formatting,
            # settings I/O, or a provider adapter raised unexpectedly.
            log_event("WARNING", f"事件通知处理异常: {event_type}", "notifier")
            return {"success": False, "error": "通知处理异常；主操作已完成"}

    @classmethod
    def send_download_accepted(cls, video: Any, push_result: Dict[str, Any]) -> Dict[str, Any]:
        """Notify only after CD2 has accepted or safely reconciled a transfer."""
        if not push_result.get("success"):
            return {"success": False, "error": "CD2 任务未成功，不发送转存通知"}
        data = dict(video) if not isinstance(video, dict) else dict(video)
        outcome = str(push_result.get("transfer_outcome") or "submitted")
        labels = {
            "submitted": "已推送转存",
            "remote_existing_staging": "CD2 远端已有，等待整理",
            "remote_existing_final": "已在媒体库",
        }
        transfer_label = "合集已归档" if push_result.get("collection_archived") else labels.get(outcome, "CD2 任务已接受")
        publish_time = str(data.get("publish_time") or "")[:10]
        extra = {
            "title": data.get("title") or data.get("code") or "未命名作品",
            "code": data.get("code") or "",
            "actor": data.get("actor_name") or data.get("actor") or "",
            "category": data.get("category") or "",
            "publish_time": publish_time,
            "dest_folder": push_result.get("dest_folder") or "",
            "detail_url": data.get("detail_url") or "",
            "overview": data.get("overview") or "",
            "magnet": data.get("magnet") or "",
            "transfer_label": transfer_label,
            "media_type": data.get("media_type") or "movie",
        }
        content = (
            f"番号：{extra['code']}\n演员：{extra['actor']}\n厂牌：{extra['category']}\n"
            f"发布日期：{publish_time}\n存储路径：{extra['dest_folder']}\n原站链接：{extra['detail_url']}"
        )
        return cls._send_nonblocking(
            title=f"{extra['title']} · {transfer_label}",
            content=content,
            cover_url=data.get("cover_url") or None,
            event_type="collection_archive" if push_result.get("collection_archived") else "download_push",
            extra=extra,
        )

    @classmethod
    def send_collection_review(cls, video: Any, candidate_count: int) -> Dict[str, Any]:
        """Notify once when a downloaded title needs collection confirmation."""
        data = dict(video) if not isinstance(video, dict) else dict(video)
        count = max(2, int(candidate_count or 2))
        code = data.get("code") or ""
        title = data.get("title") or code or "未命名作品"
        extra = {
            "title": title,
            "code": code,
            "actor": data.get("actor_name") or "",
            "candidate_count": count,
            "detail_url": data.get("detail_url") or "",
        }
        content = (
            f"番号：{code}\n检测到：{count} 个不同主视频\n"
            "处理状态：已停止 MDC-NG 发布，等待确认是否归档为合集"
        )
        return cls._send_nonblocking(
            title=f"多视频待确认: [{code}]",
            content=content,
            cover_url=data.get("cover_url") or None,
            event_type="collection_review",
            extra=extra,
        )

    @classmethod
    def send_subscription_changed(
        cls, actor: str, subscribed: bool, start_date: Optional[str],
        *, backfill_queued: bool = False, sync_queued: bool = False,
    ) -> Dict[str, Any]:
        """Notify after the subscription state and its follow-up jobs are committed."""
        if subscribed:
            if start_date == "all":
                subscription_range = "全部历史作品"
            elif start_date:
                subscription_range = f"{start_date} 起"
            else:
                subscription_range = "从今天起"
            title = f"已关注艺人：{actor}"
            history_mode = "历史补录已排队（完成后按订阅范围逐部转存）" if backfill_queued else "未启用历史补录"
            sync_mode = "即时作品同步已排队" if sync_queued else "等待下一轮定时同步"
        else:
            subscription_range = "后续不再自动转存新作品"
            title = f"已取消关注：{actor}"
            history_mode = "已有片库记录保留"
            sync_mode = "后续关注同步已停止"
        extra = {
            "title": title,
            "actor": actor,
            "subscription_range": subscription_range,
            "history_mode": history_mode,
            "sync_mode": sync_mode,
        }
        return cls._send_nonblocking(
            title=title,
            content=(
                f"艺人：{actor}\n关注范围：{subscription_range}\n"
                f"历史补录：{history_mode}\n同步状态：{sync_mode}"
            ),
            event_type="subscription",
            extra=extra,
        )

    @classmethod
    def send_test_notification(cls) -> Dict[str, Any]:
        channel = get_setting("webhook_type", "bark").lower()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        title = "🎉 CNMuse 消息通知测试"
        content = f"通道：{channel.upper()}\n时间：{now}\n这是一条连通性测试，不代表转存、刮削或 Emby 已完成。"
        return cls.send_notification(title, content, event_type="test")
