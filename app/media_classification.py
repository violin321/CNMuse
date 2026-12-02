"""Small, deterministic media-type classifier shared by scraping and migrations."""
from __future__ import annotations

import re
from typing import Optional, Tuple

_COLLECTION_HINT = re.compile(r"(?:大合集|作品合集|视频合集|完整合集|全套合集|合集第.{0,8}弹|全集)", re.IGNORECASE)
_COLLECTION_COUNT = re.compile(r"(?<!\d)(\d{1,4})\s*部")


def classify_media_title(title: str) -> Tuple[str, Optional[int]]:
    """Return (media_type, collection_count) without relying on site-specific HTML.

    A numeric ``N部`` alone is not enough: ordinary titles can mention a number
    of scenes.  Requiring an explicit collection/complete-set hint keeps the
    automatic path conservative.
    """
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    if not text or not _COLLECTION_HINT.search(text):
        return "movie", None
    match = _COLLECTION_COUNT.search(text)
    count = int(match.group(1)) if match else None
    if count is not None and count < 2:
        return "movie", None
    return "collection", count


def mdc_parser_code(code: str) -> str:
    """Return the source code unchanged for MDC-facing filenames.

    Do not synthesize separators or zero-padding for short source identifiers.
    MDC-NG v1.36 rejects ``M70`` as too short, while ``M-070`` is accepted but
    resolves to the unrelated ``MM-070`` title.  Preserving the source identity
    is therefore the only safe automatic behavior; an affected title must be
    retried in MDC-NG with a parser-safe manual number and its exact detail URL.
    """
    return str(code or "").strip()
