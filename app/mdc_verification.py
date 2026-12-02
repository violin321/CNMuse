"""Fail-closed verification of MDC-NG's post-scrape metadata.

MDC-NG's status callback is not proof that the NFO belongs to the file CNMuse
published.  This module accepts only explicit metadata evidence (callback XML,
metadata fields, or a read-only NFO from MDC-NG's actual metadata output).
"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timedelta
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from contextlib import closing
from pathlib import Path
from xml.sax.saxutils import escape
from typing import Any
from urllib.parse import unquote, urlsplit

from app.mdc_slug_identity import chinese_detail_url, chinese_slug, has_slug_syntax


_CODE_RE = re.compile(r"(?i)(?<![a-z0-9])([a-z]{1,12})-?(\d{1,8})(?:-\d{1,3})?(?![a-z0-9])")
_INVALID_SLUG = '[invalid encoded identity]'


@dataclass(frozen=True)
class MetadataVerification:
    status: str  # verified, conflict, unavailable
    found_codes: tuple[str, ...] = ()
    source: str = ""
    message: str = ""


def normalize_code(value: Any) -> str:
    text = str(value or "").strip().lower()
    slug = chinese_slug(text)
    if slug:
        return slug
    if has_slug_syntax(text):
        return ''
    # Percent-encoded fragments can occur in trailing display text; never scan
    # their bytes as ASCII codes while retaining a genuine TX88 leading token.
    match = _CODE_RE.search(re.sub(r'\S*%\S*', ' ', text))
    return (match.group(1) + match.group(2)).lower() if match else ""


def _url_code(value: Any) -> str:
    slug = chinese_detail_url(value)
    if slug:
        return slug
    if has_slug_syntax(value):
        return ''
    try:
        path = urlsplit(str(value or "")).path.rstrip("/")
    except ValueError:
        return ""
    match = re.search(r"/video/([a-z]{1,12}-?\d{1,8}(?:-\d{1,3})?)(?:/|$)", path, re.I)
    return normalize_code(match.group(1)) if match else ""


def _field_code(value: Any, *, url: bool = False, sorttitle: bool = False) -> str:
    if value == _INVALID_SLUG:
        # Preserve invalid-identity evidence when multipart NFOs are combined.
        return _INVALID_SLUG
    # sorttitle is often a free Chinese title; only an explicit bracket/encoded
    # slug carries the new identity there. Existing ASCII behavior is retained.
    if sorttitle and chinese_slug(value) and not has_slug_syntax(value):
        return ''
    code = _url_code(value) if url else normalize_code(value)
    return code or (_INVALID_SLUG if has_slug_syntax(value) else '')


def _local_name(tag: str) -> str:
    return str(tag or "").rsplit("}", 1)[-1].lower()


def _codes_from_mapping(value: Any, *, key: str = "") -> list[str]:
    if isinstance(value, dict):
        result: list[str] = []
        for child_key, child_value in value.items():
            lower = str(child_key).lower()
            if lower in {"website", "url", "detail_url", "source_url", "original_url"}:
                code = _field_code(child_value, url=True)
            elif lower in {"num", "number", "code", "video_code", "sorttitle", "id"}:
                code = _field_code(child_value, sorttitle=lower == 'sorttitle')
            else:
                code = ""
            if code:
                result.append(code)
            result.extend(_codes_from_mapping(child_value, key=lower))
        return result
    if isinstance(value, (list, tuple)):
        result = []
        for item in value:
            result.extend(_codes_from_mapping(item, key=key))
        return result
    if key in {"website", "url", "detail_url", "source_url", "original_url"}:
        code = _field_code(value, url=True)
        return [code] if code else []
    if key in {"num", "number", "code", "video_code", "sorttitle", "id"}:
        code = _field_code(value, sorttitle=key == 'sorttitle')
        return [code] if code else []
    return []


def parse_nfo_codes(xml_text: str) -> tuple[str, ...]:
    """Extract only identity-bearing NFO fields; never infer from a title."""
    if not isinstance(xml_text, str) or not xml_text.strip() or len(xml_text) > 2 * 1024 * 1024:
        return ()
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, ValueError):
        return ()
    codes: list[str] = []
    for node in root.iter():
        name = _local_name(node.tag)
        if name in {"num", "number", "sorttitle", "website", "url", "detail_url", "source_url"}:
            if name in {"website", "url", "detail_url", "source_url"}:
                code = _field_code(node.text, url=True)
            else:
                code = _field_code(node.text, sorttitle=name == 'sorttitle')
            if code:
                codes.append(code)
        if name == "uniqueid":
            code = _field_code(node.text)
            if code:
                codes.append(code)
    return tuple(dict.fromkeys(codes))


def verify_codes(
    expected_code: str,
    found_codes: list[str] | tuple[str, ...],
    source: str,
    aliases: list[str] | tuple[str, ...] = (),
) -> MetadataVerification:
    expected = normalize_code(expected_code)
    # A legacy parser's E9 artifact is never an alias for a Chinese URL slug.
    expected_codes = ({expected} if '%' in expected else {
        value for value in (expected, *(normalize_code(alias) for alias in aliases)) if value
    })
    found = tuple(dict.fromkeys(code for code in found_codes if code))
    if not expected_codes:
        return MetadataVerification("unavailable", found, source, "CNMuse 影片编号无法核验")
    if not found:
        return MetadataVerification("unavailable", (), source, "未读取到可核验的 NFO 编号或详情链接")
    if any(code not in expected_codes for code in found):
        expected_label = " / ".join(dict.fromkeys([expected_code, *[str(alias) for alias in aliases if alias]]))
        return MetadataVerification(
            "conflict", found, source,
            f"NFO 元数据编号与当前影片不一致（期望 {expected_label}，读取到 {', '.join(found)}）",
        )
    return MetadataVerification("verified", found, source, "NFO 元数据编号已确认属于当前影片")


def verify_callback_evidence(
    expected_code: str, evidence: Any, aliases: list[str] | tuple[str, ...] = ()
) -> MetadataVerification:
    """Verify explicit callback metadata, allowing a stored MDC parser alias."""
    if isinstance(evidence, str) and evidence.lstrip().startswith("<"):
        return verify_codes(expected_code, parse_nfo_codes(evidence), "MDC-NG 回调 NFO", aliases)
    codes = _codes_from_mapping(evidence)
    return verify_codes(expected_code, codes, "MDC-NG 回调元数据", aliases)


def read_local_nfo_text(root: str, hint: str, max_bytes: int = 2 * 1024 * 1024) -> tuple[str | None, str | None]:
    """Read only an explicitly hinted NFO beneath the configured safe root.

    MDC-NG may report a host/container source path rather than the NFO itself.
    We resolve that hint beneath ``root`` after realpath normalization, reject
    symlink/path traversal escapes, and inspect only the file or its immediate
    directory. This is deliberately read-only and never scans an arbitrary
    filesystem location.
    """
    root_text = str(root or '').strip()
    hint_text = str(hint or '').strip()
    if not root_text or not hint_text or not root_text.startswith('/'):
        return None, None
    root_path = Path(os.path.realpath(root_text))
    raw_hint = Path(hint_text)
    candidate = raw_hint if raw_hint.is_absolute() else root_path / raw_hint
    candidate = Path(os.path.realpath(str(candidate)))
    try:
        if os.path.commonpath((str(root_path), str(candidate))) != str(root_path):
            return None, None
    except ValueError:
        return None, None

    candidates: list[Path] = []
    if candidate.is_file() and candidate.suffix.lower() == '.nfo':
        candidates.append(candidate)
    elif candidate.is_dir():
        candidates.extend(sorted(candidate.glob('*.nfo'), key=lambda item: (item.name.lower() != 'movie.nfo', item.name.lower())))
    else:
        parent = candidate.parent
        if parent.is_dir():
            # source_path often points at the movie file; use only sibling NFOs.
            candidates.extend(sorted(parent.glob('*.nfo'), key=lambda item: (item.name.lower() != 'movie.nfo', item.name.lower())))

    for path in candidates:
        try:
            resolved = Path(os.path.realpath(str(path)))
            if os.path.commonpath((str(root_path), str(resolved))) != str(root_path):
                continue
            if resolved.suffix.lower() != '.nfo' or not resolved.is_file():
                continue
            if resolved.stat().st_size <= 0 or resolved.stat().st_size > max_bytes:
                continue
            return resolved.read_text(encoding='utf-8', errors='replace'), str(resolved)
        except (OSError, UnicodeError, ValueError):
            continue
    return None, None


def read_completed_mdc_nfo(
    task_db: str, output_root: str, target_prefix: str, expected_code: str,
    callback_at: str, *, aliases: list[str] | tuple[str, ...] = (), max_age_minutes: int = 30,
) -> tuple[str | None, str | None]:
    """Resolve the completed MDC task by its source video, then read its output NFO.

    A CD2/source-folder movie.nfo is never proof of a scrape. All three paths
    are operator-provided read-only integration settings, not webhook input.
    Ambiguous matching tasks fail closed rather than selecting an arbitrary NFO.
    """
    expected = normalize_code(expected_code)
    expected_codes = ({expected} if '%' in expected else {
        value for value in (expected, *(normalize_code(alias) for alias in aliases)) if value
    })
    if not expected_codes or not all((task_db, output_root, target_prefix, callback_at)):
        return None, None
    try:
        moment = datetime.fromisoformat(callback_at)
        if moment.tzinfo is None:
            return None, None
        root = Path(os.path.realpath(output_root))
        prefix = Path(target_prefix)
        if not root.is_dir() or not prefix.is_absolute():
            return None, None

        def source_matches_expected(source: str) -> bool:
            source_path = Path(str(source or ''))
            # The original source filename or its immediate parent must identify
            # this movie; a different movie code elsewhere in the path is unsafe.
            fields = (source_path.stem, source_path.parent.name)
            codes = []
            for field in fields:
                slug = chinese_slug(field, allow_plain=False)
                if has_slug_syntax(field) and not slug:
                    return False
                # A plain Chinese filename is a title, not a source slug.
                codes.append(slug or (normalize_code(field) if not chinese_slug(field) else ''))
            filename_code, parent_code = codes
            if any('%' in code for code in codes) and filename_code and parent_code and filename_code != parent_code:
                return False
            return (not filename_code or filename_code in expected_codes) and bool(
                expected_codes.intersection((filename_code, parent_code))
            )

        with closing(sqlite3.connect(f"file:{Path(task_db).resolve()}?mode=ro", uri=True, timeout=2)) as conn:
            # normalize_code accepts both TX4903 and TX-4903. Recall both raw
            # spellings, then apply the same strict source gate before LIMIT so
            # newer substring/ancestor matches cannot hide the correct task.
            search_codes = set(expected_codes)
            for value in expected_codes:
                if '%' in value:
                    search_codes.add(unquote(value))
                match = _CODE_RE.fullmatch(value)
                if match:
                    search_codes.add(f"{match.group(1)}-{match.group(2)}")
            search_terms = tuple(value.lower() for value in sorted(search_codes))
            search_sql = " OR ".join("instr(lower(source_path), ?) > 0" for _ in search_terms)
            conn.create_function("cnmuse_mdc_source_matches", 1, source_matches_expected, deterministic=True)
            rows = conn.execute(
                "SELECT source_path, target_path, end_at FROM task "
                f"WHERE status=2 AND ({search_sql}) AND cnmuse_mdc_source_matches(source_path) "
                "ORDER BY id DESC LIMIT 30",
                search_terms,
            ).fetchall()
        matched: list[tuple[str, str]] = []
        for source, target, ended in rows:
            if not source_matches_expected(source):
                continue
            try:
                finished = datetime.fromisoformat(str(ended or ''))
                if finished.tzinfo is None or abs(finished - moment) > timedelta(minutes=max_age_minutes):
                    continue
                relative = Path(str(target or '')).relative_to(prefix)
                # No parent traversal, symlink escape, or guessed movie.nfo.
                if relative.is_absolute() or '..' in relative.parts or not relative.suffix:
                    continue
                candidate = root / relative.with_suffix('.nfo')
                resolved = Path(os.path.realpath(candidate))
                if os.path.commonpath((str(root), str(resolved))) != str(root):
                    continue
                matched.append((str(resolved), str(source)))
            except (ValueError, TypeError, OSError):
                continue
        if not matched:
            return None, None
        codes: list[str] = []
        paths: list[str] = []
        for name in dict.fromkeys(path for path, _ in matched):
            path = Path(name)
            if not path.is_file() or not 0 < path.stat().st_size <= 2 * 1024 * 1024:
                return None, None
            text = path.read_text(encoding='utf-8', errors='replace')
            identity = parse_nfo_codes(text)
            if not identity:
                return None, None
            codes.extend(identity)
            paths.append(str(path))
        # Multipart jobs can produce several final NFOs. Every part must be
        # readable; a single differing identity is a conflict, not success.
        if len(paths) == 1:
            return text, paths[0]
        combined = '<movie>' + ''.join(f'<num>{escape(code)}</num>' for code in codes) + '</movie>'
        return combined, ', '.join(paths)
    except (OSError, sqlite3.Error, UnicodeError, ValueError):
        return None, None
