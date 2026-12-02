"""Conservative MDC callback identity parsing; never infer a work from its title."""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from app.mdc_slug_identity import chinese_slug, has_slug_syntax

_CODE = r"[a-zA-Z]{1,12}-?\d{1,8}(?:-\d{1,3})*"
_EXACT = re.compile(rf"^{_CODE}$")
_BRACKET = re.compile(rf"^\[({_CODE})\](?:\s|$)")


def callback_code(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    slug = chinese_slug(value)
    if slug:
        return slug
    if has_slug_syntax(value):
        return None
    if _EXACT.fullmatch(value):
        return value.lower().replace("-", "")
    match = _BRACKET.match(value)
    return match[1].lower().replace("-", "") if match else None


def source_path_code(value):
    if not isinstance(value, str) or not value:
        return None
    path = PurePosixPath(value.replace("\\", "/"))
    filename_slug = chinese_slug(path.stem, allow_plain=False)
    parent_slug = chinese_slug(path.parent.name, allow_plain=False)
    if has_slug_syntax(path.stem) or has_slug_syntax(path.parent.name):
        if ((has_slug_syntax(path.stem) and not filename_slug)
                or (has_slug_syntax(path.parent.name) and not parent_slug)):
            raise ValueError("Webhook 来源作品路径标识编码无效；未更新或解锁")
        if filename_slug and parent_slug and filename_slug != parent_slug:
            raise ValueError("Webhook 来源文件与父目录作品标识不一致；未更新或解锁")
        # An explicit ASCII filename conflicts with a Chinese-slug parent.
        filename_ascii = callback_code(path.stem) if not filename_slug else None
        parent_ascii = callback_code(path.parent.name) if not parent_slug else None
        if (filename_slug and parent_ascii) or (parent_slug and filename_ascii):
            raise ValueError("Webhook 来源路径混合了不同作品标识；未更新或解锁")
        return filename_slug or parent_slug
    # The filename is more specific than its parent. No free-form title scan:
    # incidental code mentions and partial matches must not acknowledge a job.
    return next((callback_code(field) for field in (path.stem, path.parent.name)
                 if not chinese_slug(field) and callback_code(field)), None)


def callback_identity(data):
    raw = data.get("number") or data.get("code") or data.get("video_code")
    reported = callback_code(raw)
    if has_slug_syntax(raw) and not reported:
        raise ValueError("Webhook 作品标识编码无效；未更新或解锁")
    source = source_path_code(data.get("source_path") or data.get("path"))
    if reported and source and reported != source:
        raise ValueError("Webhook 来源番号与刮削结果番号不一致，请核查元数据；未更新或解锁")
    code = reported or source
    if not code and not raw:
        code = source_path_code(data.get("target_path"))
    # A bracketed full filename indicates a parser failure in MDC v1.36. Only
    # record the result; do not automatically clean/rewrite those resources.
    parser_review = bool(raw and not _EXACT.fullmatch(str(raw).strip()) and not (
        chinese_slug(raw) and str(raw).strip() == chinese_slug(raw)
    ))
    return code, parser_review
