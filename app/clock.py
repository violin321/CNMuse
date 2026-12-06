"""Unified timestamp generation and ISO-8601 parsing helpers.

SQLite tables in CNMuse historically persist local ISO-8601 timestamps without
explicit offsets alongside occasional timezone-aware UTC/local values. These
helpers centralize clock access and safe parsing so callers do not mix ad-hoc
naive and aware ``datetime`` arithmetic.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Optional
from zoneinfo import ZoneInfo


def local_tz() -> ZoneInfo:
    """Return the configured local timezone (default ``Asia/Shanghai``)."""
    return ZoneInfo(os.getenv("TZ", "Asia/Shanghai"))


def now_local() -> datetime:
    """Return a timezone-aware current datetime in the configured local zone."""
    return datetime.now(local_tz())


def now_iso() -> str:
    """Return the canonical local ISO timestamp string stored in SQLite."""
    return datetime.now().isoformat()


def utc_now_iso() -> str:
    """Return an explicit UTC ISO-8601 timestamp string."""
    return datetime.now(timezone.utc).isoformat()


def parse_iso(value: Optional[str], *, tz: Optional[ZoneInfo] = None) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string (naive, offset-aware, or ``Z``).

    When ``tz`` is supplied, naive timestamps are interpreted in ``tz`` and
    aware timestamps are converted into ``tz`` so comparisons never raise
    ``TypeError: can't compare offset-naive and offset-aware datetimes``.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if tz is not None:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=tz)
        return dt.astimezone(tz)
    return dt
