"""Chinese detail slugs carried by explicit MDC identity fields, never titles."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.source_identity import normalize_detail_slug

_LEADING_BRACKET = re.compile(r'^\[([^\[\]]+)\](?:\s|$)')
_CHINESE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ebef]')


def chinese_slug(value: object, *, allow_plain: bool = True) -> str:
    """Read a whole Chinese slug or a single explicit leading ``[slug]``.

    Names/paths use ``allow_plain=False``: ordinary Chinese movie titles are
    not identifiers. Percent spelling remains literal until strict one-pass
    segment validation; malformed percent text must never reach ASCII regexes.
    """
    if not isinstance(value, str):
        return ''
    text = value.strip()
    bracket = _LEADING_BRACKET.match(text)
    if bracket:
        token = bracket[1]
    else:
        token = text
        if not allow_plain and '%' not in token:
            return ''
    try:
        normalized = normalize_detail_slug(token)
    except ValueError:
        return ''
    return normalized if '%' in normalized else ''


def has_slug_syntax(value: object) -> bool:
    """Detect encoded identity syntax in the identity token, never its title."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    bracket = _LEADING_BRACKET.match(text)
    token = bracket[1] if bracket else (text.split(None, 1)[0] if text else '')
    return bool(re.search(r'%[0-9a-fA-F]{2}', token) or token.startswith('%')
                or (text.startswith('[') and ('%' in token or _CHINESE.search(token))))


def chinese_detail_url(value: object) -> str:
    """Read an exact query-free ``/video/{ChineseSlug}/`` identity URL."""
    if not isinstance(value, str):
        return ''
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return ''
    if parts.scheme not in {'http', 'https'} or not parts.netloc or parts.query or parts.fragment:
        return ''
    match = re.fullmatch(r'/video/([^/]+)/?', parts.path)
    return chinese_slug(match[1]) if match else ''
