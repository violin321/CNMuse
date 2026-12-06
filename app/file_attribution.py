"""Unified read/apply adapter for file-attribution reviews.

Aggregates multi-video initial review, shared-magnet confirmation/grouping,
leftover & retained old-generation candidates, and supplemental batch review
+ publication under one role vocabulary without bypassing any underlying
revision, generation, or publication guard.
"""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any
from urllib.parse import quote, urlencode

from app.database import get_db, log_event

UNIFIED_ROLES: tuple[dict[str, str], ...] = (
    {"id": "main", "label": "正片（单片）", "hint": "确定为本片的唯一主视频并排队发布"},
    {"id": "part", "label": "分段（CD1, CD2…）", "hint": "同一部作品的连续分段，按顺序编号发布"},
    {"id": "alternative", "label": "同作其他版本 / 花絮", "hint": "清晰度更高的版本、无码/中字版或花絮"},
    {"id": "assign", "label": "归入其他作品", "hint": "属于片库里的另一部作品，选择目标番号"},
    {"id": "collection", "label": "合集归档", "hint": "整包为多部作品合集，走独立合集归档"},
    {"id": "ignore", "label": "不要（重复 / 无关）", "hint": "标记暂不处理，不删除 CD2 网盘文件"},
    {"id": "defer", "label": "暂缓，保留文件", "hint": "暂时保留待审，不做任何文件改动"},
)

_IGNORE_ASCII_RE = re.compile(
    r"(?:^|[\s._\-\[\]()（）/])"
    r"(?:sample|trailer|teaser|promo|preview|intro|outro|bonus[_-]?clip|ad|ads)"
    r"(?:$|[\s._\-\[\]()（）/])",
    re.IGNORECASE,
)
_IGNORE_CJK_RE = re.compile(r"(?:预告片?|试看|宣传片?|广告|片头|片尾|花絮片段)")

_SMALL_CLIP_BYTES = 150 * 1024 * 1024
_LARGE_MAIN_BYTES = 300 * 1024 * 1024


def suggest_ignore_candidate(
    name: str | None,
    path: str | None,
    size: int | None,
    sibling_sizes: list[int] | None = None,
) -> tuple[bool, str]:
    """Conservative advisory check for likely non-feature candidates.

    Never auto-executes; the UI only uses this to pre-select candidates for
    explicit user confirmation.
    """
    filename = str(name or "").strip()
    rel_path = str(path or "").strip()
    stem = re.sub(r"\.[a-z0-9]{2,5}$", "", filename, flags=re.IGNORECASE)
    if (
        _IGNORE_ASCII_RE.search(stem)
        or _IGNORE_ASCII_RE.search(rel_path)
        or _IGNORE_CJK_RE.search(stem)
        or _IGNORE_CJK_RE.search(rel_path)
    ):
        return True, "文件名含预告/试看/样本等无关关键字"
    if isinstance(size, int) and 0 < size < _SMALL_CLIP_BYTES and sibling_sizes:
        max_sibling = max((s for s in sibling_sizes if isinstance(s, int) and s > 0), default=0)
        if max_sibling >= _LARGE_MAIN_BYTES and max_sibling >= size * 3:
            return True, "体积显著小于同目录主视频，疑似片段"
    return False, ""


def map_supplement_role_to_decision(role: str, *, ignore_kind: str = "duplicate") -> str:
    """Translate unified role vocabulary into supplemental_resources.DECISIONS."""
    if role == "alternative":
        return "alternative"
    if role == "part":
        return "parts"
    if role == "collection":
        return "collection"
    if role == "defer":
        return "deferred"
    if role == "ignore":
        return "unrelated" if ignore_kind == "unrelated" else "duplicate"
    raise ValueError(f"补充资源不支持角色: {role}")


def map_decision_to_unified_role(decision: str | None) -> str:
    return {
        "alternative": "alternative",
        "parts": "part",
        "collection": "collection",
        "duplicate": "ignore",
        "unrelated": "ignore",
        "deferred": "defer",
    }.get(str(decision or ""), "")


def _leftover_preview_url(source_code: str, path: str, resource_id: int = 0) -> str:
    query = urlencode({"path": path, "resource_id": int(resource_id or 0)})
    return f"/api/videos/{quote(source_code, safe='')}/collection-leftovers/preview?{query}"


def _collection_preview_url(code: str, path: str) -> str:
    query = urlencode({"path": path})
    return f"/api/videos/{quote(code, safe='')}/collection-review/preview?{query}"


def _supplement_preview_url(code: str, member_id: int, path: str, revision: str, batch_id: int | None = None) -> str:
    params = {"path": path, "revision": revision}
    if batch_id:
        params["batch_id"] = int(batch_id)
    return f"/api/videos/{quote(code, safe='')}/source-resources/supplements/{int(member_id)}/preview?{urlencode(params)}"


def build_attribution_workspace(
    *,
    video: dict[str, Any],
    collection_review: dict[str, Any] | None,
    shared_records: dict[str, Any] | None,
    group_review: dict[str, Any] | None,
    supplement_snapshot: dict[str, Any] | None,
    supplement_batches: list[dict[str, Any]] | None,
    publication_plans: list[dict[str, Any]] | None,
    primary_files: dict[str, Any] | None = None,
    incorporated_files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble one consistent, read-only attribution workspace payload."""
    code = str(video["code"])

    # 1. Multi-video / multi-link initial review section
    cr_active = video.get("mdc_status") == "collection_review" and collection_review is not None
    cr_candidates = []
    if cr_active:
        raw_candidates = list(collection_review.get("candidates") or [])
        sibling_sizes = [int(c["size"]) for c in raw_candidates if isinstance(c.get("size"), int) and c["size"] > 0]
        for cand in raw_candidates:
            path = str(cand.get("path") or "")
            name = str(cand.get("name") or path)
            size = cand.get("size")
            suggested, reason = suggest_ignore_candidate(name, path, size, sibling_sizes)
            cr_candidates.append({
                "path": path,
                "name": name,
                "size": size,
                "candidate_id": cand.get("candidate_id"),
                "review_state": cand.get("review_state"),
                "part_number": cand.get("part_number"),
                "resource_id": cand.get("resource_id"),
                "source_label": cand.get("source_label") or "",
                "preview_url": _collection_preview_url(code, path) if path else "",
                "suggested_ignore": suggested,
                "suggested_reason": reason,
            })

    cr_section = {
        "active": cr_active,
        "review_revision": (collection_review or {}).get("review_revision") or "",
        "needs_refresh": bool((collection_review or {}).get("needs_refresh", False)),
        "resources_ready": bool((collection_review or {}).get("resources_ready", False)),
        "source_folder": (collection_review or {}).get("source_folder") or "",
        "target_folder": (collection_review or {}).get("target_folder") or "",
        "collection_folder": (collection_review or {}).get("collection_folder") or "",
        "resources": list((collection_review or {}).get("resources") or []),
        "warnings": list((collection_review or {}).get("resource_warnings") or []),
        "candidates": cr_candidates,
        "available_roles": ["main", "part", "collection"],
    }

    # 2. Shared & leftover candidates section (including retained old generations)
    shared_candidates_raw = list((group_review or shared_records or {}).get("candidates") or [])
    group_sizes: dict[tuple[str, int], list[int]] = {}
    for cand in shared_candidates_raw:
        key = (str(cand.get("source_code") or code), int(cand.get("resource_id") or 0))
        if isinstance(cand.get("size"), int) and cand["size"] > 0:
            group_sizes.setdefault(key, []).append(cand["size"])

    shared_candidates = []
    suggested_ignore_count = 0
    for cand in shared_candidates_raw:
        src_code = str(cand.get("source_code") or code)
        res_id = int(cand.get("resource_id") or 0)
        path = str(cand.get("candidate_path") or "")
        name = str(cand.get("name") or path)
        size = cand.get("size")
        suggested, reason = suggest_ignore_candidate(name, path, size, group_sizes.get((src_code, res_id), []))
        if suggested:
            suggested_ignore_count += 1
        shared_candidates.append({
            "id": int(cand["id"]),
            "source_code": src_code,
            "resource_id": res_id,
            "retained": bool(cand.get("retained") or res_id > 0),
            "candidate_path": path,
            "name": name,
            "size": size,
            "state": cand.get("state") or "pending_review",
            "assigned_code": cand.get("assigned_code") or "",
            "review_revision": cand.get("review_revision") or "",
            "eligible": bool(cand.get("eligible")),
            "blocked_reason": cand.get("blocked_reason") or "",
            "preview_url": _leftover_preview_url(src_code, path, res_id) if path else "",
            "target_options": list(cand.get("options") or []),
            "available_roles": ["main", "part", "assign", "ignore", "defer"],
            "suggested_ignore": suggested,
            "suggested_reason": reason,
        })

    related_videos = list((shared_records or {}).get("related_videos") or [])
    refresh_sources = [
        {
            "code": item["code"],
            "title": item.get("title") or "",
            "resource_id": int(item.get("resource_id") or 0),
            "in_emby": bool(item.get("in_emby")),
            "has_staging": bool(item.get("has_staging")),
        }
        for item in related_videos
        if item.get("has_staging") or any(
            c["source_code"] == item["code"] and c["resource_id"] == int(item.get("resource_id") or 0)
            for c in shared_candidates
        )
    ]
    is_shared = bool((shared_records or {}).get("shared"))
    shared_active = bool(shared_candidates or (is_shared and not video.get("in_emby")) or refresh_sources)
    covered_by_candidates = [
        {
            "code": item["code"],
            "title": item.get("title") or "",
            "actor_name": item.get("actor_name") or "",
            "cover_url": item.get("cover_url") or "",
            "in_emby": bool(item.get("in_emby")),
        }
        for item in related_videos
        if item.get("code")
        and str(item["code"]).casefold() != code.casefold()
        and not item.get("resource_id")
        and (item.get("in_emby") or item.get("mdc_status") == "success")
    ]
    shared_section = {
        "active": shared_active,
        "shared": is_shared,
        "same_title_in_library": list((shared_records or {}).get("same_title_in_library") or []),
        "related_works": list((group_review or {}).get("works") or related_videos),
        "covered_by_candidates": covered_by_candidates,
        "refresh_sources": refresh_sources,
        "candidates": shared_candidates,
        "suggested_ignore_count": suggested_ignore_count,
        "warning": (shared_records or {}).get("warning") or "",
        "message": (shared_records or {}).get("message") or "",
    }

    # 3. Supplemental review & publication section
    sup_batch = (supplement_snapshot or {}).get("batch")
    sup_revision = (supplement_snapshot or {}).get("revision") or ""
    sup_members = []
    sup_pending = 0
    sup_publishable = 0
    pub_review = 0
    incorporated_set = {
        (int(item["member_id"]), str(item["path"]))
        for item in (incorporated_files or [])
        if item.get("member_id") and item.get("path")
    }
    for member in (supplement_snapshot or {}).get("resources") or []:
        if sup_batch and sup_batch.get("state") == "review" and member.get("decision") == "pending":
            sup_pending += 1
        selected_paths = list(member.get("selected_paths") or [])
        if (
            sup_batch
            and sup_batch.get("state") == "reviewed"
            and member.get("decision") in {"alternative", "parts"}
            and member.get("status") in {"success", "uncertain"}
        ):
            for sp in selected_paths:
                if (int(member["id"]), str(sp)) not in incorporated_set:
                    sup_publishable += 1
        candidates_out = []
        raw_mc = list(member.get("candidates") or [])
        mc_sizes = [int(c["size"]) for c in raw_mc if isinstance(c.get("size"), int) and c["size"] > 0]
        for cand in raw_mc:
            cpath = str(cand.get("path") or "")
            cname = str(cand.get("name") or cpath)
            suggested, reason = suggest_ignore_candidate(cname, cpath, cand.get("size"), mc_sizes)
            candidates_out.append({
                "path": cpath,
                "name": cname,
                "size": cand.get("size"),
                "incorporated": (int(member["id"]), cpath) in incorporated_set,
                "preview_url": _supplement_preview_url(
                    code, int(member["id"]), cpath, sup_revision, sup_batch.get("id") if sup_batch else None
                ) if cpath and sup_revision else "",
                "suggested_ignore": suggested,
                "suggested_reason": reason,
            })
        sup_members.append({
            "id": int(member["id"]),
            "status": member.get("status") or "",
            "decision": member.get("decision") or "pending",
            "unified_role": map_decision_to_unified_role(member.get("decision")),
            "selected_paths": selected_paths,
            "note": member.get("note") or "",
            "staging_folder": member.get("staging_folder") or "",
            "landing_message": member.get("landing_message") or "",
            "candidates": candidates_out,
            "available_roles": ["alternative", "part", "collection", "ignore", "defer"],
        })

    plans_out = list(publication_plans or [])
    for plan in plans_out:
        if plan.get("state") == "needs_review":
            pub_review += 1

    sup_active = bool(sup_batch or (supplement_batches or []) or plans_out)
    supplement_section = {
        "active": sup_active,
        "batch": sup_batch,
        "batches": list(supplement_batches or []),
        "revision": sup_revision,
        "members": sup_members,
        "publications": plans_out,
        "primary_files": primary_files,
        "incorporated_files": list(incorporated_files or []),
    }

    # Choose the most actionable default section
    if cr_active:
        default_section = "collection_review"
    elif pub_review > 0 or sup_pending > 0 or sup_publishable > 0:
        default_section = "supplement"
    elif shared_candidates or (is_shared and not video.get("in_emby")):
        default_section = "shared_and_leftovers"
    elif sup_active:
        default_section = "supplement"
    elif shared_active:
        default_section = "shared_and_leftovers"
    else:
        default_section = "none"

    counts = {
        "collection_review": len(cr_candidates) if cr_active else 0,
        "shared_and_leftovers": len(shared_candidates),
        "supplement_review": sup_pending,
        "supplement_publish": sup_publishable,
        "publication_review": pub_review,
        "suggested_ignore": suggested_ignore_count,
        "total_pending": (
            (1 if cr_active else 0)
            + len(shared_candidates)
            + sup_pending
            + sup_publishable
            + pub_review
        ),
    }

    return {
        "success": True,
        "video": {
            "id": video["id"],
            "code": code,
            "title": video.get("title") or "",
            "actor_name": video.get("actor_name") or "",
            "cover_url": video.get("cover_url") or "",
            "publish_time": video.get("publish_time") or "",
            "detail_url": video.get("detail_url") or "",
            "in_emby": bool(video.get("in_emby")),
            "media_type": video.get("media_type") or "movie",
            "mdc_status": video.get("mdc_status") or "none",
            "duplicate_of_code": video.get("duplicate_of_code") or "",
            "download_status": video.get("download_status") or "pending",
        },
        "roles": list(UNIFIED_ROLES),
        "default_section": default_section,
        "counts": counts,
        "sections": {
            "collection_review": cr_section,
            "shared_and_leftovers": shared_section,
            "supplement": supplement_section,
        },
    }


def batch_ignore_leftovers(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Explicitly ignore one or more leftover/retained candidates in one transaction.

    Never deletes CD2 files. Skips any candidate that already moved out of
    pending_review/assigned_pending or whose source generation is invalid.
    """
    from app.collection_resources import candidate_source
    from app.resource_replacement import replacement_window

    normalized: list[tuple[str, int, int]] = []
    seen: set[tuple[str, int, int]] = set()
    for raw in items:
        source_code = str(raw.get("source_code") or "").strip()
        resource_id = int(raw.get("resource_id") or 0)
        candidate_id = int(raw.get("candidate_id") or 0)
        if not source_code or resource_id < 0 or candidate_id <= 0:
            raise ValueError("候选标识无效")
        key = (source_code, resource_id, candidate_id)
        if key not in seen:
            seen.add(key)
            normalized.append(key)
    if not normalized:
        raise ValueError("至少选择一个要标记不要的候选文件")
    if len(normalized) > 200:
        raise ValueError("单次最多批量标记 200 个候选文件")

    now = datetime.now().isoformat()
    ignored: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    with replacement_window("后台正在处理候选，请稍后保存审核决定"), get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sources_cache: dict[tuple[str, int], Any] = {}
        for source_code, resource_id, candidate_id in normalized:
            skey = (source_code, resource_id)
            if skey not in sources_cache:
                try:
                    sources_cache[skey] = candidate_source(conn, source_code, resource_id)
                except ValueError as exc:
                    sources_cache[skey] = str(exc)
            source = sources_cache[skey]
            if isinstance(source, str):
                skipped.append({
                    "source_code": source_code,
                    "resource_id": resource_id,
                    "candidate_id": candidate_id,
                    "reason": source,
                })
                continue
            row = conn.execute(
                f"SELECT id, state FROM {source.table} WHERE id = ? AND {source.scope} "
                "AND state IN ('pending_review', 'assigned_pending')",
                (candidate_id, source.key),
            ).fetchone()
            if not row:
                skipped.append({
                    "source_code": source_code,
                    "resource_id": resource_id,
                    "candidate_id": candidate_id,
                    "reason": "候选不存在或已处理",
                })
                continue
            conn.execute(
                f"UPDATE {source.table} SET state='ignored', assigned_code=NULL, note=?, updated_at=? WHERE id=?",
                ("用户确认不要（重复或无关）；未删除 CD2 文件", now, candidate_id),
            )
            ignored.append({
                "source_code": source_code,
                "resource_id": resource_id,
                "candidate_id": candidate_id,
            })
        conn.commit()
    if ignored:
        log_event("INFO", f"统一归属审核批量标记不要：{len(ignored)} 个候选（未删除 CD2 文件）", "cd2")
    return {
        "success": len(ignored) > 0,
        "ignored_count": len(ignored),
        "skipped_count": len(skipped),
        "ignored": ignored,
        "skipped": skipped,
        "message": f"已将 {len(ignored)} 个候选标记为不要（CD2 文件保留）"
        + (f"，跳过 {len(skipped)} 个已处理或失效项" if skipped else ""),
    }
