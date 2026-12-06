"""Pure leaf module for multi-channel notification routing constants and validation.

This module intentionally has zero internal ``app.*`` imports so ``database``,
``settings_validation``, ``notifier``, and ``notification_delivery`` can share
it without introducing import cycles.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Optional

SUPPORTED_CHANNELS = (
    "telegram",
    "bark",
    "wecom",
    "feishu",
    "dingtalk",
    "serverchan",
    "generic",
)

EVENT_GROUPS = (
    "review_alerts",
    "emby_ready",
    "sync_digest",
    "transfer_process",
)

DEFAULT_NEW_CHANNEL_EVENTS = (
    "review_alerts",
    "emby_ready",
    "sync_digest",
)

_EVENT_TO_GROUP = {
    # High-priority review & failure alerts
    "collection_review": "review_alerts",
    "mdc_metadata_conflict": "review_alerts",
    "mdc_failed": "review_alerts",
    "mdc_fallback": "review_alerts",
    "source_error": "review_alerts",
    "resource_update": "review_alerts",
    "job_failed": "review_alerts",
    "job_review": "review_alerts",
    "error": "review_alerts",
    "warning": "review_alerts",
    # Emby real library confirmation
    "emby_imported": "emby_ready",
    # Subscription changes & batch sync digests
    "subscription": "sync_digest",
    "sync_summary": "sync_digest",
    # Per-item transfer & intermediate process events
    "download_push": "transfer_process",
    "collection_archive": "transfer_process",
    "clean_organize": "transfer_process",
    "mdc_success": "transfer_process",
    "info": "transfer_process",
    "success": "transfer_process",
}

_NEVER_ROUTE_EVENTS = frozenset({"delivery_failed", "test"})


def event_group_for(event_type: str) -> Optional[str]:
    """Map an internal notification event_type to its routable group."""
    key = str(event_type or "").strip().lower()
    if not key or key in _NEVER_ROUTE_EVENTS:
        return None
    return _EVENT_TO_GROUP.get(key, "transfer_process")


def _normalize_channel_entry(raw: Any, *, default_events=DEFAULT_NEW_CHANNEL_EVENTS) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("notification_channels_json 中每个渠道配置必须是对象")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("渠道 enabled 必须为布尔值")
    events_raw = raw.get("events", list(default_events))
    if not isinstance(events_raw, list):
        raise ValueError("渠道 events 必须是事件档位数组")
    normalized_events: list[str] = []
    for item in events_raw:
        if not isinstance(item, str) or item not in EVENT_GROUPS:
            raise ValueError(f"不支持的通知事件档位: {item}")
        if item not in normalized_events:
            normalized_events.append(item)
    return {"enabled": enabled, "events": normalized_events}


def validate_notification_channels_json(value: str) -> str:
    """Validate and canonicalize ``notification_channels_json`` before saving."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ValueError("notification_channels_json 必须是有效的 JSON 对象") from exc
    if not isinstance(parsed, dict):
        raise ValueError("notification_channels_json 必须是 JSON 对象")
    unknown = [k for k in parsed.keys() if k not in SUPPORTED_CHANNELS]
    if unknown:
        raise ValueError(f"不支持的通知渠道: {unknown[0]}")
    canonical: dict[str, dict[str, Any]] = {}
    for channel in SUPPORTED_CHANNELS:
        if channel in parsed:
            canonical[channel] = _normalize_channel_entry(parsed[channel])
        else:
            canonical[channel] = {"enabled": False, "events": list(DEFAULT_NEW_CHANNEL_EVENTS)}
    return json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))


def resolve_notification_channels(settings: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Return normalized multi-channel routing config with seamless legacy migration."""
    raw_json = str(settings.get("notification_channels_json") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                resolved: dict[str, dict[str, Any]] = {}
                for channel in SUPPORTED_CHANNELS:
                    if channel in parsed:
                        resolved[channel] = _normalize_channel_entry(parsed[channel])
                    else:
                        resolved[channel] = {"enabled": False, "events": list(DEFAULT_NEW_CHANNEL_EVENTS)}
                return resolved
        except ValueError:
            pass

    legacy_enabled = str(settings.get("webhook_enabled") or "false").strip().lower() == "true"
    legacy_type = str(settings.get("webhook_type") or "bark").strip().lower()
    resolved = {}
    for channel in SUPPORTED_CHANNELS:
        is_legacy_active = legacy_enabled and channel == legacy_type
        resolved[channel] = {
            "enabled": is_legacy_active,
            "events": list(EVENT_GROUPS) if is_legacy_active else list(DEFAULT_NEW_CHANNEL_EVENTS),
        }
    return resolved


def matching_channels_for_event(event_type: str, settings: Mapping[str, Any]) -> list[str]:
    """Return ordered list of enabled channels subscribed to ``event_type``."""
    group = event_group_for(event_type)
    if not group:
        return []
    channels = resolve_notification_channels(settings)
    return [
        channel
        for channel in SUPPORTED_CHANNELS
        if channels.get(channel, {}).get("enabled") and group in channels[channel].get("events", ())
    ]
