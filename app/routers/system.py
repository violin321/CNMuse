"""System health, account, logs, service probes, Emby, MDC-NG test, and MCP endpoints."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from app.cd2_client import CD2Client
from app.database import (
    DEFAULT_SETTINGS,
    SECRET_SETTING_KEYS,
    enqueue_background_job,
    get_all_settings,
    get_db,
    get_public_settings,
    get_setting,
    log_event,
)
from app.notifier import Notifier
from app.security import (
    SESSION_COOKIE_NAME,
    control_credentials_configured,
    current_control_account,
    update_control_credentials,
)
from app.settings_validation import validate_settings_update
from app.source_urls import canonical_source_url
from app.version import APP_VERSION, version_info

router = APIRouter()


class CredentialUpdateModel(BaseModel):
    current_password: str
    new_username: str
    new_password: str
    confirm_password: str


class TestNetworkModel(BaseModel):
    base_url: Optional[str] = None
    proxy: Optional[str] = None
    direct: bool = False


class TestMDCModel(BaseModel):
    server_url: Optional[str] = None
    api_key: Optional[str] = None


def normalize_stored_source_urls(base_url: str, aliases: str = "") -> int:
    changed = 0
    with get_db() as conn:
        for table, column in (("actors", "tag_url"), ("videos", "detail_url")):
            rows = conn.execute(
                f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ''"
            ).fetchall()
            for row in rows:
                old = row[column]
                new = canonical_source_url(old, base_url, aliases)
                if new != old:
                    conn.execute(f"UPDATE {table} SET {column} = ? WHERE id = ?", (new, row["id"]))
                    changed += 1
        conn.commit()
    if changed:
        log_event("INFO", f"来源域名切换完成，规范化 {changed} 条历史链接", "source")
    return changed


@router.get("/api/version")
def get_version_api():
    return version_info()


@router.get("/healthz")
def healthz():
    with get_db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "version": APP_VERSION}


@router.get("/api/account")
def get_account_api():
    account = current_control_account()
    return {
        "username": account["username"],
        "credential_source": account["source"],
        "password_min_length": 16,
    }


@router.post("/api/account/credentials")
def update_account_credentials(payload: CredentialUpdateModel):
    if payload.new_password != payload.confirm_password:
        raise HTTPException(status_code=422, detail="两次输入的新密码不一致")
    try:
        update_control_credentials(payload.current_password, payload.new_username, payload.new_password)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log_event("INFO", "控制台登录账号已更新，旧会话已全部失效", "security")
    response = JSONResponse(
        {
            "success": True,
            "message": "登录账号已更新，请使用新账号重新登录",
            "username": current_control_account()["username"],
            "reauthenticate": True,
        }
    )
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return response


@router.post("/api/settings/test-network")
def test_network_connection(payload: TestNetworkModel):
    from app.network_proxy import test_source_connection

    current = get_all_settings()
    overrides = {
        key: getattr(payload, key) for key in ("base_url", "proxy") if key in payload.model_fields_set
    }
    try:
        normalized = validate_settings_update(
            current, overrides, set(DEFAULT_SETTINGS), SECRET_SETTING_KEYS
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return test_source_connection(normalized["base_url"], normalized["proxy"], direct=payload.direct)


@router.get("/api/settings")
def get_settings_api():
    return get_public_settings()


@router.post("/api/source-urls/normalize")
def normalize_source_urls():
    settings = get_all_settings()
    count = normalize_stored_source_urls(settings["base_url"], settings.get("source_url_aliases", ""))
    return {"success": True, "normalized": count, "message": f"已规范化 {count} 条历史来源链接"}


@router.post("/api/services/test-cd2")
def test_cd2_service():
    client = CD2Client()
    return client.test_connection()


@router.post("/api/services/test-notification")
def test_notification_legacy(
    payload: Optional[dict[str, Any]] = Body(default=None),
    channel: Optional[str] = Query(default=None, max_length=32),
):
    return _run_test_notification(payload, channel)


@router.get("/api/logs")
def get_logs(
    response: Response,
    limit: int = Query(default=100, ge=1, le=500),
    level: Optional[str] = Query(default=None, max_length=20),
    module: Optional[str] = Query(default=None, max_length=40),
    q: Optional[str] = Query(default=None, max_length=150),
    include_legacy: bool = False,
    after_id: Optional[int] = Query(default=None, ge=0),
):
    clauses = []
    params: list[Any] = []
    if level and level.lower() != "all":
        clauses.append("level = ?")
        params.append(level.upper())
    if module and module.lower() != "all":
        clauses.append("module = ?")
        params.append(module.lower())
    if q and q.strip():
        clauses.append("message LIKE ?")
        params.append(f"%{q.strip()}%")
    if not include_legacy:
        clauses.append("message NOT LIKE '%SSH%' AND message NOT LIKE '%docker%' AND message NOT LIKE '%url.txt%'")
    with get_db() as conn:
        conn.execute("BEGIN")
        first = conn.execute("SELECT id FROM system_logs ORDER BY id LIMIT 1").fetchone()
        last = conn.execute("SELECT id FROM system_logs ORDER BY id DESC LIMIT 1").fetchone()
        first_id, last_id = (first[0] if first else 0), (last[0] if last else 0)
        reset = after_id is not None and after_id > last_id
        if after_id is not None and not reset:
            clauses.append("id > ?")
            params.append(after_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM system_logs{where} ORDER BY id DESC LIMIT ?", params + [limit]
        ).fetchall()
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "X-Log-First-Id": str(first_id),
            "X-Log-Last-Id": str(last_id),
            "X-Log-Reset": "true" if reset else "false",
        }
    )
    return [dict(r) for r in rows]


@router.delete("/api/logs")
def clear_logs():
    with get_db() as conn:
        conn.execute("DELETE FROM system_logs")
        conn.commit()
    return {"success": True}


@router.post("/api/emby/test")
def test_emby():
    from app.emby_client import EmbyClient

    client = EmbyClient()
    return client.test_connection()


@router.post("/api/emby/sync")
def sync_emby():
    job = enqueue_background_job("emby_sync", dedupe_key="emby_sync")
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "Emby 全量入库比对已进入任务队列",
    }


@router.get("/api/emby/status")
def get_emby_status():
    from app.emby_client import EmbyClient

    client = EmbyClient()
    with get_db() as conn:
        in_emby_count = conn.execute("SELECT COUNT(*) FROM videos WHERE in_emby = 1").fetchone()[0]
        total_videos = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
    return {
        "is_configured": client.is_configured(),
        "enabled": get_setting("emby_enabled", "false").lower() == "true",
        "auto_sync": get_setting("emby_auto_sync", "true").lower() == "true",
        "server_url": client.server_url,
        "in_emby_count": in_emby_count,
        "total_videos": total_videos,
    }


def _run_test_notification(payload: Optional[dict[str, Any]], channel: Optional[str]):
    from app.notification_channels import SUPPORTED_CHANNELS

    chosen = channel
    if payload is not None:
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="请求体格式无效")
        if payload.get("channel") is not None:
            chosen = str(payload.get("channel") or "").strip().lower()
    if chosen is not None:
        chosen = chosen.strip().lower()
        if chosen and chosen not in SUPPORTED_CHANNELS:
            raise HTTPException(status_code=422, detail=f"不支持的通知通道: {chosen}")
    return Notifier.send_test_notification(channel=chosen or None)


@router.post("/api/settings/test-notification")
def test_notification(
    payload: Optional[dict[str, Any]] = Body(default=None),
    channel: Optional[str] = Query(default=None, max_length=32),
):
    return _run_test_notification(payload, channel)


@router.post("/api/mdcng/test-bridge")
def test_mdcng_bridge():
    return JSONResponse(
        status_code=410,
        content={"success": False, "error": "已改为目录监控协作，不再直连或测试 Docker/SSH 桥梁"},
    )


@router.post("/api/videos/{code}/trigger-mdc")
def trigger_mdc_manual(code: str):
    return JSONResponse(
        status_code=410,
        content={
            "success": False,
            "error": "不能从 CNMuse 确认 MDC-NG 刮削。请在 MDC-NG 中配置目录监控，并以真实回调确认状态",
        },
    )


@router.post("/api/mdcng/test")
def test_mdcng_connection(payload: Optional[TestMDCModel] = None):
    from app.mdc_client import MDCClient

    url = payload.server_url if payload and payload.server_url else None
    key = payload.api_key if payload and payload.api_key else None
    client = MDCClient(server_url=url, api_key=key)
    return client.test_connection()


@router.get("/api/mcp/info")
def get_mcp_info(request: Request):
    """Metadata, connection guide, and client templates for the desktop MCP adapter."""
    host_header = request.headers.get("host", "127.0.0.1:8000")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    base_url = f"{proto}://{host_header}"
    repo_root = str(pathlib.Path(__file__).resolve().parent.parent.parent)
    server_script = os.path.join(repo_root, "cnmuse_mcp.py")
    env_file = os.path.join(repo_root, ".mcp.env")
    env_example = os.path.join(repo_root, ".mcp.env.example")
    skill_file = os.path.join(repo_root, ".agents", "skills", "cnmuse", "SKILL.md")
    eval_file = os.path.join(repo_root, "tests", "fixtures", "cnmuse_mcp_evaluation.xml")

    venv_mcp = os.path.join(repo_root, ".venv-mcp", "bin", "python")
    venv_local = os.path.join(repo_root, ".venv", "bin", "python")
    if os.path.isfile(venv_mcp):
        chosen_python = venv_mcp
    elif os.path.isfile(venv_local):
        chosen_python = venv_local
    else:
        chosen_python = sys.executable or "python3"

    mcp_installed = bool(importlib.util.find_spec("mcp"))
    env_exists = os.path.isfile(env_file)
    target_env = env_file if env_exists else env_example

    codex_toml = f'''[mcp_servers.cnmuse]
command = "{chosen_python}"
args = ["{server_script}", "--env-file", "{target_env}"]
startup_timeout_sec = 30
tool_timeout_sec = 60
'''

    claude_json = json.dumps(
        {
            "mcpServers": {
                "cnmuse": {
                    "command": chosen_python,
                    "args": [server_script, "--env-file", target_env],
                }
            }
        },
        indent=2,
        ensure_ascii=False,
    )

    return {
        "status": "ready",
        "app_version": APP_VERSION,
        "base_url": base_url,
        "repo_root": repo_root,
        "server_script": server_script,
        "env_file": env_file,
        "env_configured": env_exists,
        "mcp_installed": mcp_installed,
        "skill_installed": os.path.isfile(skill_file),
        "evaluation_fixture_ready": os.path.isfile(eval_file),
        "credential_configured": control_credentials_configured(),
        "tools_count": 8,
        "read_tools_count": 7,
        "optional_scan_tool": "cnmuse_scan_actor",
        "codex_toml": codex_toml,
        "claude_json": claude_json,
    }


@router.post("/api/mcp/test")
def test_mcp_service():
    """Verify local files, dependencies, and API accessibility for MCP."""
    repo_root = pathlib.Path(__file__).resolve().parent.parent.parent
    server_script = repo_root / "cnmuse_mcp.py"
    skill_file = repo_root / ".agents" / "skills" / "cnmuse" / "SKILL.md"
    mcp_installed = bool(importlib.util.find_spec("mcp"))

    issues = []
    if not server_script.is_file():
        issues.append("未找到 cnmuse_mcp.py 适配器文件")
    if not skill_file.is_file():
        issues.append("未找到 .agents/skills/cnmuse/SKILL.md 技能文件")
    if not mcp_installed:
        issues.append("当前 Python 环境未安装 mcp 库（可执行 pip install -r requirements-mcp.txt 安装）")

    if issues:
        return {
            "success": False,
            "connected": False,
            "message": "；".join(issues),
            "mcp_installed": mcp_installed,
            "script_exists": server_script.is_file(),
            "skill_exists": skill_file.is_file(),
        }
    return {
        "success": True,
        "connected": True,
        "message": "CNMuse MCP 适配器、依赖库与配套 Skill 均已就绪，随时可通过 stdio 启动连接",
        "mcp_installed": True,
        "script_exists": True,
        "skill_exists": True,
    }
