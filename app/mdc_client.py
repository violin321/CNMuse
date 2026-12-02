import requests
from typing import Dict, Any, Optional
from app.database import get_setting, log_event
from app.version import APP_VERSION

class MDCClient:
    def __init__(self, server_url: Optional[str] = None, api_key: Optional[str] = None):
        raw = (server_url or get_setting("mdcng_server_url", "")).strip()
        if raw and not raw.startswith("http://") and not raw.startswith("https://"):
            raw = f"http://{raw}"
        self.server_url = raw.rstrip("/")
        self.api_key = (api_key or get_setting("mdcng_api_key", "")).strip()
        self.enabled = get_setting("mdcng_enabled", "false").lower() == "true"
        self.fallback_clean = get_setting("mdcng_fallback_clean", "true").lower() == "true"

    def is_configured(self) -> bool:
        return bool(self.server_url)

    def test_connection(self) -> Dict[str, Any]:
        """Probe the console without claiming a scrape/API task was submitted.

        MDC-NG exposes a web console, not a verified public scrape endpoint in
        this integration. Keep network reachability, authentication and API
        usability separate so a HTTP 200 page is not reported as "刮削成功".
        """
        if not self.server_url:
            return {
                "success": False, "reachable": False, "authenticated": False,
                "usable": False, "scrape_triggered": False,
                "error": "未配置 MDC-NG 服务器地址",
            }

        try:
            headers = {"User-Agent": f"CNMuse/{APP_VERSION}"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
                headers["X-API-Key"] = self.api_key
            resp = requests.get(self.server_url, headers=headers, timeout=5, allow_redirects=True)
            reachable = True
            authenticated = resp.status_code not in (401, 403)
            # The current bridge deliberately does not depend on an undocumented
            # MDC endpoint. A console response alone is never an API usability proof.
            usable = False
            if resp.status_code in (401, 403):
                message = f"网络可达，但 MDC-NG 认证失败 (HTTP {resp.status_code})"
                level = "WARNING"
            elif 200 <= resp.status_code < 400:
                message = "网络可达；控制台可访问，但未验证直连 API。刮削仍由 Watcher 负责"
                level = "INFO"
            else:
                message = f"网络可达，但控制台返回异常 HTTP {resp.status_code}"
                level = "WARNING"
            log_event(level, f"MDC-NG 状态探测: {self.server_url} ({message})", "mdcng")
            return {
                "success": reachable,
                "reachable": reachable,
                "authenticated": authenticated,
                "usable": usable,
                "scrape_triggered": False,
                "status_code": resp.status_code,
                "message": message,
            }
        except requests.exceptions.RequestException as e:
            log_event("WARNING", f"无法连接至 MDC-NG 服务: {e}", "mdcng")
            return {
                "success": False, "reachable": False, "authenticated": False,
                "usable": False, "scrape_triggered": False,
                "error": f"连接失败: 无法连通 {self.server_url}",
            }

    def trigger_scrape_task(self, code: str, video_path: str = "", detail_url: str = "") -> Dict[str, Any]:
        """MDC-NG has no verified direct task API; the NAS watcher owns scraping."""
        return {"success": False, "error": "请配置 MDC-NG 目录监控，不能假装刮削任务已提交"}
