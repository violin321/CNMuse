"""Fail-closed authentication and request-origin checks for the control plane."""
import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import time
import threading
import unicodedata
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse

from app.database import get_auth_credentials, save_auth_credentials

SESSION_COOKIE_NAME = "cnmuse_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 15 * 60
_SESSION_VERSION = "v2"
_PASSWORD_SCHEME = "pbkdf2_sha256"
_PASSWORD_ITERATIONS = 600_000
_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILURES: dict[tuple[str, str], dict[str, float | int]] = {}


def _loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _environment_credentials() -> tuple[str, str]:
    return os.getenv("CNMUSE_USERNAME", ""), os.getenv("CNMUSE_PASSWORD", "")


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_control_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PASSWORD_ITERATIONS)
    return f"{_PASSWORD_SCHEME}${_PASSWORD_ITERATIONS}${_encode(salt)}${_encode(digest)}"


def _password_hash_well_formed(encoded: str) -> bool:
    try:
        scheme, iterations_text, salt_text, digest_text = encoded.split("$", 3)
        iterations = int(iterations_text)
        return (
            scheme == _PASSWORD_SCHEME
            and 100_000 <= iterations <= 2_000_000
            and len(_decode(salt_text)) >= 16
            and len(_decode(digest_text)) == 32
        )
    except (ValueError, TypeError):
        return False


def _verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, iterations_text, salt_text, digest_text = encoded.split("$", 3)
        if scheme != _PASSWORD_SCHEME:
            return False
        iterations = int(iterations_text)
        if iterations < 100_000 or iterations > 2_000_000:
            return False
        expected = _decode(digest_text)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), _decode(salt_text), iterations)
        return secrets.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _credential_record() -> dict | None:
    record = get_auth_credentials()
    if record:
        return {
            "username": record["username"],
            "password_hash": record["password_hash"],
            "session_version": int(record["session_version"]),
            "source": "database",
        }
    username, password = _environment_credentials()
    if username and password:
        return {
            "username": username,
            "password": password,
            "session_version": 0,
            "source": "environment",
        }
    return None


def control_configuration_error() -> str | None:
    database_record = get_auth_credentials()
    if database_record:
        if not database_record.get("username") or not _password_hash_well_formed(database_record.get("password_hash", "")):
            return "数据库中的控制台登录配置无效"
        return None
    username, password = _environment_credentials()
    if bool(username) != bool(password):
        return "控制台账号与密码必须同时配置"
    if username and (len(password) < 16 or password == "replace-with-a-long-random-password"):
        return "控制台密码需至少 16 位且不能使用示例值"
    return None


def control_credentials_configured() -> bool:
    record = _credential_record()
    return bool(record and control_configuration_error() is None)


def current_control_account() -> dict:
    record = _credential_record()
    if not record:
        return {"username": "", "source": "unconfigured"}
    return {"username": record["username"], "source": record["source"]}


def verify_control_credentials(username: str, password: str) -> bool:
    record = _credential_record()
    if not record or not control_credentials_configured():
        return False
    if not secrets.compare_digest(username, record["username"]):
        return False
    if record["source"] == "database":
        return _verify_password(password, record["password_hash"])
    return secrets.compare_digest(password, record["password"])


def _session_key() -> bytes:
    record = _credential_record()
    if not record or not control_credentials_configured():
        raise RuntimeError("控制台登录尚未正确配置")
    if record["source"] == "database":
        material = f"{record['password_hash']}\0{record['session_version']}"
    else:
        material = f"{record['username']}\0{record['password']}\0bootstrap"
    return hashlib.sha256(f"CNMuse session {_SESSION_VERSION}\0{material}".encode()).digest()


def create_control_session(now: int | None = None) -> str:
    expires = int(now if now is not None else time.time()) + SESSION_TTL_SECONDS
    payload = f"{_SESSION_VERSION}.{expires}"
    signature = hmac.new(_session_key(), payload.encode(), hashlib.sha256).digest()
    return f"{payload}.{_encode(signature)}"


def _valid_control_session(token: str, now: int | None = None) -> bool:
    if not token or not control_credentials_configured():
        return False
    try:
        version, expiry_text, supplied = token.split(".", 2)
        expiry = int(expiry_text)
    except (ValueError, TypeError):
        return False
    current = int(now if now is not None else time.time())
    if version != _SESSION_VERSION or expiry <= current or expiry > current + SESSION_TTL_SECONDS + 60:
        return False
    payload = f"{version}.{expiry}"
    expected = _encode(hmac.new(_session_key(), payload.encode(), hashlib.sha256).digest())
    return secrets.compare_digest(supplied, expected)


def validate_new_credentials(username: str, password: str) -> tuple[str, str]:
    clean_username = unicodedata.normalize("NFKC", username or "").strip()
    if len(clean_username) < 3 or len(clean_username) > 64:
        raise ValueError("用户名长度须为 3–64 个字符")
    if ":" in clean_username or any(unicodedata.category(ch).startswith("C") for ch in clean_username):
        raise ValueError("用户名不能包含冒号、换行或控制字符")
    if len(password or "") < 16:
        raise ValueError("新密码至少需要 16 个字符")
    if len(password) > 256:
        raise ValueError("新密码不能超过 256 个字符")
    if password == "replace-with-a-long-random-password":
        raise ValueError("不能使用示例密码")
    return clean_username, password


def update_control_credentials(current_password: str, new_username: str, new_password: str) -> None:
    account = current_control_account()
    if not account["username"] or not verify_control_credentials(account["username"], current_password or ""):
        raise PermissionError("当前密码不正确")
    username, password = validate_new_credentials(new_username, new_password)
    save_auth_credentials(username, hash_control_password(password))


def is_control_authenticated(request: Request) -> bool:
    """Authenticate browser control-plane requests only with a signed session cookie."""
    return _valid_control_session(request.cookies.get(SESSION_COOKIE_NAME, ""))


def _login_key(client_host: str, username: str) -> tuple[str, str]:
    normalized = unicodedata.normalize("NFKC", username or "").strip().casefold()
    return (client_host or "unknown", normalized[:64])


def login_retry_after(client_host: str, username: str, now: float | None = None) -> int:
    """Return remaining lockout seconds for a login identity, or zero."""
    current = float(now if now is not None else time.time())
    key = _login_key(client_host, username)
    with _LOGIN_LOCK:
        entry = _LOGIN_FAILURES.get(key)
        if not entry:
            return 0
        blocked_until = float(entry.get("blocked_until", 0))
        if blocked_until > current:
            return max(1, int(blocked_until - current + 0.999))
        first_failure = float(entry.get("first_failure", current))
        if current - first_failure >= LOGIN_WINDOW_SECONDS:
            _LOGIN_FAILURES.pop(key, None)
        return 0


def record_login_attempt(client_host: str, username: str, success: bool, now: float | None = None) -> int:
    """Track failed logins without storing passwords; success clears the identity bucket."""
    current = float(now if now is not None else time.time())
    key = _login_key(client_host, username)
    with _LOGIN_LOCK:
        if success:
            _LOGIN_FAILURES.pop(key, None)
            return 0
        entry = _LOGIN_FAILURES.get(key)
        if not entry or current - float(entry.get("first_failure", current)) >= LOGIN_WINDOW_SECONDS:
            entry = {"count": 0, "first_failure": current, "blocked_until": 0.0}
        entry["count"] = int(entry.get("count", 0)) + 1
        if int(entry["count"]) >= LOGIN_MAX_FAILURES:
            entry["blocked_until"] = current + LOGIN_LOCK_SECONDS
        _LOGIN_FAILURES[key] = entry
        blocked_until = float(entry.get("blocked_until", 0))
        return max(0, int(blocked_until - current + 0.999))


def clear_login_rate_limits() -> None:
    """Test/support hook; no credential material is retained."""
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.clear()


def cookie_requires_secure(request: Request) -> bool:
    configured = os.getenv("CNMUSE_COOKIE_SECURE", "").strip().lower()
    if configured in {"1", "true", "yes", "on"}:
        return True
    if configured in {"0", "false", "no", "off"}:
        return False
    if request.url.scheme == "https":
        return True
    trust_proxy = os.getenv("CNMUSE_TRUST_PROXY_HEADERS", "").strip().lower() in {"1", "true", "yes", "on"}
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        return forwarded == "https"
    return False


def authorize_control(request: Request):
    config_error = control_configuration_error()
    if config_error:
        return JSONResponse({"detail": config_error}, status_code=503)
    if control_credentials_configured():
        if is_control_authenticated(request):
            return check_write_origin(request)
        return JSONResponse({"detail": "需要登录 CNMuse 控制台"}, status_code=401)
    if request.client and _loopback(request.client.host):
        return check_write_origin(request)
    return JSONResponse({"detail": "远程访问需要配置 CNMUSE_USERNAME 和 CNMUSE_PASSWORD"}, status_code=503)


def check_write_origin(request: Request):
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site" or (
        origin and urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower()
    ):
        return JSONResponse({"detail": "不允许跨站修改控制台数据"}, status_code=403)
    return None


def authorize_webhook(request: Request):
    token = os.getenv("CNMUSE_WEBHOOK_TOKEN", "")
    if not token:
        return JSONResponse({"detail": "MDC-NG Webhook 未配置密钥"}, status_code=503)
    supplied = request.headers.get("x-cnmuse-webhook-token", "")
    authorization = request.headers.get("authorization", "")
    if not supplied and authorization.lower().startswith("bearer "):
        supplied = authorization[7:]
    if not supplied:
        supplied = request.query_params.get("token", "")
    if not supplied or not secrets.compare_digest(supplied, token):
        return JSONResponse({"detail": "Webhook 密钥无效"}, status_code=401)
    return None
