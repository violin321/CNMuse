"""Validation and normalization for persisted control-plane settings."""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlsplit

BOOLEAN_KEYS = frozenset({
    "sync_on_subscribe", "webhook_enabled", "telegram_spoiler", "telegram_bot_commands_enabled", "emby_enabled", "emby_auto_sync",
    "cd2_enabled", "mdcng_enabled", "mdcng_auto_trigger",
    "mdcng_fallback_clean", "mdcng_require_metadata_verification", "scheduler_enabled",
    "auto_push_download",
    "source_recheck_enabled",
})
INTEGER_RANGES = {
    "max_pages_per_actor": (1, 50),
    "subscription_max_actors_per_video": (0, 20),
    "subscription_max_push_per_run": (0, 200),
    "source_recheck_interval_hours": (1, 168),
    "source_recheck_batch_size": (1, 100),
    "actor_update_interval_hours": (1, 24 * 30),
    "video_sync_interval_hours": (1, 24 * 30),
    "subscription_reconcile_interval_hours": (1, 24 * 30),
    "emby_sync_interval_minutes": (5, 24 * 60),
    "mdcng_publish_cooldown_seconds": (30, 3600),
    "mdcng_publish_lock_timeout_seconds": (120, 86400),
}
FLOAT_RANGES = {"request_delay": (0.1, 60.0)}
ENUM_VALUES = {
    "cd2_auth_type": {"token", "user_pass"},
    "webhook_type": {"bark", "wecom", "telegram", "feishu", "dingtalk", "serverchan", "generic"},
}
URL_KEYS = frozenset({
    "base_url", "cnmuse_public_url", "webhook_url", "wecom_webhook_url", "bark_server_url", "feishu_webhook_url",
    "emby_server_url", "emby_public_url", "cd2_server_url", "cd2_public_url",
    "mdcng_server_url", "mdcng_public_url", "flaresolverr_url",
})
OPTIONAL_URL_KEYS = frozenset({
    "cnmuse_public_url", "webhook_url", "wecom_webhook_url", "feishu_webhook_url", "emby_public_url",
    "cd2_public_url", "mdcng_public_url", "mdcng_server_url", "flaresolverr_url",
})
PATH_KEYS = frozenset({"cd2_dest_folder", "cd2_staging_folder", "cd2_collection_folder", "mdcng_nfo_root"})
ALLOWED_PATH_TOKENS = frozenset({"actor", "code", "title"})
MAX_SETTING_LENGTH = 4096
PART_SUFFIX_TOKENS = frozenset({"part", "part_letter"})


def _normalize_bool(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip().lower()
    if text not in {"true", "false"}:
        raise ValueError(f"{key} 必须为 true 或 false")
    return text


def _normalize_number(key: str, value: Any, minimum: float, maximum: float, integer: bool) -> str:
    try:
        if integer:
            # int(2.5) silently truncates a page count; reject fractional input.
            if isinstance(value, bool) or not re.fullmatch(r"[+-]?\d+", str(value).strip()):
                raise ValueError(f"{key} 必须是整数")
            number = int(str(value).strip())
        else:
            number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是有效数字") from exc
    if not minimum <= number <= maximum:
        raise ValueError(f"{key} 必须在 {minimum:g}–{maximum:g} 之间")
    return str(number if integer else format(number, "g"))


def _validate_url(key: str, value: str) -> str:
    value = value.strip().rstrip("/")
    if not value and key in OPTIONAL_URL_KEYS:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"{key} 必须是有效的 HTTP/HTTPS 服务地址，且不能在 URL 中携带账号密码")
    return value


def _validate_proxy(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname
            or any(char.isspace() for char in value) or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment):
        raise ValueError("proxy 必须是有效的 HTTP、HTTPS 或 SOCKS5 代理地址，不能包含路径、查询或空白")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("proxy 端口必须为 1–65535") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("proxy 端口必须为 1–65535")
    return value.rstrip("/")


def _validate_path(key: str, value: str) -> str:
    value = value.strip()
    if key in {"cd2_staging_folder", "mdcng_nfo_root"} and not value:
        return ""
    if not value.startswith("/"):
        raise ValueError(f"{key} 必须是以 / 开头的 CD2 绝对路径")
    if "\\" in value or "\n" in value or any(part in {".", ".."} for part in value.split("/")):
        raise ValueError(f"{key} 不能包含相对目录、反斜杠或换行")
    tokens = set(re.findall(r"\{([^{}]+)\}", value))
    if not tokens.issubset(ALLOWED_PATH_TOKENS) or re.sub(r"\{[^{}]+\}", "", value).count("{"):
        raise ValueError(f"{key} 仅支持 {{actor}}、{{code}}、{{title}} 变量")
    if "{" in re.sub(r"\{(?:actor|code|title)\}", "", value) or "}" in re.sub(r"\{(?:actor|code|title)\}", "", value):
        raise ValueError(f"{key} 包含无效路径变量")
    return re.sub(r"/+", "/", value).rstrip("/") or "/"



def _validate_source_aliases(value: str) -> str:
    aliases = []
    for raw in value.replace("\n", ",").split(","):
        item = raw.strip().lower()
        if not item:
            continue
        probe = item if "://" in item else f"https://{item}"
        parsed = urlsplit(probe)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"}:
            raise ValueError("source_url_aliases 只能填写逗号分隔的域名")
        host = parsed.hostname.lower().rstrip(".")
        if host not in aliases:
            aliases.append(host)
    return ",".join(aliases)


def _validate_telegram_chat_id_list(value: str) -> str:
    cleaned = []
    for part in re.split(r"[,，\s]+", str(value or "").strip()):
        if not part:
            continue
        if not re.fullmatch(r"-?\d{1,24}", part):
            raise ValueError("telegram_allowed_chat_ids 仅支持逗号分隔的数字 Chat ID")
        if part not in cleaned:
            cleaned.append(part)
    return ",".join(cleaned)


def _validate_part_suffix_template(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("mdcng_part_suffix_template 不能为空")
    if len(value) > 80 or any(char in value for char in ("/", "\\", "\n", "\r", "\x00")):
        raise ValueError("MDC-NG 分集后缀不能包含路径字符或换行")
    tokens = set(re.findall(r"\{([^{}]+)\}", value))
    if not tokens or not tokens.issubset(PART_SUFFIX_TOKENS):
        raise ValueError("MDC-NG 分集后缀仅支持 {part}、{part_letter}，且至少使用一个占位符")
    remaining = re.sub(r"\{(?:part|part_letter)\}", "", value)
    if "{" in remaining or "}" in remaining:
        raise ValueError("MDC-NG 分集后缀包含无效占位符")
    return value

def validate_settings_update(
    current: Mapping[str, Any],
    updates: Mapping[str, Any],
    allowed_keys: set[str] | frozenset[str],
    secret_keys: set[str] | frozenset[str],
) -> dict[str, str]:
    """Return a complete normalized settings snapshot or raise before any write."""
    merged = {key: str(value) for key, value in current.items() if key in allowed_keys}
    channels_json_updated = False
    for key, raw in updates.items():
        if key.endswith("_configured") or key == "notification_channels":
            continue
        if key not in allowed_keys:
            raise ValueError(f"未知设置项: {key}")
        if raw is None:
            if key in secret_keys:
                merged[key] = ""
                continue
            raise ValueError(f"{key} 不能留空")
        if key in secret_keys and raw == "":
            # Public settings intentionally return empty secret fields. Empty keeps
            # the stored value; explicit null above clears it.
            continue
        if key in BOOLEAN_KEYS:
            value = _normalize_bool(key, raw)
        elif key in INTEGER_RANGES:
            value = _normalize_number(key, raw, *INTEGER_RANGES[key], integer=True)
        elif key in FLOAT_RANGES:
            value = _normalize_number(key, raw, *FLOAT_RANGES[key], integer=False)
        else:
            value = str(raw).strip() if key not in secret_keys else str(raw)
            if len(value) > MAX_SETTING_LENGTH:
                raise ValueError(f"{key} 内容过长")
            if key in ENUM_VALUES and value not in ENUM_VALUES[key]:
                raise ValueError(f"{key} 不是受支持的选项")
            if key == "notification_channels_json":
                from app.notification_channels import validate_notification_channels_json
                value = validate_notification_channels_json(value)
                channels_json_updated = True
            elif key in URL_KEYS:
                value = _validate_url(key, value)
            elif key == "source_url_aliases":
                value = _validate_source_aliases(value)
            elif key == "telegram_allowed_chat_ids":
                value = _validate_telegram_chat_id_list(value)
            elif key == "proxy":
                value = _validate_proxy(value)
            elif key in PATH_KEYS:
                value = _validate_path(key, value)
            elif key == "mdcng_part_suffix_template":
                value = _validate_part_suffix_template(value)
            elif key == "user_agent" and not value:
                raise ValueError("user_agent 不能为空")
        merged[key] = value
    if channels_json_updated and merged.get("notification_channels_json"):
        from app.notification_channels import resolve_notification_channels
        resolved = resolve_notification_channels(merged)
        enabled_channels = [ch for ch, cfg in resolved.items() if cfg.get("enabled")]
        merged["webhook_enabled"] = "true" if enabled_channels else "false"
        if enabled_channels and merged.get("webhook_type") not in enabled_channels:
            merged["webhook_type"] = enabled_channels[0]
    return merged
