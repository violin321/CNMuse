"""Read-only Emby/CNMuse reconciliation audit helpers.

The audit never mutates CNMuse state. It is intentionally separate from the
normal reconciliation write path so ambiguous multi-file resources can be
reviewed without being auto-claimed.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Iterable

from app.emby_client import _canonical_code, _item_code

_SHORT_CODE_RE = re.compile(r"^[a-z]{1,12}-?\d{1,3}$", re.I)


def _row_dict(row: Any) -> dict[str, Any]:
    return dict(row) if not isinstance(row, dict) else row


def build_reconciliation_audit(local_rows: Iterable[Any], emby_items: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Return a safe, JSON-serializable report without changing either source."""
    local = [_row_dict(row) for row in local_rows]
    items = [item for item in emby_items if isinstance(item, dict)]
    candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        code = _item_code(item)
        if code and item.get("Id"):
            candidates[code].append({
                "id": str(item.get("Id")),
                "name": str(item.get("Name") or ""),
                "path": str(item.get("Path") or ""),
            })

    alias_owners: dict[str, list[str]] = defaultdict(list)
    for row in local:
        alias = _canonical_code(row.get("mdc_parser_code"))
        if alias:
            alias_owners[alias].append(str(row.get("code") or ""))

    def identities(row: dict[str, Any]) -> list[str]:
        values = [_canonical_code(row.get("code")), _canonical_code(row.get("mdc_parser_code"))]
        return list(dict.fromkeys(value for value in values if value))

    def matched_items(row: dict[str, Any]) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for identity in identities(row):
            for item in candidates.get(identity, []):
                found[item["id"]] = item
        return list(found.values())

    ambiguous = [
        {"identity": identity, "candidates": values}
        for identity, values in sorted(candidates.items())
        if len(values) > 1
    ]
    shared_aliases = [
        {"mdc_parser_code": identity, "codes": sorted(codes)}
        for identity, codes in sorted(alias_owners.items())
        if len(codes) > 1
    ]
    short_review = []
    success_not_in_emby = []
    confirmed_short = []
    for row in local:
        code = str(row.get("code") or "")
        matches = matched_items(row)
        record = {
            "code": code,
            "mdc_status": row.get("mdc_status"),
            "mdc_parser_code": row.get("mdc_parser_code"),
            "in_emby": bool(row.get("in_emby")),
            "candidate_count": len(matches),
            "candidates": matches,
        }
        if _SHORT_CODE_RE.fullmatch(code) and not row.get("mdc_parser_code"):
            if len(matches) == 1:
                confirmed_short.append(record)
            else:
                short_review.append({
                    **record,
                    "reason": "未找到唯一 Emby 条目" if not matches else "Emby 候选不唯一，需人工确认",
                })
        if row.get("mdc_status") == "success" and len(matches) != 1:
            success_not_in_emby.append({
                **record,
                "reason": "未找到唯一 Emby 条目" if not matches else "Emby 候选不唯一，需人工确认",
            })

    return {
        "local_total": len(local),
        "emby_total": len(items),
        "ambiguous_emby_identities": ambiguous,
        "shared_local_aliases": shared_aliases,
        "confirmed_short_matches": confirmed_short,
        "short_code_review": short_review,
        "mdc_success_not_uniquely_in_emby": success_not_in_emby,
    }
