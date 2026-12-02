"""Strict identity for one Madouqu detail slug, independent of URL policy."""
import re
from urllib.parse import quote, unquote_to_bytes


_ASCII_SLUG = re.compile(r'[A-Za-z0-9_-]+')
_CHINESE_SLUG = re.compile(r'[A-Za-z0-9_\-\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ebef]+')
_CHINESE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ebef]')


def normalize_detail_slug(value: str) -> str:
    """Return casefolded ASCII or canonical lower-percent UTF-8 Chinese slug.

    The input is exactly one URL segment, never a URL or path. Decode once;
    encoded separators, controls, double encoding and malformed UTF-8 fail.
    """
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise ValueError('作品来源标识无效')
    if re.search(r'%(?![0-9A-Fa-f]{2})', value):
        raise ValueError('作品来源标识编码无效')
    if re.search(r'%[0-7][0-9A-Fa-f]', value):
        raise ValueError('作品来源标识不能转义 ASCII 字符')
    try:
        decoded = unquote_to_bytes(value).decode('utf-8', errors='strict')
    except (UnicodeDecodeError, UnicodeEncodeError):
        raise ValueError('作品来源标识不是完整 UTF-8') from None
    if _ASCII_SLUG.fullmatch(decoded):
        if '%' in value or decoded.casefold() in {'tag', 'category', 'page'}:
            raise ValueError('作品来源标识无效')
        return decoded.casefold()
    if not (_CHINESE.search(decoded) and _CHINESE_SLUG.fullmatch(decoded)):
        raise ValueError('作品来源标识不是单段汉字作品路径')
    return quote(decoded.casefold(), safe='-_').lower()


def detail_slug_path(value: str) -> str:
    """Return the normalized encoded segment; caller owns /video/ URL policy."""
    return normalize_detail_slug(value)
