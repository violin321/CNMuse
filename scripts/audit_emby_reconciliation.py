#!/usr/bin/env python3
"""Read-only CNMuse/Emby identity audit.

Run inside the CNMuse container or from the project environment. The script
prints JSON and never updates CNMuse, Emby, task state, or files.
"""
from __future__ import annotations

import json
from datetime import datetime

import requests

from app.database import get_db
from app.emby_audit import build_reconciliation_audit
from app.database import get_setting


def fetch_all_items(server_url: str, api_key: str) -> list[dict]:
    url = server_url.rstrip("/") + "/emby/Items"
    headers = {"X-Emby-Token": api_key}
    items: list[dict] = []
    offset = 0
    seen_pages: set[tuple[str, ...]] = set()
    while True:
        response = requests.get(
            url, headers=headers,
            params={
                "Recursive": "true", "IncludeItemTypes": "Movie,Episode",
                "Fields": "Path,Name,OriginalTitle", "StartIndex": offset, "Limit": 500,
            }, timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        page = payload.get("Items")
        if not isinstance(page, list):
            raise RuntimeError("Emby 未返回有效媒体列表")
        signature = tuple(str(item.get("Id")) for item in page if isinstance(item, dict))
        if page and signature in seen_pages:
            raise RuntimeError("Emby 返回重复分页，停止审计")
        seen_pages.add(signature)
        items.extend(item for item in page if isinstance(item, dict))
        offset += len(page)
        total = payload.get("TotalRecordCount")
        if not page or (total is not None and offset >= int(total)) or (total is None and len(page) < 500):
            return items


def main() -> None:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT code, mdc_parser_code, mdc_status, in_emby FROM videos ORDER BY code"
        ).fetchall()
    items = fetch_all_items(get_setting("emby_server_url", ""), get_setting("emby_api_key", ""))
    report = build_reconciliation_audit(rows, items)
    report["generated_at"] = datetime.now().isoformat()
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
