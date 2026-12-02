"""Bounded cover fetcher for approved origins and same-file CDN moves."""
import io
import os
import re
import ssl
import urllib.parse
import urllib.request
import requests
from app.network_proxy import proxy_map, network_error_hint

import certifi
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_COVER_BYTES = 8 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = 20_000_000


def _same_cover_cdn_move(url: str, status: int, location: str) -> bool:
    path = urllib.parse.urlsplit(url).path
    return (status == 301 and url == "https://madouqu.com" + path
            and location == "https://img.madouqu.com" + path
            and re.fullmatch(r"/wp-content/uploads/[0-9]{4}/[0-9]{2}/[A-Za-z0-9_-]+\.(?:jpe?g|png|webp|gif)",
                             path, re.IGNORECASE) is not None)


class _CoverRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if _same_cover_cdn_move(request.full_url, code, newurl):
            return super().redirect_request(request, fp, code, msg, headers, newurl)
        return None


def validate_cover_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    allowed = {"madouqu.com", "img.madouqu.com", "md.hm1225.cyou"}
    # The source site can rotate domains. Accept the configured current host
    # and explicitly configured historical aliases for the bounded proxy only.
    try:
        from app.database import get_setting
        base = urllib.parse.urlsplit(get_setting("base_url", "https://madouqu.com"))
        if base.hostname:
            allowed.add(base.hostname.lower().rstrip("."))
        aliases = get_setting("source_url_aliases", "")
        allowed.update(
            urllib.parse.urlsplit((value.strip() if "://" in value else "https://" + value.strip())).hostname.lower().rstrip(".")
            for value in aliases.replace("\n", ",").split(",")
            if value.strip()
        )
    except Exception:
        pass
    allowed.update(h.strip().lower() for h in os.getenv("CNMUSE_COVER_HOSTS", "").split(",") if h.strip())
    if parsed.scheme != "https" or parsed.hostname not in allowed or parsed.port not in (None, 443) or parsed.username or parsed.password:
        raise ValueError("仅允许从已配置的 HTTPS 封面来源获取图片")


def canonical_cover_url(url: str) -> str:
    """Map legacy upload-host URLs to the same path on the current site.

    Old rows retain their original URL and cache key; only the bounded image
    request is redirected to a known allowlisted origin. No arbitrary redirects.
    """
    validate_cover_url(url)
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname == "md.hm1225.cyou" and parsed.path.startswith("/wp-content/uploads/"):
        try:
            from app.database import get_setting
            target = urllib.parse.urlsplit(get_setting("base_url", "https://madouqu.com"))
            if target.netloc:
                return urllib.parse.urlunsplit(parsed._replace(netloc=target.netloc))
        except Exception:
            pass
        return urllib.parse.urlunsplit(parsed._replace(netloc="madouqu.com"))
    return url


def fetch_cover_as_jpeg(url: str) -> bytes:
    url = canonical_cover_url(url)
    proxies = proxy_map()
    headers = {"User-Agent": "CNMuse/1.3", "Referer": "https://madouqu.com/"}
    if proxies:
        # SOCKS needs Requests; preserve the same allowlist, no-redirect and byte bounds.
        try:
            for _ in range(2):
                with requests.get(url, headers=headers, proxies=proxies,
                                  timeout=(5, 10), allow_redirects=False, stream=True) as response:
                    location = response.headers.get("Location", "")
                    if _same_cover_cdn_move(url, response.status_code, location):
                        url = location
                        continue
                    if response.status_code != 200:
                        raise ValueError(f"封面来源返回 HTTP {response.status_code}")
                    if not response.headers.get("Content-Type", "").lower().startswith("image/"):
                        raise ValueError("远程内容不是图片")
                    data = response.raw.read(MAX_COVER_BYTES + 1, decode_content=True)
                    break
            else:
                raise ValueError("封面跳转次数超限")
        except requests.RequestException as exc:
            raise ValueError(network_error_hint(exc)) from exc
    else:
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())),
            _CoverRedirect(),
        )
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=10) as response:
            if not response.headers.get("Content-Type", "").lower().startswith("image/"):
                raise ValueError("远程内容不是图片")
            data = response.read(MAX_COVER_BYTES + 1)
    if len(data) > MAX_COVER_BYTES:
        raise ValueError("封面文件过大")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            output = io.BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(output, format="JPEG", quality=85)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("远程内容不是有效图片") from exc


def resize_cover_as_jpeg(content: bytes, size: str) -> bytes:
    """Bounded display variants, preserving aspect ratio and never upscaling."""
    from app.cover_cache import COVER_VARIANTS
    edge = COVER_VARIANTS[size]
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            thumbnail = ImageOps.exif_transpose(image).convert("RGB")
            output = io.BytesIO()
            thumbnail.save(output, format="JPEG", quality=82, optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("封面缩略图生成失败") from exc
