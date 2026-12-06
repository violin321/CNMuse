"""Explicit, scoped outbound proxy configuration (never global socket patching)."""
from __future__ import annotations

import errno
import time
from urllib.parse import urlsplit

import requests

from app.database import get_setting


def proxy_map(proxy: str | None = None) -> dict[str, str]:
    value = get_setting("proxy", "").strip() if proxy is None else proxy.strip()
    return {"http": value, "https": value} if value else {}


def network_error_hint(exc: Exception) -> str:
    """Actionable diagnostics without exposing URLs, proxy credentials or tokens."""
    pending, seen = [exc], set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if getattr(item, "errno", None) == errno.EADDRNOTAVAIL or "Cannot assign requested address" in str(item):
            return "本机无法分配连接地址（EADDRNOTAVAIL / Errno 99）；检查容器网络、出口地址及临时端口占用，不能据此认定是缺代理"
        if isinstance(item, BaseException):
            pending.extend(arg for arg in item.args if isinstance(arg, BaseException))
            pending.extend(child for child in (item.__cause__, item.__context__, getattr(item, "reason", None))
                           if isinstance(child, BaseException))
    if isinstance(exc, requests.exceptions.ProxyError):
        return "代理连接失败；检查代理地址、端口、认证及容器到代理的可达性"
    if isinstance(exc, requests.exceptions.Timeout):
        return "连接或读取超时；检查出口网络、DNS、代理可达性与来源站点状态"
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS 证书校验失败；检查系统时间、证书链及代理证书，不建议关闭校验"
    if isinstance(exc, requests.exceptions.InvalidSchema) and "SOCKS" in str(exc):
        return "缺少 SOCKS 支持；请安装当前版本 requirements.txt 中的 requests[socks] 后重启应用"
    return "网络请求失败；检查来源地址、DNS、出口路由及代理配置"


def test_source_connection(base_url: str, proxy: str, *, direct: bool = False) -> dict:
    """One bounded read; no settings writes, scheduler starts or scraping jobs."""
    start = time.monotonic()
    mode = "direct" if direct else ("proxy" if proxy else "environment")
    result = {"mode": mode, "target_host": urlsplit(base_url).hostname}
    try:
        with requests.Session() as session:
            session.max_redirects = 3
            if direct:
                session.trust_env = False
            with session.get(
                base_url.rstrip("/") + "/tags/",
                headers={
                    "User-Agent": get_setting(
                        "user_agent",
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
                proxies={} if direct else proxy_map(proxy),
                timeout=(5, 10), stream=True,
            ) as response:
                result["status_code"] = response.status_code
                if response.status_code == 200:
                    result.update(success=True, message="来源连接成功（HTTP 200）；标签同步结果仍需实际运行确认")
                else:
                    result.update(success=False, error=f"来源返回 HTTP {response.status_code}；请检查来源地址、访问限制或站点状态")
    except requests.RequestException as exc:
        result.update(success=False, error=network_error_hint(exc))
    result["elapsed_ms"] = round((time.monotonic() - start) * 1000)
    return result
