"""Pure leaf policy helpers for subscription auto-transfer guardrails.

Zero internal ``app.*`` imports so scraper, jobs, and notifier can share one
authoritative policy without introducing import cycles.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence


def parse_keyword_blacklist(raw: str) -> list[str]:
    """Split comma / Chinese comma / newline separated keywords and deduplicate."""
    seen: set[str] = set()
    result: list[str] = []
    for part in re.split(r"[,，\r\n]+", str(raw or "")):
        word = part.strip()
        if not word:
            continue
        key = word.casefold()
        if key not in seen:
            seen.add(key)
            result.append(word)
    return result


def evaluate_auto_transfer_guardrails(
    *,
    title: str,
    verified_actor_ids: Optional[Sequence[int]],
    keyword_blacklist: str,
    max_actors_per_video: int,
    pushed_so_far: int,
    max_push_per_run: int,
) -> dict[str, Any]:
    """Evaluate deterministic auto-transfer guardrails without mutating catalog state."""
    title_cf = str(title or "").casefold()
    for word in parse_keyword_blacklist(keyword_blacklist):
        if word.casefold() in title_cf:
            return {
                "allowed": False,
                "reason": "keyword_blacklist",
                "detail": f"标题命中黑名单关键词「{word}」",
            }

    actor_cap = max(0, int(max_actors_per_video or 0))
    if actor_cap > 0 and isinstance(verified_actor_ids, (list, tuple, set)):
        distinct_count = len({int(aid) for aid in verified_actor_ids if aid is not None})
        if distinct_count > actor_cap:
            return {
                "allowed": False,
                "reason": "max_actors",
                "detail": f"参演演员 {distinct_count} 人超过上限 {actor_cap} 人",
            }

    push_cap = max(0, int(max_push_per_run or 0))
    if push_cap > 0 and int(pushed_so_far or 0) >= push_cap:
        return {
            "allowed": False,
            "reason": "max_push_per_run",
            "detail": f"已达本轮自动转存上限（{push_cap} 部）",
        }

    return {"allowed": True, "reason": None, "detail": ""}


def format_guardrail_summary(skipped_counts: Mapping[str, int]) -> str:
    """Format a compact Chinese summary of guardrail skips for sync_summary cards."""
    if not isinstance(skipped_counts, Mapping):
        return ""
    labels = (
        ("keyword_blacklist", "关键词黑名单"),
        ("max_actors", "人数超限"),
        ("max_push_per_run", "达单轮上限"),
    )
    parts = []
    total = 0
    for key, label in labels:
        count = max(0, int(skipped_counts.get(key) or 0))
        if count > 0:
            total += count
            parts.append(f"{label} {count}")
    if total == 0:
        return ""
    return f"防爆仓跳过：{total} 部（{' / '.join(parts)}）"
