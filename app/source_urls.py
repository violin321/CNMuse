"""Canonical source URL handling for sites that periodically change domains."""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit


def _host(value: str) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        return (urlsplit(raw).hostname or "").rstrip(".")
    except ValueError:
        return ""


def source_host_aliases(base_url: str, aliases: str = "") -> set[str]:
    """Return normalized source hosts accepted as historical aliases."""
    result = {_host(base_url)}
    for value in (aliases or "").replace("\n", ",").split(","):
        host = _host(value)
        if host:
            result.add(host)
    return {host for host in result if host}


def canonical_source_url(url: str, base_url: str, aliases: str = "") -> str:
    """Rewrite a historical source-domain URL to the configured current domain.

    Only Madou-style archive/detail paths are rewritten. Cover URLs and unrelated
    external URLs are left untouched, and relative paths are resolved against the
    configured base URL.
    """
    raw = (url or "").strip()
    current = (base_url or "").strip().rstrip("/")
    if not raw:
        return raw
    if not current:
        return raw
    if raw.startswith("/"):
        return f"{current}{raw}"

    try:
        parsed = urlsplit(raw)
        current_parsed = urlsplit(current)
    except ValueError:
        return raw
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return raw

    path = parsed.path or "/"
    if not (path.startswith("/video/") or path.startswith("/tags")):
        return raw
    if parsed.hostname.lower().rstrip(".") not in source_host_aliases(current, aliases):
        return raw

    return urlunsplit((current_parsed.scheme or parsed.scheme, current_parsed.netloc, path, parsed.query, parsed.fragment))
