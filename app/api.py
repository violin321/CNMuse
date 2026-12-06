import os
import sys
import importlib.util
import pathlib
import json
import secrets
import re
import fcntl
import hashlib
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit
from datetime import date, datetime, timedelta
from fastapi import FastAPI, HTTPException, Path as ApiPath, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from typing import Annotated, Optional, List, Dict, Any, Literal, Union

from app.database import (
    DEFAULT_SETTINGS, SECRET_SETTING_KEYS, enqueue_background_job, get_all_settings,
    get_background_job_summary, get_background_job_status, get_db, get_public_settings, init_db, list_background_jobs,
    log_event, record_cd2_submission, retry_background_job, recover_stale_background_jobs,
    sync_collection_candidates, list_collection_candidates,
    update_settings, get_setting,
)
from app.cd2_client import CD2Client
from app.notifier import Notifier
from app.nfo import build_movie_nfo
from app.security import (
    SESSION_COOKIE_NAME, SESSION_TTL_SECONDS, authorize_control, authorize_webhook,
    check_write_origin, control_configuration_error, control_credentials_configured,
    cookie_requires_secure, create_control_session, current_control_account,
    is_control_authenticated, login_retry_after, record_login_attempt,
    update_control_credentials, verify_control_credentials,
)
from app.scheduler import get_scheduler_status, start_scheduler, stop_scheduler
from app.settings_validation import validate_settings_update
from app.source_urls import canonical_source_url
from app.version import APP_VERSION, BUILD_ID, version_info
from app.subscription_scope import subscription_expected_sql as _subscription_expected_sql
from app.workbench import router as workbench_router
from app.intake_projection import (
    META as INTAKE_META, annotate_intake, intake_snapshot_cte,
    register_intake_functions,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # One owner must hold the queue for its entire life. Recovering another live
    # worker's running job would otherwise mark active CD2 writes as failed.
    from app import database as database_module
    lock_path = os.path.join(os.path.dirname(database_module.DB_PATH), ".cnmuse-worker.lock")
    with open(lock_path, "a+b") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("任务队列已由另一 CNMuse 实例占用；请只运行一个实例") from exc
        try:
            init_db()
            recovered = recover_stale_background_jobs()
            if recovered:
                log_event("WARNING", f"发现 {recovered} 个中断任务；未确认的外部操作不会自动重复执行", "jobs")
            start_scheduler()
            log_event("INFO", "应用服务已启动", "api")
            try:
                yield
            finally:
                stop_scheduler()
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


app = FastAPI(
    title="CNMuse",
    description="CNMuse 影视资产调度中心 - 集成 CloudDrive2 与 MDC-NG",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.include_router(workbench_router)

PUBLIC_CONTROL_PATHS = {"/login", "/logout", "/favicon.svg", "/favicon.ico"}
LOGIN_CSRF_COOKIE = "cnmuse_login_csrf"
REVIEW_SNAPSHOT_PATH = re.compile(
    r"^/api/videos/[^/]+/(?:source-resources(?:/supplements)?|collection-review|collection-leftovers|shared-resource(?:/group)?)$"
)

def _secure_response(response: Response, request: Request) -> Response:
    # Eligibility and review snapshots contain expiring evidence. Apply this at
    # the response boundary so errors cannot replay an older actionable state.
    if request.method in {"GET", "HEAD"} and (REVIEW_SNAPSHOT_PATH.fullmatch(request.url.path)
            or re.fullmatch(r"/api/actors/\d+/(?:identity|profile)",request.url.path)):
        response.headers["Cache-Control"] = "no-store"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    # Cloudflare adds Web Analytics and, when enabled, JavaScript Detection to
    # HTML at the edge. Permit only the Web Analytics script host; a
    # per-response nonce lets Cloudflare authorize its generated inline
    # detection script without weakening script-src to unsafe-inline.
    # Automatic analytics injection reports to same-origin /cdn-cgi/rum.
    script_sources = "'self' 'unsafe-eval'"
    if response.headers.get("content-type", "").lower().startswith("text/html"):
        script_sources += f" https://static.cloudflareinsights.com 'nonce-{secrets.token_urlsafe(18)}'"
    response.headers.setdefault(
        "Content-Security-Policy",
        f"default-src 'self'; script-src {script_sources}; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; media-src 'self' http: https:; font-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    )
    if cookie_requires_secure(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.middleware("http")
async def enforce_access_boundary(request: Request, call_next):
    path = request.url.path
    if path == "/api/webhook/mdcng":
        denial = authorize_webhook(request)
    elif path in PUBLIC_CONTROL_PATHS or path.startswith("/static/") or path == "/healthz":
        denial = None
    else:
        denial = authorize_control(request)
        if denial is not None and denial.status_code == 401 and path == "/":
            next_path = request.url.path
            if request.url.query:
                next_path += "?" + request.url.query
            response = RedirectResponse(url=f"/login?next={quote(next_path, safe='/')}", status_code=303)
            return _secure_response(response, request)
    if denial is not None:
        return _secure_response(denial, request)
    response = await call_next(request)
    return _secure_response(response, request)

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
ASSET_VERSION_TOKEN = "{{ASSET_VERSION}}"


def _asset_content_hash() -> str:
    """One startup fingerprint: same-version patches must invalidate CDN assets."""
    digest = hashlib.sha256()
    for root, dirs, names in os.walk(STATIC_DIR):
        dirs.sort()
        for name in sorted(names):
            if not name.endswith(('.js', '.css', '.svg', '.woff2')):
                continue
            path = os.path.join(root, name)
            digest.update(os.path.relpath(path, STATIC_DIR).encode())
            with open(path, 'rb') as asset:
                for chunk in iter(lambda: asset.read(65536), b''):
                    digest.update(chunk)
    return digest.hexdigest()[:12]


ASSET_CONTENT_HASH = _asset_content_hash()


def _render_html_template(filename: str, replacements: Optional[Dict[str, str]] = None) -> str:
    """Render small server-owned placeholders while leaving Vue bindings untouched."""
    with open(os.path.join(TEMPLATES_DIR, filename), "r", encoding="utf-8") as template:
        content = template.read()
    content = content.replace(ASSET_VERSION_TOKEN, quote(f"{APP_VERSION}-{BUILD_ID}-{ASSET_CONTENT_HASH}", safe=""))
    for token, value in (replacements or {}).items():
        content = content.replace(token, value)
    return content

if os.path.exists(STATIC_DIR):
    from fastapi.staticfiles import StaticFiles
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# ----------------- Favicon -----------------
@app.api_route('/favicon.svg', methods=['GET', 'HEAD'], include_in_schema=False)
@app.api_route('/favicon.ico', methods=['GET', 'HEAD'], include_in_schema=False)
def favicon():
    fav_path = os.path.join(TEMPLATES_DIR, 'favicon.svg')
    return FileResponse(fav_path, media_type='image/svg+xml')


class SettingsUpdateModel(BaseModel):
    settings: Dict[str, Any]

class PushDownloadModel(BaseModel):
    dest_folder: Optional[str] = None
    magnet: Optional[str] = None
    archive_collection: bool = False

class TaskBatchModel(BaseModel):
    ids: List[int]

class VideoBatchModel(BaseModel):
    codes: List[str]

class CollectionReviewArchiveModel(BaseModel):
    review_revision: str = Field(min_length=64, max_length=64)

class CollectionReviewResolveModel(CollectionReviewArchiveModel):
    action: Literal["single", "multipart", "collection"]
    candidate_path: Optional[str] = None
    candidate_paths: Optional[List[str]] = None

class CollectionCandidateAssignModel(BaseModel):
    candidate_ids: List[int] = Field(default_factory=list, min_length=1, max_length=50)
    target_code: str = Field(min_length=1, max_length=100)

class CollectionCandidatePublishModel(BaseModel):
    candidate_ids: List[int] = Field(default_factory=list, min_length=1, max_length=50)
    target_code: str = Field(min_length=1, max_length=100)
    action: Literal["single", "multipart"] = "single"

class SharedResourceConfirmModel(BaseModel):
    source_code: str = Field(min_length=1, max_length=100)
    resource_id: Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)] = 0
    review_revision: str = Field(min_length=64, max_length=64, pattern=r'^[0-9a-f]{64}$')
    candidate_ids: List[Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]] = Field(min_length=1, max_length=50)
    action: Literal['single', 'multipart'] = 'single'

class SubscribeModel(BaseModel):
    subscribed: bool
    start_date: Optional[str] = None
    backfill_history: bool = True

class ActorIdentityPreviewModel(BaseModel):
    target_actor_id: Annotated[int, Field(strict=True, gt=0)]

class ActorIdentityMergeModel(ActorIdentityPreviewModel):
    review_revision: str = Field(pattern=r"^[a-f0-9]{64}$")

class ActorIdentityDetachModel(BaseModel):
    review_revision: str = Field(pattern=r"^[a-f0-9]{64}$")

class VideoMagnetUpdateModel(BaseModel):
    magnet: str
    auto_transfer: bool = False

class VideoStatusUpdateModel(BaseModel):
    pipeline_state: Literal[
        "pending",
        "transfer_failed",
        "awaiting_file",
        "awaiting_mdc",
        "mdc_failed",
        "awaiting_emby",
        "in_emby",
    ]
    note: Optional[str] = None


class MDCShortCodeReviewModel(BaseModel):
    """Manual handoff data for source IDs MDC-NG cannot safely search."""

    parser_code: str = Field(min_length=3, max_length=64)
    override_url: Optional[str] = Field(default=None, max_length=500)
    note: Optional[str] = Field(default=None, max_length=300)
    mark_waiting: bool = False


class CredentialUpdateModel(BaseModel):
    current_password: str
    new_username: str
    new_password: str
    confirm_password: str

def _safe_next_path(value: str | None) -> str:
    candidate = (value or "/").strip()
    if not candidate.startswith("/") or candidate.startswith("//") or candidate.startswith("/login"):
        return "/"
    return candidate


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/"):
    if (control_credentials_configured() and is_control_authenticated(request)) or (
        not control_credentials_configured() and control_configuration_error() is None
        and request.client and request.client.host in ("127.0.0.1", "::1")
    ):
        return RedirectResponse(_safe_next_path(next), status_code=303)
    csrf_token = secrets.token_urlsafe(32)
    content = _render_html_template(
        "login.html", {"{{LOGIN_CSRF_TOKEN}}": csrf_token}
    )
    response = HTMLResponse(
        content,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )
    response.set_cookie(
        LOGIN_CSRF_COOKIE,
        csrf_token,
        max_age=10 * 60,
        httponly=True,
        secure=cookie_requires_secure(request),
        samesite="lax",
        path="/login",
    )
    return response


@app.post("/login")
async def login_submit(request: Request):
    config_error = control_configuration_error()
    if config_error:
        return JSONResponse({"detail": config_error}, status_code=503)
    form = await request.form()
    next_path = _safe_next_path(str(form.get("next") or "/"))
    form_token = str(form.get("csrf_token") or "")
    cookie_token = request.cookies.get(LOGIN_CSRF_COOKIE, "")
    if not form_token or not cookie_token or not secrets.compare_digest(form_token, cookie_token):
        return RedirectResponse(url=f"/login?error=expired&next={quote(next_path, safe='/')}", status_code=303)

    username = str(form.get("username") or "")
    password = str(form.get("password") or "")
    client_host = request.client.host if request.client else "unknown"
    retry_after = login_retry_after(client_host, username)
    if retry_after:
        response = RedirectResponse(
            url=f"/login?error=rate&retry={retry_after}&next={quote(next_path, safe='/')}",
            status_code=303,
            headers={"Retry-After": str(retry_after)},
        )
        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/login")
        return response

    authenticated = verify_control_credentials(username, password)
    retry_after = record_login_attempt(client_host, username, authenticated)
    if not authenticated:
        error = "rate" if retry_after else "credentials"
        suffix = f"&retry={retry_after}" if retry_after else ""
        response = RedirectResponse(
            url=f"/login?error={error}{suffix}&next={quote(next_path, safe='/')}",
            status_code=303,
            headers={"Retry-After": str(retry_after)} if retry_after else None,
        )
        response.delete_cookie(LOGIN_CSRF_COOKIE, path="/login")
        return response

    response = RedirectResponse(next_path, status_code=303)
    response.set_cookie(
        SESSION_COOKIE_NAME,
        create_control_session(),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=cookie_requires_secure(request),
        samesite="lax",
        path="/",
    )
    response.delete_cookie(LOGIN_CSRF_COOKIE, path="/login")
    return response


@app.post("/logout")
async def logout(request: Request):
    # Logging out only deletes this browser's cookie. SameSite=Lax already keeps
    # the session cookie off cross-site POSTs, and no server-side state mutates.
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return response


@app.get("/api/version")
def get_version_api():
    """Return the release metadata shown in the authenticated console header."""
    return version_info()


@app.get("/healthz")
def healthz():
    with get_db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "version": app.version}


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def index():
    return HTMLResponse(
        _render_html_template("index.html"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"},
    )

# ----------------- Dashboard Stats -----------------
def _intake_page_annotations(conn, video_ids) -> dict:
    """Read the workbench projection for one catalog page, without remote work."""
    ids = list(dict.fromkeys(video_ids))
    if not ids:
        return {}
    register_intake_functions(conn)
    rows = conn.execute(
        intake_snapshot_cte() + ' SELECT * FROM classified WHERE id IN (SELECT value FROM json_each(?))',
        (json.dumps(ids),),
    ).fetchall()
    result = {}
    for row in rows:
        item = annotate_intake(row)
        result[item['id']] = {
            'intake_stage': item['stage'], 'intake_label': item['label'],
            'intake_group': item['group'], 'intake_pending': item['group'] not in ('done','folded'),
            'intake_reason': item['reason'], 'intake_next_step': item['next_step'],
            'intake_counts': {key: value for key, value in item.items()
                              if key.endswith('_count') and key != 'attempt_count'},
        }
    return result


def _intake_summary(conn, where='subscription_expected=1', params=()) -> dict:
    """Processing work is independent of whether the main film is in Emby."""
    register_intake_functions(conn)
    rows = conn.execute(
        intake_snapshot_cte() + ' SELECT stage, COUNT(*) n, '
        'SUM(CASE WHEN in_emby=1 THEN 1 ELSE 0 END) in_emby_count '
        'FROM classified WHERE ' + where + ' GROUP BY stage', params,
    ).fetchall()
    counts = {stage: 0 for stage in INTAKE_META}
    counts.update({row['stage']: row['n'] for row in rows})
    summary = {group: sum(counts[stage] for stage, meta in INTAKE_META.items()
                          if meta['group'] == group)
               for group in ['attention', 'processing', 'waiting', 'done']}
    summary.update(all=sum(counts.values()), pending=sum(counts[stage] for stage in INTAKE_META
                                                        if INTAKE_META[stage]['group'] not in ('done','folded')),
                   counts=counts,
                   in_emby_pending=sum(row['in_emby_count'] for row in rows
                                       if INTAKE_META[row['stage']]['group'] not in ('done','folded')))
    return summary


def _subscription_stage_sql(video_alias: str = "videos") -> str:
    """Classify one non-Emby subscription item by its first incomplete stage."""
    return f"""CASE
        WHEN COALESCE({video_alias}.download_status, 'pending') = 'failed'
            THEN 'transfer_failed'
        WHEN COALESCE({video_alias}.download_status, 'pending') != 'success'
            THEN 'awaiting_transfer'
        WHEN COALESCE({video_alias}.mdc_status, 'none') IN ('', 'none', 'pending')
            THEN 'awaiting_file'
        WHEN {video_alias}.mdc_status = 'ready_for_mdc'
            THEN 'awaiting_mdc'
        WHEN {video_alias}.mdc_status = 'verification_pending'
            THEN 'awaiting_metadata'
        WHEN {video_alias}.mdc_status = 'metadata_conflict'
            THEN 'metadata_conflict'
        WHEN {video_alias}.mdc_status IN ('failed', 'fallback_cleaned')
            THEN 'mdc_failed'
        WHEN {video_alias}.mdc_status = 'success'
            THEN 'awaiting_emby'
        ELSE 'review'
    END"""


VIDEO_STATUS_PRESETS = {
    "pending": {"download_status": "pending", "mdc_status": "none", "in_emby": 0},
    "transfer_failed": {"download_status": "failed", "mdc_status": "none", "in_emby": 0},
    "awaiting_file": {"download_status": "success", "mdc_status": "pending", "in_emby": 0},
    "awaiting_mdc": {"download_status": "success", "mdc_status": "ready_for_mdc", "in_emby": 0},
    "mdc_failed": {"download_status": "success", "mdc_status": "failed", "in_emby": 0},
    "awaiting_emby": {"download_status": "success", "mdc_status": "success", "in_emby": 0},
    "in_emby": {"download_status": "success", "mdc_status": "success", "in_emby": 1},
}

_MDC_MANUAL_CODE_RE = re.compile(r"^[A-Za-z]{1,12}-\d{2,8}(?:-\d{1,3})?$")


def _validate_mdc_short_code(value: str) -> str:
    code = str(value or "").strip()
    if not _MDC_MANUAL_CODE_RE.fullmatch(code):
        raise HTTPException(
            status_code=422,
            detail="解析番号需使用 MDC-NG 可识别格式，例如 M-070；不会自动补横线或补零",
        )
    return code.upper()


def _validate_mdc_override_url(value: str, source_url: str) -> str:
    candidate = str(value or source_url or "").strip()
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.path.rstrip("/").lower().startswith("/video/"):
        raise HTTPException(status_code=422, detail="详情页必须是 http(s) 的 /video/ 作品链接")
    return candidate


@app.get("/api/stats")
def get_stats():
    subscription_scope = _subscription_expected_sql("v")
    subscription_stage = _subscription_stage_sql("v")
    with get_db() as conn:
        # Keep headline counts and the intake projection on one WAL snapshot.
        conn.execute('BEGIN')
        total_actors = conn.execute("SELECT COUNT(*) FROM actors WHERE canonical_actor_id IS NULL").fetchone()[0]
        sub_actors = conn.execute("SELECT COUNT(DISTINCT COALESCE(canonical_actor_id,id)) FROM actors WHERE is_subscribed = 1").fetchone()[0]
        total_videos = conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]
        total_downloads = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE download_status = 'success' AND COALESCE(media_type, 'movie') != 'collection'"
        ).fetchone()[0]
        pending_downloads = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE download_status = 'pending' AND COALESCE(media_type, 'movie') != 'collection'"
        ).fetchone()[0]
        failed_downloads = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE download_status = 'failed' AND COALESCE(media_type, 'movie') != 'collection'"
        ).fetchone()[0]
        in_emby_videos = conn.execute("SELECT COUNT(*) FROM videos WHERE in_emby = 1").fetchone()[0]
        collection_videos = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE media_type = 'collection'"
        ).fetchone()[0]
        collection_review_videos = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE mdc_status = 'collection_review'"
        ).fetchone()[0]
        awaiting_file_videos = conn.execute(
            "SELECT COUNT(*) FROM videos WHERE download_status = 'success' AND mdc_status = 'pending'"
        ).fetchone()[0]
        oldest_awaiting_file_at = conn.execute(
            """SELECT MIN(last_submitted_at) FROM (
                   SELECT MAX(t.created_at) AS last_submitted_at
                   FROM videos v
                   LEFT JOIN download_tasks t
                     ON t.video_code = v.code AND t.status = 'success'
                   WHERE v.download_status = 'success' AND v.mdc_status = 'pending'
                   GROUP BY v.id
               )"""
        ).fetchone()[0]
        subscription_pending = conn.execute(
            f"""SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(stage = 'awaiting_transfer'), 0) AS awaiting_transfer,
                    COALESCE(SUM(stage = 'transfer_failed'), 0) AS transfer_failed,
                    COALESCE(SUM(stage IN ('awaiting_transfer', 'transfer_failed')), 0) AS not_submitted,
                    COALESCE(SUM(stage = 'awaiting_file'), 0) AS awaiting_file,
                    COALESCE(SUM(stage = 'awaiting_mdc'), 0) AS awaiting_mdc,
                    COALESCE(SUM(stage = 'awaiting_metadata'), 0) AS awaiting_metadata,
                    COALESCE(SUM(stage = 'metadata_conflict'), 0) AS metadata_conflict,
                    COALESCE(SUM(stage = 'mdc_failed'), 0) AS mdc_failed,
                    COALESCE(SUM(stage = 'awaiting_emby'), 0) AS awaiting_emby,
                    COALESCE(SUM(stage = 'review'), 0) AS review,
                    COALESCE(SUM(publish_time IS NULL OR TRIM(publish_time) = ''), 0) AS unknown_publish_time,
                    MIN(CASE
                        WHEN publish_time IS NOT NULL AND TRIM(publish_time) != ''
                        THEN DATE(publish_time)
                    END) AS oldest_publish_time
                FROM (
                    SELECT v.publish_time, {subscription_stage} AS stage
                    FROM videos v
                    WHERE COALESCE(v.in_emby, 0) = 0
                      AND {subscription_scope}
                ) subscription_backlog"""
        ).fetchone()
        subscription_pending_actor_count = conn.execute(
            """SELECT COUNT(DISTINCT COALESCE(a.canonical_actor_id,a.id))
               FROM actors a
               JOIN video_actors va ON va.actor_id = a.id
               JOIN videos v ON v.id = va.video_id
               WHERE a.is_subscribed = 1
                 AND COALESCE(v.in_emby, 0) = 0
                 AND COALESCE(v.media_type, 'movie') != 'collection'
                 AND (
                     a.subscription_start_date IS NULL
                     OR TRIM(a.subscription_start_date) = ''
                     OR a.subscription_start_date = 'all'
                     OR v.publish_time IS NULL
                     OR TRIM(v.publish_time) = ''
                     OR DATE(v.publish_time) >= DATE(a.subscription_start_date)
                 )"""
        ).fetchone()[0]
        source_studios = conn.execute(
            "SELECT COUNT(*) FROM studios WHERE source_video_count > 0"
        ).fetchone()[0]
        library_studios = conn.execute(
            "SELECT COUNT(DISTINCT studio_id) FROM video_studios"
        ).fetchone()[0]
        studios_updated_7d = conn.execute(
            """SELECT COUNT(DISTINCT vs.studio_id)
               FROM video_studios vs
               JOIN videos v ON v.id = vs.video_id
               WHERE DATE(v.publish_time) >= DATE('now', '-7 days')"""
        ).fetchone()[0]
        top_studio = conn.execute(
            """SELECT s.name, COUNT(DISTINCT vs.video_id) AS library_count
               FROM studios s
               JOIN video_studios vs ON vs.studio_id = s.id
               GROUP BY s.id
               ORDER BY library_count DESC, s.name ASC
               LIMIT 1"""
        ).fetchone()
        workbench_summary = _intake_summary(conn)
        workbench_summary['scope'] = 'subscription'

    return {
        "total_actors": total_actors,
        "subscribed_actors": sub_actors,
        "total_videos": total_videos,
        "total_downloads": total_downloads,
        "pending_downloads": pending_downloads,
        "failed_downloads": failed_downloads,
        "in_emby_videos": in_emby_videos,
        "collection_videos": collection_videos,
        "collection_review_videos": collection_review_videos,
        "awaiting_file_videos": awaiting_file_videos,
        "oldest_awaiting_file_at": oldest_awaiting_file_at,
        "subscription_pending_videos": subscription_pending["total"],
        "workbench_summary": workbench_summary,
        "subscription_pending_actor_count": subscription_pending_actor_count,
        "source_studios": source_studios,
        "library_studios": library_studios,
        "studios_updated_7d": studios_updated_7d,
        "top_studio_name": top_studio["name"] if top_studio else "",
        "top_studio_video_count": int(top_studio["library_count"]) if top_studio else 0,
        "subscription_pending_not_submitted": subscription_pending["not_submitted"],
        "subscription_pending_awaiting_transfer": subscription_pending["awaiting_transfer"],
        "subscription_pending_transfer_failed": subscription_pending["transfer_failed"],
        "subscription_pending_awaiting_file": subscription_pending["awaiting_file"],
        "subscription_pending_awaiting_mdc": subscription_pending["awaiting_mdc"],
        "subscription_pending_awaiting_metadata": subscription_pending["awaiting_metadata"],
        "subscription_pending_metadata_conflict": subscription_pending["metadata_conflict"],
        "subscription_pending_mdc_failed": subscription_pending["mdc_failed"],
        "subscription_pending_awaiting_emby": subscription_pending["awaiting_emby"],
        "subscription_pending_review": subscription_pending["review"],
        "subscription_pending_unknown_publish_time": subscription_pending["unknown_publish_time"],
        "oldest_subscription_pending_publish_time": subscription_pending["oldest_publish_time"],
        "scheduler": get_scheduler_status(),
        "background_jobs": get_background_job_summary(),
    }

# ----------------- Actors -----------------
def _actor_identity_video_sql(video_alias="v", match="= ?"):
    """Match a source name or alias through the same manually confirmed person."""
    return f"""EXISTS (SELECT 1 FROM actors identity_source
        JOIN actors identity_match ON COALESCE(identity_source.canonical_actor_id,identity_source.id)
            = COALESCE(identity_match.canonical_actor_id,identity_match.id)
        WHERE EXISTS (SELECT 1 FROM (
            SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases
        ) identity_name WHERE identity_name.actor_id=identity_match.id AND identity_name.name {match})
        AND ({video_alias}.actor_name=identity_source.name
            OR EXISTS (SELECT 1 FROM actor_source_aliases history_name
                       WHERE history_name.actor_id=identity_source.id AND history_name.name={video_alias}.actor_name)
            OR EXISTS (SELECT 1 FROM video_actors identity_va
                WHERE identity_va.video_id={video_alias}.id AND identity_va.actor_id=identity_source.id)))"""


def _identity_api_error(exc):
    raise HTTPException(404 if isinstance(exc, LookupError) else 409, str(exc)) from exc


@app.get("/api/actors/{actor_id}/identity")
def get_actor_identity(actor_id: int = ApiPath(ge=1)):
    from app.actor_identity import describe_actor
    with get_db() as conn:
        conn.execute('BEGIN')
        try:
            actor = describe_actor(conn, actor_id)
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
    return {"success": True, "actor": actor}


@app.post("/api/actors/{actor_id}/identity/preview")
def preview_actor_identity(actor_id: int, payload: ActorIdentityPreviewModel):
    from app.actor_identity import identity_preview
    with get_db() as conn:
        conn.execute('BEGIN')
        try:
            preview = identity_preview(conn, actor_id, payload.target_actor_id)
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
    return {"success": True, "preview": preview}


@app.post("/api/actors/{actor_id}/identity/merge")
def merge_actor_identity(actor_id: int, payload: ActorIdentityMergeModel):
    from app.actor_identity import merge_identity
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            actor = merge_identity(conn, actor_id, payload.target_actor_id, payload.review_revision)
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
    return {"success": True, "actor": actor}


@app.post("/api/actors/{actor_id}/identity/detach")
def detach_actor_identity(actor_id: int, payload: ActorIdentityDetachModel):
    from app.actor_identity import detach_identity
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            actor = detach_identity(conn, actor_id, payload.review_revision)
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
    return {"success": True, "actor": actor}


@app.get("/api/actors")
def list_actors(
    q: Optional[str] = Query(default=None, max_length=100),
    subscribed_only: bool = False,
    segment: Literal["all", "active", "featured", "long_tail", "new", "empty"] = "all",
    sort: Literal["count_desc", "name_asc", "synced_desc"] = "count_desc",
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
    include_aliases: bool = False,
):
    # Source tag counts can overlap. Use MAX only for source activity/sorting;
    # actual local work counts are deduplicated by actor_catalog below.
    cte = """WITH directory AS (
        SELECT a.*, a.video_count AS group_video_count, a.is_featured AS group_featured,
               a.discovered_at AS group_discovered, a.last_synced_at AS group_synced
        FROM actors a
    )""" if include_aliases else """WITH directory AS (
        SELECT a.*, g.group_video_count,g.group_featured,g.group_discovered,g.group_synced
        FROM actors a JOIN (
            SELECT COALESCE(canonical_actor_id,id) root_id,MAX(video_count) group_video_count,
                   MAX(is_featured) group_featured,MAX(discovered_at) group_discovered,
                   CASE WHEN COUNT(last_synced_at)=COUNT(*) THEN MIN(last_synced_at) END group_synced
            FROM actors GROUP BY COALESCE(canonical_actor_id,id)
        ) g ON g.root_id=a.id WHERE a.canonical_actor_id IS NULL
    )"""
    clauses, params = [], []
    if q and q.strip():
        if include_aliases:
            clauses.append('EXISTS (SELECT 1 FROM (SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases) searched_name WHERE searched_name.actor_id=directory.id AND searched_name.name LIKE ?)')
        else:
            clauses.append("EXISTS (SELECT 1 FROM actors matched JOIN (SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases) searched_name ON searched_name.actor_id=matched.id WHERE COALESCE(matched.canonical_actor_id,matched.id)=directory.id AND searched_name.name LIKE ?)")
        params.append(f"%{q.strip()}%")
    if subscribed_only:
        clauses.append('is_subscribed=1')
    segments = {
        'all': None, 'active': 'group_video_count>0',
        'featured': 'group_featured=1 AND group_video_count>0',
        'long_tail': 'group_featured=0 AND group_video_count>0',
        'new': "group_video_count>0 AND datetime(group_discovered)>=datetime('now','-7 days')",
        'empty': 'group_video_count=0',
    }
    base_where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    selected = clauses + ([segments[segment]] if segments[segment] else [])
    where = ' WHERE ' + ' AND '.join(selected) if selected else ''
    order = {'count_desc':'is_subscribed DESC,group_video_count DESC,name ASC',
             'name_asc':'is_subscribed DESC,name ASC',
             'synced_desc':'is_subscribed DESC,group_synced DESC NULLS LAST,id DESC'}[sort]
    with get_db() as conn:
        conn.execute('BEGIN')
        total = conn.execute(cte+' SELECT COUNT(*) FROM directory'+where,params).fetchone()[0]
        facets = {'all':conn.execute(cte+' SELECT COUNT(*) FROM directory'+base_where,params).fetchone()[0]}
        for key, condition in segments.items():
            if key != 'all':
                facet_where = base_where + (' AND ' if base_where else ' WHERE ') + condition
                facets[key] = conn.execute(cte+' SELECT COUNT(*) FROM directory'+facet_where,params).fetchone()[0]
        rows = conn.execute(cte+""" SELECT directory.*,
            CASE WHEN group_video_count=0 THEN 'empty' WHEN group_featured=1 THEN 'featured' ELSE 'long_tail' END tag_segment,
            CASE WHEN group_video_count>0 AND datetime(group_discovered)>=datetime('now','-7 days') THEN 1 ELSE 0 END is_new
            FROM directory"""+where+' ORDER BY '+order+' LIMIT ? OFFSET ?',params+[limit,(page-1)*limit]).fetchall()
        from app.actor_catalog import decorate_actor_catalog
        from app.actor_identity import describe_actor
        actors = decorate_actor_catalog(conn,[dict(row) for row in rows])
        for actor in actors:
            description = describe_actor(conn,actor['id'])
            actor.update({key:description[key] for key in ('canonical_actor_id','aliases','identity_sources','source_count','identity_revision')})
            actor['canonical_name'] = description['name']
    return {'actors':actors,'total':total,'facets':facets,'page':page,'limit':limit}

@app.get("/api/actors/{actor_id}/profile")
def actor_profile(
    actor_id: int = ApiPath(ge=1),
    scope: Literal["pending", "in_emby", "all"] = "pending",
    stage: Literal["all", "missing_magnet", "awaiting_transfer", "transfer_failed", "awaiting_file", "awaiting_mdc", "mdc_failed", "awaiting_emby", "review"] = "all",
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=12, ge=1, le=50),
):
    """One actor's own subscription window, not another co-star's window.

    Counts describe discovered local records. An incomplete source scan does not
    make the pending count a complete inventory of everything on the source.
    """
    with get_db() as conn:
        conn.execute('BEGIN')
        from app.actor_identity import describe_actor, group_video_ids, source_actor_names
        try:
            actor = describe_actor(conn, actor_id)
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
        actor_id = actor['id']
        video_ids_json = json.dumps(group_video_ids(conn,actor_id))
        actor["xchina_aliases"] = json.loads(actor.get("xchina_aliases") or "[]")
        cover = conn.execute("""SELECT v.cover_url FROM videos v
            WHERE v.id IN (SELECT value FROM json_each(?)) AND v.cover_url IS NOT NULL AND v.cover_url != ''
            ORDER BY v.publish_time DESC, v.id DESC LIMIT 1""", (video_ids_json,)).fetchone()
        actor["cover_url"] = cover[0] if cover else ""

        start_date = (actor.get("subscription_start_date") or "").strip()
        if actor["is_subscribed"]:
            date_sql = ("1" if not start_date or start_date == "all" else
                "(v.publish_time IS NULL OR TRIM(v.publish_time) = '' OR DATE(v.publish_time) >= DATE(?))")
            eligible_params = [] if date_sql == "1" else [start_date]
            eligible = f"(COALESCE(v.media_type, 'movie') != 'collection' AND {date_sql})"
        else:
            eligible, eligible_params = "0", []

        cte = f"""WITH scoped AS (
            SELECT v.id, v.code, v.title, v.cover_url, v.publish_time, v.category,
                   v.media_type, v.download_status, v.mdc_status, v.in_emby, v.magnet,
                   CASE WHEN {eligible} THEN 1 ELSE 0 END AS is_expected,
                   CASE WHEN COALESCE(v.download_status, 'pending') NOT IN ('success', 'failed')
                             AND (v.magnet IS NULL OR TRIM(v.magnet) = '') THEN 'missing_magnet'
                        ELSE {_subscription_stage_sql('v')} END AS stage
            FROM videos v
            WHERE v.id IN (SELECT value FROM json_each(?))
        )"""
        args = eligible_params + [video_ids_json]
        summary = conn.execute(cte + """SELECT COUNT(*) AS library_total,
            COALESCE(SUM(is_expected), 0) AS expected_total,
            COALESCE(SUM(CASE WHEN is_expected = 1 AND COALESCE(in_emby, 0) = 1 THEN 1 ELSE 0 END), 0) AS in_emby_total,
            COALESCE(SUM(CASE WHEN is_expected = 1 AND COALESCE(in_emby, 0) = 0 THEN 1 ELSE 0 END), 0) AS pending_total,
            COALESCE(SUM(CASE WHEN is_expected = 1 AND (publish_time IS NULL OR TRIM(publish_time) = '') THEN 1 ELSE 0 END), 0) AS unknown_date_total
            FROM scoped""", args).fetchone()
        stage_rows = conn.execute(cte + """SELECT stage, COUNT(*) AS amount FROM scoped
            WHERE is_expected = 1 AND COALESCE(in_emby, 0) = 0 GROUP BY stage""", args).fetchall()
        filters = []
        if scope != "all":
            filters.append("is_expected = 1")
            filters.append("COALESCE(in_emby, 0) = " + ("0" if scope == "pending" else "1"))
        if scope == "pending" and stage != "all":
            filters.append("stage = ?")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        list_args = args + ([stage] if scope == "pending" and stage != "all" else [])
        total = conn.execute(cte + "SELECT COUNT(*) FROM scoped" + where, list_args).fetchone()[0]
        items = conn.execute(cte + """SELECT id, code, title, cover_url, publish_time, category,
            media_type, download_status, mdc_status, in_emby, magnet, is_expected, stage
            FROM scoped""" + where + " ORDER BY publish_time DESC NULLS LAST, id DESC LIMIT ? OFFSET ?",
            list_args + [limit, (page - 1) * limit]).fetchall()
        job_keys = [f"{kind}:{name}" for source in actor['identity_sources']
                    for name in source_actor_names(conn,source['id'])
                    for kind in ('sync_actor','scan_actor','backfill_actor','reconcile_actor')]
        jobs = conn.execute("""SELECT id, job_type, status, error_message, created_at, finished_at
            FROM background_jobs WHERE dedupe_key IN (SELECT value FROM json_each(?))
            ORDER BY id DESC LIMIT 10""",(json.dumps(job_keys),)).fetchall()
        intake_annotations = _intake_page_annotations(conn, [item['id'] for item in items])
        # Respect this actor's date window, including works shared with another
        # actor whose subscription window is wider.
        own_expected = "COALESCE(media_type,'movie') != 'collection'"
        own_args = []
        if not actor['is_subscribed']:
            own_expected = '0'
        elif start_date and start_date != 'all':
            own_expected += " AND (publish_time IS NULL OR TRIM(publish_time)='' OR DATE(publish_time)>=DATE(?))"
            own_args.append(start_date)
        own_expected += ' AND id IN (SELECT value FROM json_each(?))'
        intake_summary = _intake_summary(conn, own_expected, [*own_args, video_ids_json])
    summary = dict(summary)
    summary.update(workbench_pending_total=intake_summary['pending'],
                   workbench_attention_total=intake_summary['attention'],
                   workbench_in_emby_pending_total=intake_summary['in_emby_pending'])
    video_items = []
    for item in items:
        video = dict(item)
        video.update(intake_annotations.get(video['id'], {}))
        video_items.append(video)
    return {
        "actor": actor, "summary": summary,
        "stage_counts": {row["stage"]: row["amount"] for row in stage_rows},
        "videos": video_items, "total": total,
        "scope": scope, "stage": stage, "page": page, "limit": limit,
        "jobs": [dict(job) for job in jobs],
    }


@app.post("/api/actors/{name}/subscribe")
def toggle_subscription(name: str, payload: SubscribeModel):
    sub_val = 1 if payload.subscribed else 0
    start_date_val = None
    if sub_val == 1:
        raw_date = (payload.start_date or "today").strip()
        if raw_date == "today":
            start_date_val = datetime.now().strftime("%Y-%m-%d")
        elif raw_date == "30_days":
            start_date_val = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        elif raw_date == "90_days":
            start_date_val = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        elif raw_date == "all":
            start_date_val = "all"
        else:
            try:
                parsed_date = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="关注起始日期格式应为 YYYY-MM-DD") from exc
            if parsed_date > date.today():
                raise HTTPException(status_code=422, detail="关注起始日期不能晚于今天")
            start_date_val = parsed_date.isoformat()

    from app.actor_identity import resolve_actor, group_members
    backfill_jobs, queued_jobs = [], []
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            root = resolve_actor(conn,name=name)
            sources = group_members(conn,root['id'])
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
        name = root['name']
        conn.execute("UPDATE actors SET is_subscribed=?,subscription_start_date=? WHERE id=? OR canonical_actor_id=?",
                     (sub_val,start_date_val,root['id'],root['id']))
        for source in sources:
            source_name = source['name']
            if sub_val == 1 and payload.backfill_history:
                backfill_jobs.append({**enqueue_background_job(
                    "backfill_actor", {"name":source_name,"transfer_history":True},
                    dedupe_key=f"backfill_actor:{source_name}",conn=conn),"name":source_name})
            if sub_val == 1 and get_setting("sync_on_subscribe", "true").lower() == "true":
                queued_jobs.append({**enqueue_background_job(
                    "sync_actor", {"name":source_name,"max_pages":int(get_setting("max_pages_per_actor","5")),"automatic":True},
                    dedupe_key=f"sync_actor:{source_name}",conn=conn),"name":source_name})
    date_desc = f" (起始范围: {start_date_val})" if start_date_val else ""
    log_event("INFO", f"{'关注' if sub_val else '取消关注'} 演员: {name}{date_desc}", "subscription")
    backfill_job = backfill_jobs[0] if backfill_jobs else None
    queued_job = queued_jobs[0] if queued_jobs else None

    Notifier.send_subscription_changed(
        name, bool(sub_val), start_date_val,
        backfill_queued=bool(backfill_job), sync_queued=bool(queued_job),
    )

    return {
        "success": True,
        "name": name,
        "is_subscribed": sub_val,
        "subscription_start_date": start_date_val,
        "job_id": queued_job["id"] if queued_job else None,
        "backfill_job_id": backfill_job["id"] if backfill_job else None,
        "jobs": queued_jobs, "backfill_jobs": backfill_jobs,
        "source_count": len(sources),
    }

class ActorScanModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_pages: int = Field(default=5, ge=1, le=50)


@app.post("/api/actors/{actor_id}/scan")
def scan_actor(actor_id: int, payload: ActorScanModel):
    """Discover works only; unlike /sync this never requests a CD2 transfer."""
    from app.actor_identity import resolve_actor, group_members
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            root = resolve_actor(conn, actor_id=actor_id)
            sources = group_members(conn, root['id'])
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
        jobs = [{**enqueue_background_job(
            "scan_actor", {"name": source['name'], "max_pages": payload.max_pages},
            dedupe_key=f"scan_actor:{source['name']}", conn=conn,
        ), "name": source['name']} for source in sources]
    return {"success": True, "actor_id": root['id'], "name": root['name'],
            "jobs": jobs, "source_count": len(sources), "auto_push": False,
            "message": "作品扫描已排队；本次扫描不推送 CD2，排队不表示扫描完成"}


@app.post("/api/actors/{name}/sync")
def sync_actor(name: str, max_pages: Optional[int] = Query(default=None, ge=1, le=50)):
    pages = max_pages if max_pages is not None else int(get_setting("max_pages_per_actor", "5"))
    from app.actor_identity import resolve_actor, group_members
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            root = resolve_actor(conn,name=name)
            sources = group_members(conn,root['id'])
        except (ValueError, LookupError) as exc:
            _identity_api_error(exc)
        jobs = [{**enqueue_background_job("sync_actor", {"name":source['name'],"max_pages":pages,"manual":True},
                                      dedupe_key=f"sync_actor:{source['name']}",conn=conn),"name":source['name']} for source in sources]
    return {"success":True,"job_id":jobs[0]['id'],"duplicate":all(job['duplicate'] for job in jobs),
            "jobs":jobs,"source_count":len(sources),
            "message":f"演员 [{root['name']}] 的 {len(sources)} 个来源同步已进入可恢复任务队列"}

@app.post("/api/actors/refresh-all")
def refresh_all_actors():
    job = enqueue_background_job("refresh_all_actors", dedupe_key="refresh_all_actors")
    return {
        "success": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "演员与厂牌目录同步已进入可恢复任务队列",
    }


@app.post("/api/actors/sync-subscribed")
def sync_subscribed_actors():
    job = enqueue_background_job(
        "sync_subscriptions", {"max_pages": int(get_setting("max_pages_per_actor", "5"))}, dedupe_key="sync_subscriptions"
    )
    return {
        "success": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "关注作品同步已进入可恢复任务队列",
    }


@app.post("/api/actors/reconcile-subscribed")
def reconcile_subscribed_actors():
    job = enqueue_background_job("reconcile_subscriptions", dedupe_key="reconcile_subscriptions")
    return {
        "success": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "已关注艺人全量对账已进入可恢复任务队列",
    }

def _actor_video_rows(conn, actor_name: str):
    """Return videos linked to an actor, including legacy primary-field rows."""
    return conn.execute(
        """
        SELECT DISTINCT v.id, v.code, v.download_status
        FROM videos v
        WHERE v.actor_name = ?
           OR EXISTS (
                SELECT 1
                FROM video_actors va
                JOIN actors a ON a.id = va.actor_id
                WHERE va.video_id = v.id AND a.name = ?
           )
        ORDER BY v.id
        """,
        (actor_name, actor_name),
    ).fetchall()


def _video_actor_rows(conn, video_id: int):
    return conn.execute(
        """
        SELECT a.id, a.name, va.is_primary
        FROM video_actors va
        JOIN actors a ON a.id = va.actor_id
        WHERE va.video_id = ?
        ORDER BY va.is_primary DESC, a.name ASC
        """,
        (video_id,),
    ).fetchall()


def _repair_video_primary(conn, video_id: int):
    """Choose one remaining relation as the compatibility actor_name."""
    links = _video_actor_rows(conn, video_id)
    if not links:
        conn.execute("UPDATE videos SET actor_name = NULL WHERE id = ?", (video_id,))
        return []

    chosen = links[0]
    conn.execute("UPDATE video_actors SET is_primary = 0 WHERE video_id = ?", (video_id,))
    conn.execute(
        "UPDATE video_actors SET is_primary = 1 WHERE video_id = ? AND actor_id = ?",
        (video_id, chosen["id"]),
    )
    conn.execute("UPDATE videos SET actor_name = ? WHERE id = ?", (chosen["name"], video_id))
    return [row["name"] for row in links]


def _assert_supplements_preserved(conn, code):
    from app.source_review import assert_can_delete
    try:
        assert_can_delete(conn,code)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@app.delete("/api/actors/{name}")
def delete_actor(name: str):
    """删除艺人并解除关系；共享影片保留，待转存孤立影片才会清理。"""
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        from app.actor_identity import resolve_actor, group_members
        try:
            identity_root = resolve_actor(conn,name=name)
            if len(group_members(conn,identity_root['id'])) > 1:
                raise HTTPException(409,'该演员有关联别名，请先解除对应别名后再清理来源记录')
        except LookupError:
            pass
        actor = conn.execute("SELECT id FROM actors WHERE name = ?", (name,)).fetchone()
        actor_id = actor["id"] if actor else None
        affected = _actor_video_rows(conn, name)
        downloaded_count = sum(1 for row in affected if row["download_status"] == "success")
        deleted_videos = 0

        for row in affected:
            _assert_supplements_preserved(conn,row['code'])
            video_id = row["id"]
            if actor_id is not None:
                conn.execute(
                    "DELETE FROM video_actors WHERE video_id = ? AND actor_id = ?",
                    (video_id, actor_id),
                )
            remaining = _video_actor_rows(conn, video_id)
            if remaining:
                _repair_video_primary(conn, video_id)
            elif row["download_status"] != "success":
                conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))
                deleted_videos += 1
            else:
                # 已落盘的孤立影片继续保留，但不再冒充已属于已删除艺人。
                conn.execute("UPDATE videos SET actor_name = NULL WHERE id = ?", (video_id,))

        if actor_id is not None:
            conn.execute("DELETE FROM actors WHERE id = ?", (actor_id,))
        conn.commit()

    log_event("INFO", f"已删除艺人 [{name}] 及其 {deleted_videos} 部待转存条目 (保留已下载 {downloaded_count} 部)", "subscription")
    return {
        "success": True,
        "message": f"已成功删除艺人「{name}」，清理未转存条目 {deleted_videos} 部" + (f"（已保留落盘 {downloaded_count} 部影片）" if downloaded_count else ""),
        "deleted_videos": deleted_videos,
        "downloaded_retained": downloaded_count,
    }


@app.delete("/api/videos/by-actor/{actor_name}")
def delete_actor_videos_from_library(actor_name: str, only_pending: bool = True):
    """移除艺人与片库的关联；共享影片不误删，默认只删除待转存孤立影片。"""
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        from app.actor_identity import resolve_actor, group_members
        try:
            identity_root = resolve_actor(conn,name=actor_name)
            if len(group_members(conn,identity_root['id'])) > 1:
                raise HTTPException(409,'该演员有关联别名，请先解除对应别名后再清理来源记录')
        except LookupError:
            pass
        actor = conn.execute("SELECT id FROM actors WHERE name = ?", (actor_name,)).fetchone()
        actor_id = actor["id"] if actor else None
        affected = _actor_video_rows(conn, actor_name)
        deleted_count = 0

        for row in affected:
            _assert_supplements_preserved(conn,row['code'])
            video_id = row["id"]
            if actor_id is not None:
                conn.execute(
                    "DELETE FROM video_actors WHERE video_id = ? AND actor_id = ?",
                    (video_id, actor_id),
                )
            remaining = _video_actor_rows(conn, video_id)
            if remaining:
                _repair_video_primary(conn, video_id)
                continue
            if only_pending and row["download_status"] == "success":
                conn.execute("UPDATE videos SET actor_name = NULL WHERE id = ?", (video_id,))
                continue
            conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))
            deleted_count += 1

        remaining = conn.execute(
            """
            SELECT COUNT(*)
            FROM videos v
            WHERE v.actor_name = ?
               OR EXISTS (
                    SELECT 1 FROM video_actors va
                    JOIN actors a ON a.id = va.actor_id
                    WHERE va.video_id = v.id AND a.name = ?
               )
            """,
            (actor_name, actor_name),
        ).fetchone()[0]
        if remaining == 0:
            conn.execute("DELETE FROM actors WHERE name = ? AND is_subscribed = 0", (actor_name,))
        conn.commit()

    action_desc = "待转存作品" if only_pending else "全部作品"
    log_event("INFO", f"从影视片库清理艺人 [{actor_name}] 的{action_desc}共 {deleted_count} 部", "api")
    return {
        "success": True,
        "message": f"已从片库清理「{actor_name}」的{action_desc} {deleted_count} 部" + (f"（已保留 {remaining} 部共享/已落盘影片）" if remaining else ""),
        "deleted_count": deleted_count,
        "remaining_count": remaining,
    }


@app.delete("/api/videos/{code}")
def delete_single_video(code: str):
    """从影视片库中删除指定影片记录；关系会由外键级联清理。"""
    with get_db() as conn:
        v = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        if not v:
            raise HTTPException(status_code=404, detail="影片不存在")
        _assert_supplements_preserved(conn,code)
        conn.execute("DELETE FROM videos WHERE code = ?", (code,))
        conn.commit()

    log_event("INFO", f"已从影视片库移除影片: [{code}] {v['title']}", "api")
    return {"success": True, "message": f"已从片库移除 [{code}] {v['title']}"}

# ----------------- Videos -----------------
@app.get("/api/videos/actors")
def get_video_library_actors():
    """按多对多关系统计片库艺人；共享影片只在总片库里算一部。"""
    with get_db() as conn:
        rows = conn.execute("""WITH links AS (
            SELECT va.video_id,COALESCE(a.canonical_actor_id,a.id) actor_id
            FROM video_actors va JOIN actors a ON a.id=va.actor_id
            UNION SELECT v.id,COALESCE(a.canonical_actor_id,a.id)
            FROM videos v JOIN (SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases) n ON n.name=v.actor_name
            JOIN actors a ON a.id=n.actor_id
        ), followed AS (
            SELECT DISTINCT COALESCE(canonical_actor_id,id) actor_id FROM actors WHERE is_subscribed=1
        )
        SELECT a.name actor_name,COUNT(DISTINCT l.video_id) count,
               CASE WHEN f.actor_id IS NOT NULL THEN 1 ELSE 0 END is_subscribed
        FROM actors a LEFT JOIN links l ON l.actor_id=a.id LEFT JOIN followed f ON f.actor_id=a.id
        WHERE a.canonical_actor_id IS NULL AND (l.video_id IS NOT NULL OR f.actor_id IS NOT NULL)
        GROUP BY a.id ORDER BY CASE WHEN COUNT(l.video_id)=0 THEN 0 ELSE 1 END,
                 is_subscribed DESC,count DESC,a.name ASC""").fetchall()
    return {'actors':[dict(row) for row in rows]}


@app.get("/api/studios")
def list_studios(
    q: Optional[str] = Query(default=None, max_length=100),
    include_empty: bool = False,
    limit: int = Query(default=200, ge=1, le=500),
):
    clauses = []
    params: List[Any] = []
    if q and q.strip():
        clauses.append("s.name LIKE ?")
        params.append(f"%{q.strip()}%")
    if not include_empty:
        clauses.append("EXISTS (SELECT 1 FROM video_studios x WHERE x.studio_id = s.id)")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_db() as conn:
        rows = conn.execute(
            f"""SELECT s.*,
                       COUNT(DISTINCT vs.video_id) AS library_video_count,
                       COUNT(DISTINCT CASE
                           WHEN DATE(v.publish_time) >= DATE('now', '-7 days') THEN v.id
                       END) AS recent_video_count,
                       COUNT(DISTINCT CASE
                           WHEN COALESCE(v.in_emby, 0) = 0 THEN v.id
                       END) AS not_in_emby_count
                FROM studios s
                LEFT JOIN video_studios vs ON vs.studio_id = s.id
                LEFT JOIN videos v ON v.id = vs.video_id
                {where_sql}
                GROUP BY s.id
                ORDER BY library_video_count DESC, s.source_video_count DESC, s.name ASC
                LIMIT ?""",
            params + [limit],
        ).fetchall()
    return {"studios": [dict(row) for row in rows]}

@app.get("/api/videos/recent-subscribed")
def list_recent_subscribed_videos(limit: int = Query(default=3, ge=1, le=10)):
    from app.actor_catalog import recent_subscribed_videos
    with get_db() as conn:
        return {"videos": recent_subscribed_videos(conn, limit)}


class NotificationReadModel(BaseModel):
    ids: List[int] = Field(default_factory=list, max_length=100)
    through_id: Optional[int] = Field(default=None, ge=0)


class NotificationDeleteSingleModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scope: Literal['single']
    id: int = Field(gt=0, le=9223372036854775807, strict=True)


class NotificationDeleteReadModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scope: Literal['read']
    through_id: int = Field(ge=0, le=9223372036854775807, strict=True)


class NotificationDeleteAllModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scope: Literal['all']
    through_id: int = Field(ge=0, le=9223372036854775807, strict=True)


NotificationDeleteModel = Annotated[
    Union[NotificationDeleteSingleModel, NotificationDeleteReadModel, NotificationDeleteAllModel],
    Field(discriminator='scope'),
]


@app.get('/api/notifications')
def list_notifications(
    unread_only: bool = False,
    level: Literal['all', 'info', 'success', 'warning', 'error'] = 'all',
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
):
    from app.notifications import snapshot
    return snapshot(unread_only=unread_only, level=level, page=page, limit=limit)


@app.post('/api/notifications/read')
def read_notifications(payload: NotificationReadModel):
    from app.notifications import mark_read
    if any(value <= 0 for value in payload.ids):
        raise HTTPException(422, '消息编号无效')
    try:
        return mark_read(ids=payload.ids, through_id=payload.through_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post('/api/notifications/delete')
def delete_notifications(payload: NotificationDeleteModel):
    from app.notifications import delete_notifications as delete_messages
    if payload.scope == 'single':
        return delete_messages(scope='single', notification_id=payload.id)
    return delete_messages(scope=payload.scope, through_id=payload.through_id)


@app.get("/api/videos")
def list_videos(
    actor: Optional[str] = Query(default=None, max_length=100),
    studio_id: Optional[int] = None,
    q: Optional[str] = Query(default=None, max_length=150),
    has_magnet: Optional[bool] = None,
    status: Optional[Literal["all", "pending", "success", "failed"]] = None,
    pipeline_status: Literal["all", "subscription_pending", "awaiting_file", "awaiting_mdc", "awaiting_metadata", "metadata_conflict", "collection_review"] = "all",
    subscription_stage: Literal["all", "awaiting_transfer", "transfer_failed", "awaiting_file", "awaiting_mdc", "awaiting_metadata", "metadata_conflict", "mdc_failed", "awaiting_emby", "review"] = "all",
    media_type: Literal["all", "movie", "collection"] = "all",
    emby_status: Literal["all", "in_emby", "not_in_emby"] = "all",
    screenshot_cache: Literal["all", "cached"] = "all",
    resource_attention: Literal['all','supplement','new_links','missing','conflict','redirect'] = 'all',
    sort_by: Literal["publish_time_desc", "publish_time_asc", "created_at_desc", "code_asc", "title_asc"] = "publish_time_desc",
    date_range: Literal["7d", "30d", "90d", "1y", "all"] = "all",
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=30, ge=1, le=100),
):
    offset = (page - 1) * limit
    where_clauses = []
    params = []

    if actor and actor.strip():
        act = actor.strip()
        where_clauses.append('(videos.actor_name=? OR '+_actor_identity_video_sql('videos')+')')
        params.extend([act,act])

    if studio_id is not None:
        where_clauses.append("""EXISTS (
            SELECT 1 FROM video_studios vs
            WHERE vs.video_id = videos.id AND vs.studio_id = ?
        )""")
        params.append(studio_id)

    if q and q.strip():
        where_clauses.append('(videos.title LIKE ? OR videos.code LIKE ? OR videos.actor_name LIKE ? OR '
                             +_actor_identity_video_sql('videos','LIKE ?')+')')
        kw = f"%{q.strip()}%"
        params.extend([kw, kw, kw, kw])

    if has_magnet is True:
        where_clauses.append("videos.magnet IS NOT NULL AND videos.magnet != ''")
    elif has_magnet is False:
        where_clauses.append("(videos.magnet IS NULL OR videos.magnet = '')")

    if status and status.strip() and status != "all":
        where_clauses.append("videos.download_status = ?")
        where_clauses.append("COALESCE(videos.media_type, 'movie') != 'collection'")
        params.append(status.strip())

    if media_type == "collection":
        where_clauses.append("videos.media_type = 'collection'")
    elif media_type == "movie":
        where_clauses.append("COALESCE(videos.media_type, 'movie') != 'collection'")

    if pipeline_status == "subscription_pending" or subscription_stage != "all":
        where_clauses.append("COALESCE(videos.in_emby, 0) = 0")
        where_clauses.append(_subscription_expected_sql("videos"))
        if subscription_stage != "all":
            where_clauses.append(f"({_subscription_stage_sql('videos')}) = ?")
            params.append(subscription_stage)
    elif pipeline_status == "awaiting_file":
        where_clauses.append("videos.download_status = 'success' AND videos.mdc_status = 'pending'")
    elif pipeline_status == "awaiting_mdc":
        where_clauses.append("videos.mdc_status = 'ready_for_mdc'")
    elif pipeline_status == "awaiting_metadata":
        where_clauses.append("videos.mdc_status = 'verification_pending'")
    elif pipeline_status == "metadata_conflict":
        where_clauses.append("videos.mdc_status = 'metadata_conflict'")
    elif pipeline_status == "collection_review":
        where_clauses.append("videos.mdc_status = 'collection_review'")

    if emby_status == "in_emby":
        where_clauses.append("videos.in_emby = 1")
    elif emby_status == "not_in_emby":
        where_clauses.append("(videos.in_emby IS NULL OR videos.in_emby = 0)")

    if date_range and date_range != "all":
        days = 7 if date_range == "7d" else (30 if date_range == "30d" else (90 if date_range == "90d" else 365))
        since_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        where_clauses.append("videos.publish_time >= ?")
        params.append(since_date)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    attention_cte = ''
    attention_conditions = {
        'supplement': 'supplement_pending_count>0 OR supplement_stale_review_count>0',
        'missing': "source_change_pending_count>0 AND source_review_state='missing'",
        'conflict': "source_change_pending_count>0 AND source_review_state='magnet_conflict'",
        'redirect': "source_change_pending_count>0 AND source_review_state IN ('redirect','redirect_conflict')",
        'new_links': 'source_change_pending_count>0 AND source_current_extra_count>0',
    }
    if resource_attention in attention_conditions:
        attention_cte = intake_snapshot_cte()
        where_clauses.append('videos.id IN (SELECT id FROM classified WHERE ' + attention_conditions[resource_attention] + ')')
    where_sql = ('WHERE '+ ' AND '.join(where_clauses)) if where_clauses else ''

    order_map = {
        "publish_time_desc": "publish_time DESC NULLS LAST, id DESC",
        "publish_time_asc": "publish_time ASC NULLS LAST, id ASC",
        "created_at_desc": "id DESC",
        "code_asc": "code ASC",
        "title_asc": "title ASC",
    }
    order_clause = order_map.get(sort_by, "publish_time DESC NULLS LAST, id DESC")

    with get_db() as conn:
        # A worker may finish while decorations are read; render one snapshot.
        conn.execute('BEGIN')
        if attention_cte:
            register_intake_functions(conn)
        if screenshot_cache == "cached":
            where_clauses.append("1 = 0")
            where_sql = "WHERE " + " AND ".join(where_clauses)
        total = conn.execute(attention_cte + f" SELECT COUNT(*) FROM videos {where_sql}", params).fetchone()[0]
        rows = conn.execute(
            attention_cte + f""" SELECT videos.*,
                       (SELECT MAX(t.created_at)
                        FROM download_tasks t
                        WHERE t.video_code = videos.code AND t.status = 'success') AS cd2_submitted_at,
                       (SELECT COUNT(*)
                        FROM collection_candidates cc
                        WHERE cc.video_id = videos.id
                          AND cc.state IN ('pending_review', 'assigned_pending')) AS leftover_candidate_count,
                       (SELECT COUNT(*) FROM video_source_links sl WHERE sl.video_id=videos.id) AS source_resource_count,
                       (SELECT state FROM source_page_checks s WHERE s.video_id=videos.id) AS source_review_state,
                       (SELECT COUNT(*) FROM supplement_batches b JOIN supplement_members m ON m.batch_id=b.id
                        WHERE b.video_id=videos.id) AS supplement_resource_count,
                       (SELECT COUNT(*) FROM supplement_batches b JOIN supplement_members m ON m.batch_id=b.id
                        WHERE b.video_id=videos.id AND b.state='review') AS supplement_pending_count,
                       CASE WHEN {_subscription_expected_sql('videos')} THEN 1 ELSE 0 END AS subscription_expected,
                       {_subscription_stage_sql('videos')} AS subscription_stage
                FROM videos {where_sql}
                ORDER BY {order_clause} LIMIT ? OFFSET ?""",
            params + [limit, offset],
        ).fetchall()
        actor_map: Dict[int, List[str]] = {}
        studio_map: Dict[int, List[Dict[str, Any]]] = {}
        subscribed_actor_map: Dict[int, List[Dict[str, Any]]] = {}
        if rows:
            placeholders = ",".join("?" for _ in rows)
            links = conn.execute(
                f"""SELECT va.video_id, canonical.name
                    FROM video_actors va JOIN actors a ON a.id=va.actor_id
                    JOIN actors canonical ON canonical.id=COALESCE(a.canonical_actor_id,a.id)
                    WHERE va.video_id IN ({placeholders})
                    ORDER BY va.is_primary DESC, canonical.name ASC""",
                [row["id"] for row in rows],
            ).fetchall()
            for link in links:
                names = actor_map.setdefault(link["video_id"], [])
                if link['name'] not in names:
                    names.append(link['name'])
            studio_links = conn.execute(
                f"""SELECT vs.video_id, s.id, s.name, s.slug, vs.is_primary
                    FROM video_studios vs
                    JOIN studios s ON s.id = vs.studio_id
                    WHERE vs.video_id IN ({placeholders})
                    ORDER BY vs.is_primary DESC, s.name ASC""",
                [row["id"] for row in rows],
            ).fetchall()
            for link in studio_links:
                studio_map.setdefault(link["video_id"], []).append({
                    "id": link["id"],
                    "name": link["name"],
                    "slug": link["slug"],
                    "is_primary": bool(link["is_primary"]),
                })
            subscription_links = conn.execute(
                f"""SELECT DISTINCT va.video_id, canonical.name, a.subscription_start_date
                    FROM video_actors va
                    JOIN actors a ON a.id = va.actor_id
                    JOIN actors canonical ON canonical.id=COALESCE(a.canonical_actor_id,a.id)
                    JOIN videos v ON v.id = va.video_id
                    WHERE va.video_id IN ({placeholders})
                      AND a.is_subscribed = 1
                      AND (
                          a.subscription_start_date IS NULL
                          OR TRIM(a.subscription_start_date) = ''
                          OR a.subscription_start_date = 'all'
                          OR v.publish_time IS NULL
                          OR TRIM(v.publish_time) = ''
                          OR DATE(v.publish_time) >= DATE(a.subscription_start_date)
                      )
                    ORDER BY va.is_primary DESC, a.name ASC""",
                [row["id"] for row in rows],
            ).fetchall()
            for link in subscription_links:
                subscribed_actor_map.setdefault(link["video_id"], []).append({
                    "name": link["name"],
                    "start_date": link["subscription_start_date"],
                })

        intake_annotations = _intake_page_annotations(conn, [row['id'] for row in rows])
        primary_names = {r['name']:r['canonical_name'] for r in conn.execute(
            'SELECT n.name,r.name canonical_name FROM (SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases) n JOIN actors a ON a.id=n.actor_id JOIN actors r ON r.id=COALESCE(a.canonical_actor_id,a.id)')}

    video_items = []
    for row in rows:
        item = dict(row)
        item['source_actor_name'] = item.get('actor_name')
        item['actor_name'] = primary_names.get(item.get('actor_name'),item.get('actor_name'))
        names = actor_map.get(item["id"], [])
        if not names and item.get("actor_name"):
            names = [item["actor_name"]]
        item["actor_names"] = names
        item["studios"] = studio_map.get(item["id"], [])
        item["primary_studio"] = (
            item["studios"][0] if item["studios"] else (
                {"id": None, "name": item.get("category") or "", "slug": "", "is_primary": True}
                if item.get("category") else None
            )
        )
        item["subscription_actors"] = subscribed_actor_map.get(item["id"], [])
        item["external_screenshots"] = []
        item.update(intake_annotations.get(item['id'], {}))
        video_items.append(item)

    return {
        "videos": video_items,
        "total": total,
        "page": page,
        "limit": limit,
        "sort_by": sort_by,
        "emby_status": emby_status,
        "pipeline_status": pipeline_status,
        "screenshot_cache": screenshot_cache,
        "resource_attention": resource_attention,
        "media_type": media_type,
        "studio_id": studio_id,
    }

class ResourceReplacementModel(BaseModel):
    magnet: str = Field(min_length=1, max_length=4096)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirmed: bool = False


class SourceResourceIncludedModel(BaseModel):
    included: bool


class SupplementDecisionModel(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    decision: Literal['duplicate','alternative','parts','collection','unrelated','deferred']
    selected_paths: List[str] = Field(default_factory=list,max_length=500)
    note: str = Field(default='',max_length=500)


class SupplementSubmitModel(BaseModel):
    retry_rejected: bool = False
    confirm_source_change: bool = False
    source_revision: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')


class SourceChangeDecisionModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    decision: Literal['keep_primary']
    note: str = Field(default='', max_length=500)


class SupplementFinishModel(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')


class SupplementPublicationFileModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    member_id: int = Field(gt=0, strict=True)
    path: str = Field(min_length=1, max_length=1000)


class SupplementPublicationPrimaryModel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    primary_id: str = Field(pattern=r'^[a-f0-9]{64}$')


class SupplementPublicationPlanModel(SupplementFinishModel):
    model_config = ConfigDict(extra='forbid')
    batch_id: int = Field(gt=0)
    selected: List[Union[SupplementPublicationFileModel, SupplementPublicationPrimaryModel]] = Field(min_length=1, max_length=50)
    kind: Literal['supplement', 'replace', 'merge_parts']
    layout: Literal['single', 'parts']


class SupplementPublicationConfirmModel(SupplementFinishModel):
    confirmed: bool = False


@app.get('/api/videos/{code}/supplement-publications')
def list_supplement_publications(code: str, batch_id: int | None = Query(default=None, gt=0)):
    from app.supplement_publication import listing
    try:
        return JSONResponse(listing(code, batch_id), headers={'Cache-Control': 'no-store'})
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post('/api/videos/{code}/supplement-publications/plan')
def plan_supplement_publication(code: str, payload: SupplementPublicationPlanModel):
    from app.supplement_publication import prepare
    try:
        return prepare(code, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, '暂时无法核验发布文件，请稍后重试') from exc


@app.post('/api/videos/{code}/supplement-publications/{publication_id}/confirm')
def confirm_supplement_publication(code: str, publication_id: str, payload: SupplementPublicationConfirmModel):
    from app.supplement_publication import queue
    try:
        return queue(code, publication_id, payload.revision, payload.confirmed)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post('/api/videos/{code}/supplement-publications/{publication_id}/resume')
def resume_supplement_publication(code: str, publication_id: str, payload: SupplementPublicationConfirmModel):
    from app.supplement_publication import queue
    try:
        return queue(code, publication_id, payload.revision, payload.confirmed, resume=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get('/api/videos/{code}/primary-resource')
def get_primary_resource(code: str):
    """Inspect the original resource without changing its review or library state."""
    from app.primary_resource_preview import snapshot
    try:
        data = snapshot(code)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, '暂时无法核查原资源，请稍后重试') from exc
    return JSONResponse(data, headers={'Cache-Control': 'no-store'})


@app.get('/api/videos/{code}/primary-resource/preview')
def preview_primary_resource(
    code: str,
    candidate_id: str = Query(..., pattern=r'^[a-f0-9]{64}$'),
    revision: str = Query(..., pattern=r'^[a-f0-9]{64}$'),
):
    from app.primary_resource_preview import preview_candidate
    try:
        preview_url = preview_candidate(code, candidate_id, revision)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, '暂时无法生成原资源播放地址，请稍后重试') from exc
    return RedirectResponse(preview_url, status_code=307, headers={
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
    })


@app.get('/api/videos/{code}/source-resources/supplements')
def get_supplement_resources(code: str, batch_id: int | None = Query(default=None, gt=0)):
    from app.supplemental_resources import snapshot
    try:
        return snapshot(code,inspect=True,batch_id=batch_id)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@app.post('/api/videos/{code}/source-resources/supplements')
def submit_supplement_resources(code: str, payload: SupplementSubmitModel = SupplementSubmitModel()):
    from app.source_change_review import assert_source_transfer
    from app.source_resources import source_links
    from app.source_review import check_record
    with get_db() as conn:
        video=conn.execute('SELECT * FROM videos WHERE code=?',(code,)).fetchone()
        if not video:
            raise HTTPException(404,'影片不存在')
        try:
            context=assert_source_transfer(video, check_record(conn,code), source_links(conn,code),
                confirm_source_change=payload.confirm_source_change, source_revision=payload.source_revision)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
    job=enqueue_background_job('push_source_supplements',{'code':code,'retry_rejected':payload.retry_rejected,
        'confirm_source_change':payload.confirm_source_change,'source_revision':context['source_revision']},dedupe_key='push_video:'+code)
    return {'success':True,'queued':True,'job_id':job['id'],'duplicate':job['duplicate'],
            'message':'新增源链已排队补充转存；原影片状态保留，补充资源单独待确认'}


@app.post('/api/videos/{code}/source-resources/source-decision')
def decide_source_change(code: str, payload: SourceChangeDecisionModel):
    from app.source_change_review import keep_primary_source
    try:
        return keep_primary_source(code, source_revision=payload.source_revision, note=payload.note)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.patch('/api/videos/{code}/source-resources/supplements/{member_id}')
def decide_supplement_resource(code: str, member_id: int, payload: SupplementDecisionModel):
    from app.supplemental_resources import decide
    try:
        return decide(code,member_id,**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@app.get('/api/videos/{code}/source-resources/supplements/{member_id}/preview')
def preview_supplement_resource(
    code: str, member_id: int,
    path: str = Query(..., min_length=1, max_length=1000),
    revision: str = Query(..., pattern=r'^[a-f0-9]{64}$'),
    batch_id: int | None = Query(default=None, gt=0),
):
    from app.supplemental_resources import preview_candidate
    try:
        if path.startswith(('/', '\\')):
            raise ValueError('候选路径必须位于当前补充资源暂存目录内')
        candidate_path = CD2Client._normalize_candidate_path(path)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        preview_url = preview_candidate(code, member_id, path=candidate_path, revision=revision, batch_id=batch_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, '暂时无法生成补充资源播放地址，请稍后重试') from exc
    return RedirectResponse(preview_url, status_code=307, headers={
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
    })


@app.post('/api/videos/{code}/source-resources/supplements/finish')
def finish_supplement_resources(code: str, payload: SupplementFinishModel):
    from app.supplemental_resources import finish
    try:
        return finish(code,payload.revision)
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc


@app.get('/api/videos/{code}/source-resources')
def get_source_resources(code: str):
    from app.source_resources import resource_snapshot
    try:
        return resource_snapshot(code)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post('/api/videos/{code}/source-resources/refresh')
def refresh_source_resources(code: str):
    with get_db() as conn:
        if not conn.execute('SELECT 1 FROM videos WHERE code=?', (code,)).fetchone():
            raise HTTPException(404, '影片不存在')
    job = enqueue_background_job('refresh_source_resources', {'code': code}, dedupe_key=f'refresh_source_resources:{code}')
    return {'success': True, 'queued': True, 'job_id': job['id'], 'duplicate': job['duplicate'], 'message': '已排队重新读取源站全部磁链'}


@app.patch('/api/videos/{code}/source-resources/{link_id}')
def set_source_resource_included(code: str, link_id: int, payload: SourceResourceIncludedModel):
    from app.source_resources import set_resource_included
    try:
        return set_resource_included(code, link_id, payload.included)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post('/api/videos/{code}/source-resources/submit')
def submit_source_resources(code: str):
    with get_db() as conn:
        if not conn.execute('SELECT 1 FROM videos WHERE code=?', (code,)).fetchone():
            raise HTTPException(404, '影片不存在')
    job = enqueue_background_job('push_source_resources', {'code': code}, dedupe_key=f'push_video:{code}')
    return {'success': True, 'queued': True, 'job_id': job['id'], 'duplicate': job['duplicate'], 'message': '全部磁链已排队分别转存，已接受的资源将跳过'}


@app.get("/api/videos/{code}/resource-replacement")
def get_resource_replacement(code: str):
    from app.resource_replacement import replacement_context
    return replacement_context(code)


@app.get("/api/videos/{code}/resource-replacement/history")
def get_resource_replacement_history(code: str):
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM video_resource_replacements WHERE video_code=? ORDER BY id DESC LIMIT 20", (code,)).fetchall()
    return {"code": code, "replacements": [{**dict(row), "old_snapshot": json.loads(row['old_snapshot'])} for row in rows]}


@app.post("/api/videos/{code}/resource-replacement")
def replace_video_resource(code: str, payload: ResourceReplacementModel):
    from app.resource_replacement import replace_resource
    result = replace_resource(code, magnet=payload.magnet, revision=payload.revision, confirmed=payload.confirmed)
    log_event("WARNING", f"更换影片资源 [{code}]，排队 #{result['job_id']}；旧文件保留，未删除远端文件", "api")
    return result


@app.patch("/api/videos/{code}/magnet")
def update_video_magnet(code: str, payload: VideoMagnetUpdateModel):
    """Save one link, optionally queuing its exact resource in the same commit."""
    try:
        normalized = CD2Client.normalize_download_link(payload.magnet)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    job = None
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        if not video:
            raise HTTPException(status_code=404, detail="影片不存在")
        from app.source_resources import batch_for, _assert_idle
        if CD2Client.magnet_identity(video["magnet"]) != CD2Client.magnet_identity(normalized):
            try:
                _assert_idle(conn, code, transfers=True)
                from app.supplemental_resources import assert_primary_change_safe
                assert_primary_change_safe(conn, video['id'])
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if batch_for(conn, code):
                raise HTTPException(409, '该影片使用多磁链审核，请从“源站全部磁链”管理资源')
            for publishing_job in conn.execute("SELECT payload FROM background_jobs WHERE status IN ('queued','running') AND job_type IN ('publish_assigned_collection_main','publish_assigned_collection_parts')"):
                payload_json = json.loads(publishing_job['payload'] or '{}')
                if code in (payload_json.get('source_code'), payload_json.get('target_code')):
                    raise HTTPException(409, '还有共享资源发布任务，请完成后再修改磁链')
            protected = conn.execute(
                """SELECT id FROM download_tasks WHERE video_code = ?
                   AND status IN ('pending', 'success', 'running', 'queued', 'superseded') LIMIT 1""", (code,)
            ).fetchone()
            if protected or video["download_status"] == "success":
                raise HTTPException(status_code=409, detail="该影片已有 CD2 接受的任务；请先核查远端文件，不能直接更换磁链")
        else:
            # A renamed ED2K link must not replace the accepted audit pointer.
            normalized = video["magnet"]
        if payload.auto_transfer:
            try:
                _assert_idle(conn, code)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if batch_for(conn, code) or conn.execute(
                "SELECT 1 FROM supplement_batches WHERE video_id=? AND state='review'", (video['id'],)
            ).fetchone():
                raise HTTPException(409, '该影片已有多磁链或补充资源审核，请从资源审核流程继续处理')
            if video['in_emby'] or video['download_status'] == 'success' or (video['mdc_status'] or 'none') not in {'none', 'pending', ''}:
                raise HTTPException(409, '该影片已进入候选审核、刮削或入库流程，请先核查原资源')
            if (video['media_type'] or 'movie') == 'collection':
                raise HTTPException(409, '该条目是合集，请先保存资源链接，再单独选择“归档合集”')
            if conn.execute("""SELECT 1 FROM download_tasks WHERE video_code=?
                AND status IN ('pending','queued','running','success','superseded') LIMIT 1""", (code,)).fetchone():
                raise HTTPException(409, '该影片已有受保护的转存任务，请核查任务或使用“更换资源”')
            active = conn.execute("""SELECT id,status,job_type,payload FROM background_jobs
                WHERE dedupe_key=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1""",
                (f'push_video:{code}',)).fetchone()
            if active:
                try:
                    active_payload = json.loads(active['payload'] or '{}')
                except (ValueError, TypeError):
                    active_payload = {}
                if not isinstance(active_payload, dict):
                    active_payload = {}
                expected = active_payload.get('expected_magnet') or video['magnet']
                if active['job_type'] != 'push_video' or CD2Client.magnet_identity(expected) != CD2Client.magnet_identity(normalized):
                    raise HTTPException(409, '该影片还有其他资源转存任务，请完成后再保存并转存')
                job = {'id': active['id'], 'status': active['status'], 'duplicate': True}
        now = datetime.now().isoformat()
        if normalized != video['magnet'] or (payload.auto_transfer and video['source'] != 'manual'):
            conn.execute(
                "UPDATE videos SET magnet = ?, source = 'manual', updated_at = ? WHERE id = ?",
                (normalized, now, video['id']),
            )
        # Keep the saved pointer represented immediately; discovery history is
        # retained by the same helper used by source-page observations.
        from app.source_resources import sync_source_links
        sync_source_links(conn, video['id'], [normalized])
        if payload.auto_transfer:
            conn.execute("UPDATE videos SET download_status='pending' WHERE id=?", (video['id'],))
        if payload.auto_transfer and job is None:
            # Do not call enqueue_background_job here: its separate connection
            # would split the saved pointer from the queue acknowledgement.
            import sqlite3
            try:
                cursor = conn.execute("""INSERT INTO background_jobs
                    (job_type,payload,status,dedupe_key,attempts,max_attempts,created_at,updated_at)
                    VALUES('push_video',?,'queued',?,0,1,?,?)""",
                    (json.dumps({'code': code, 'expected_magnet': normalized}, ensure_ascii=False),
                     f'push_video:{code}', now, now))
            except sqlite3.Error as exc:
                raise HTTPException(503, '转存排队失败，资源链接未保存，请稍后重试') from exc
            job = {'id': cursor.lastrowid, 'status': 'queued', 'duplicate': False}
    if job:
        log_event('INFO', f"手动保存影片资源链接 [{code}] 并排队转存 #{job['id']}", 'api')
        return {'success': True, 'magnet': normalized, 'queued': True, 'job_id': job['id'],
                'duplicate': job['duplicate'], 'status': job['status'],
                'message': f'[{code}] 资源链接已保存并排队转存；CD2 接受结果待核查'}
    log_event("INFO", f"手动保存影片资源链接 [{code}]（未提交 CD2）", "api")
    return {"success": True, "message": f"[{code}] 资源链接已保存，尚未提交 CD2", "magnet": normalized}


@app.patch("/api/videos/{code}/status")
def update_video_status(code: str, payload: VideoStatusUpdateModel):
    """Apply an explicit, internally consistent pipeline status correction.

    This only corrects CNMuse bookkeeping. It never submits, moves or deletes a
    CloudDrive2 file and it does not rewrite the immutable download-task audit.
    """
    preset = VIDEO_STATUS_PRESETS[payload.pipeline_state]
    note = (payload.note or "").strip()
    if len(note) > 300:
        raise HTTPException(status_code=422, detail="状态修正备注不能超过 300 个字符")

    now = datetime.now().isoformat()
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id, code, download_status, mdc_status, in_emby FROM videos WHERE code = ?",
            (code,),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="影片不存在")
        before = {
            "download_status": existing["download_status"],
            "mdc_status": existing["mdc_status"],
            "in_emby": int(existing["in_emby"] or 0),
        }
        conn.execute(
            """UPDATE videos
               SET download_status = ?, mdc_status = ?, in_emby = ?, updated_at = ?
               WHERE id = ?""",
            (
                preset["download_status"],
                preset["mdc_status"],
                preset["in_emby"],
                now,
                existing["id"],
            ),
        )
        updated = conn.execute("SELECT * FROM videos WHERE id = ?", (existing["id"],)).fetchone()
        conn.commit()

    before_text = f"{before['download_status']}/{before['mdc_status']}/emby={before['in_emby']}"
    after_text = f"{preset['download_status']}/{preset['mdc_status']}/emby={preset['in_emby']}"
    note_text = f"；备注：{note}" if note else ""
    log_event(
        "WARNING",
        f"手动修正影片状态 [{code}]: {before_text} -> {after_text}{note_text}",
        "api",
    )
    return {
        "success": True,
        "message": f"[{code}] 状态已修正",
        "pipeline_state": payload.pipeline_state,
        "video": dict(updated),
    }


@app.post("/api/videos/{code}/mdc-short-code-review")
def save_mdc_short_code_review(code: str, payload: MDCShortCodeReviewModel):
    """Save a safe MDC-NG manual handoff without pretending to submit a task.

    MDC-NG is intentionally operated through its watcher/manual UI in this
    deployment. This endpoint records the parser alias and exact source detail
    page so the operator can create the task without guessing or renaming the
    CNMuse source identity. ``mark_waiting`` is explicit because it only changes
    CNMuse's bookkeeping after the operator has created the MDC-NG task.
    """
    parser_code = _validate_mdc_short_code(payload.parser_code)
    note = (payload.note or "").strip()
    with get_db() as conn:
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        if not video:
            raise HTTPException(status_code=404, detail="影片不存在")
        if video["media_type"] == "collection":
            raise HTTPException(status_code=409, detail="合集不进入短番号单片刮削流程")
        if video["download_status"] != "success":
            raise HTTPException(status_code=409, detail="影片尚未完成 CD2 转存，不能创建 MDC-NG 手动映射")
        if video["in_emby"]:
            raise HTTPException(status_code=409, detail="影片已经入库 Emby，无需重新创建 MDC-NG 映射")
        override_url = _validate_mdc_override_url(payload.override_url, video["detail_url"])
        current_status = str(video["mdc_status"] or "none")
        if current_status == "success" and not payload.mark_waiting:
            raise HTTPException(status_code=409, detail="影片已有 MDC-NG 成功状态，无需重复保存映射")
        next_status = "ready_for_mdc" if payload.mark_waiting else current_status
        now = datetime.now().isoformat()
        conn.execute(
            """UPDATE videos
               SET mdc_parser_code = ?, mdc_override_url = ?, mdc_override_saved_at = ?,
                   mdc_status = ?, updated_at = ?
               WHERE id = ?""",
            (parser_code, override_url, now, next_status, now, video["id"]),
        )
        updated = conn.execute("SELECT * FROM videos WHERE id = ?", (video["id"],)).fetchone()
        conn.commit()

    note_text = f"；备注：{note}" if note else ""
    action_text = "已标记为等待 MDC-NG 回调" if payload.mark_waiting else "未改变刮削状态，等待在 MDC-NG 手动创建任务"
    log_event(
        "WARNING",
        f"保存 MDC-NG 短番号映射 [{code}] -> [{parser_code}]，详情页 {override_url}；{action_text}{note_text}",
        "mdcng",
    )
    handoff_text = (
        f"CNMuse 原番号：{code}\n"
        f"MDC-NG 解析番号：{parser_code}\n"
        f"详情页覆盖：{override_url}\n"
        "注意：不要只用解析番号自动搜索；请在 MDC-NG 手动任务中同时指定详情页。"
    )
    return {
        "success": True,
        "message": f"[{code}] 已保存 MDC-NG 短番号映射；{action_text}",
        "handoff_text": handoff_text,
        "video": dict(updated),
    }


@app.post("/api/videos/{code}/push-download")
def push_video_download(code: str, payload: Optional[PushDownloadModel] = None, dest_folder: Optional[str] = None):
    target_dest = (payload.dest_folder if payload and payload.dest_folder else dest_folder)
    custom_magnet = payload.magnet if payload and payload.magnet else None
    archive_collection = bool(payload and payload.archive_collection)

    with get_db() as conn:
        v = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()

    if not v:
        raise HTTPException(status_code=404, detail="视频不存在")

    from app.source_resources import source_links, submit_resources, batch_for
    with get_db() as conn:
        from app.source_review import assert_source_usable
        if not custom_magnet:
            try:
                assert_source_usable(conn,code)
            except ValueError as exc:
                raise HTTPException(409,str(exc)) from exc
        multiple_links = len(source_links(conn, code)) > 1
        multi_batch = batch_for(conn, code)
        has_supplement_history = conn.execute('SELECT 1 FROM supplement_batches b JOIN supplement_members m ON m.batch_id=b.id WHERE b.video_id=? LIMIT 1',(v['id'],)).fetchone() is not None
    if multiple_links and not custom_magnet and (v['source'] != 'manual' or multi_batch) and (multi_batch or not has_supplement_history):
        try:
            return submit_resources(code, dest_folder=target_dest, retry_failed=True)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    is_collection = (v["media_type"] or "movie") == "collection"
    if is_collection and not archive_collection:
        raise HTTPException(status_code=409, detail="该条目是多文件合集，请使用“归档合集”；合集不会进入 MDC-NG 单片流程")
    if archive_collection and not is_collection:
        raise HTTPException(status_code=400, detail="普通影片不能使用合集归档模式")
    if archive_collection:
        target_dest = target_dest or get_setting(
            "cd2_collection_folder", "/115/麻豆影视合集/{actor}/[{code}] {title}"
        )
        regular_dest = get_setting("cd2_dest_folder", "/115/麻豆影视/{actor}")
        staging_dest = get_setting("cd2_staging_folder", "")
        try:
            # The collection archive must stay on the same CD2 mount while
            # remaining outside both the MDC-NG watch tree and the staging tree.
            CD2Client.validate_staging_template(target_dest, regular_dest)
            CD2Client.validate_staging_template(staging_dest, target_dest)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"合集归档目录不安全: {exc}") from exc

    magnet = custom_magnet or v["magnet"]
    if not magnet:
        raise HTTPException(status_code=400, detail="该作品尚无磁力链接，无法推送")

    if custom_magnet and custom_magnet != v["magnet"]:
        update_video_magnet(code, VideoMagnetUpdateModel(magnet=custom_magnet))
        with get_db() as conn:
            v = conn.execute("SELECT * FROM videos WHERE code=?", (code,)).fetchone()
        magnet = v["magnet"]

    # Local idempotence guard: do not ask CD2 to accept the same magnet twice.
    # Failed tasks remain retryable; pending/success are considered accepted.
    probe_cd2 = CD2Client()
    probe_dest = probe_cd2.format_dest_folder(
        target_dest or probe_cd2.default_dest,
        actor=v["actor_name"] or "", code=v["code"], title=v["title"],
    )
    magnet_identity = CD2Client.magnet_identity(magnet)
    with get_db() as conn:
        if magnet_identity:
            # The old guard was scoped to one video_code. A shared torrent can
            # therefore appear as several different CNMuse records. Block the
            # second submission before CD2 sees it and leave both records for
            # resource/collection review instead of guessing their ownership.
            shared_rows = conn.execute(
                """SELECT video_code, magnet, status, id, dest_folder, staging_folder
                   FROM download_tasks
                   WHERE video_code != ? AND status IN ('pending','success','running','queued','superseded')""",
                (v["code"],),
            ).fetchall()
            for shared in shared_rows:
                if CD2Client.magnet_identity(shared["magnet"] if "magnet" in shared.keys() else "") == magnet_identity:
                    message = f"该磁链已由 [{shared['video_code']}] 提交；未重复推送，请先审核共享资源中的候选文件归属"
                    log_event("INFO", f"跳过共享磁链推送: [{code}] -> [{shared['video_code']}]", "cd2")
                    return JSONResponse(status_code=409, content={
                        "success": False, "duplicate": True, "shared_resource": True,
                        "transfer_outcome": "shared_resource_review", "status": shared["status"],
                        "message": message, "error": message,
                        "dest_folder": shared["dest_folder"] or probe_dest,
                        "task_id": None,
                    })
            shared_videos = conn.execute(
                "SELECT code, magnet FROM videos WHERE code != ? AND magnet IS NOT NULL AND magnet != ''",
                (v["code"],),
            ).fetchall()
            for shared in shared_videos:
                if CD2Client.magnet_identity(shared["magnet"]) == magnet_identity:
                    message = f"该磁链已被 [{shared['code']}] 记录；未重复推送，请先审核是否同片或多合集资源"
                    log_event("INFO", f"拦截跨番号共享磁链: [{code}] -> [{shared['code']}]", "cd2")
                    return JSONResponse(status_code=409, content={
                        "success": False, "duplicate": True, "shared_resource": True,
                        "transfer_outcome": "shared_resource_review", "status": "known_resource",
                        "message": message, "error": message, "dest_folder": probe_dest,
                        "task_id": None,
                    })
        conn.create_function('magnet_key', 1, CD2Client.magnet_identity, deterministic=True)
        duplicate = conn.execute(
            """SELECT id, status, dest_folder, staging_folder, external_task_id, created_at
               FROM download_tasks
               WHERE video_code = ? AND magnet_key(magnet) = ?
                 AND status IN ('pending', 'success', 'running', 'queued', 'superseded')
               ORDER BY id DESC LIMIT 1""",
            (v["code"], magnet_identity),
        ).fetchone()
    if duplicate:
        message = "本地记录显示该影片已提交；如果你已在 CD2 后台删除任务和文件，请到「离线转存」解除本地重复保护"
        log_event("INFO", f"跳过重复 CD2 推送: [{code}] ({duplicate['status']})，本地任务 #{duplicate['id']} 仍保留", "cd2")
        return JSONResponse(status_code=409, content={
            "success": False, "duplicate": True, "is_duplicate": True,
            "transfer_outcome": "local_protected",
            "status": duplicate["status"], "message": message,
            "error": message, "dest_folder": duplicate["dest_folder"] or probe_dest,
            "task_id": duplicate["external_task_id"],
        })

    from datetime import datetime
    now = datetime.now().isoformat()
    # HTTP and automatic subscription transfers share one durable, atomic
    # resource reservation before either caller can contact CD2.
    from app.transfer_intent import reserve_single_transfer
    try:
        intent = reserve_single_transfer(
            dict(v), probe_dest, downloader='cd2_collection' if archive_collection else 'cd2',
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not intent['reserved']:
        return JSONResponse(status_code=409, content=intent['protection_result'])
    reservation_id = intent['task_id']

    cd2 = CD2Client()
    try:
        push_res = cd2.add_offline_task(
            magnet=magnet,
            actor=v["actor_name"] or "",
            code=v["code"],
            title=v["title"],
            dest_folder=target_dest,
            cover_url=v["cover_url"] or "",
            publish_time=v["publish_time"] or "",
            category=v["category"] or "",
            detail_url=v["detail_url"] or "",
            staging_override=v["resource_staging_folder"] or None,
            force_direct=archive_collection,
            inject_nfo=not archive_collection,
        )
    except Exception:
        with get_db() as conn:
            conn.execute(
                "UPDATE download_tasks SET error_message = ?, updated_at = ? WHERE id = ?",
                ("CD2 提交结果未确认；请先核查远端任务及文件，确认后再解除本地重复保护", datetime.now().isoformat(), reservation_id),
            )
            conn.execute("UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'", (code,))
            conn.commit()
        raise

    now = datetime.now().isoformat()
    with get_db() as conn:
        err_val = push_res.get("message") if push_res.get("is_duplicate") else push_res.get("error")
        conn.execute("""
            UPDATE download_tasks
            SET dest_folder = ?, staging_folder = ?, status = ?, error_message = ?,
                external_task_id = ?, updated_at = ?
            WHERE id = ?
        """, (
            push_res.get("dest_folder") or probe_dest, push_res.get("staging_folder") or None,
            push_res.get("status") or "failed", err_val, push_res.get("task_id"), now, reservation_id,
        ))
        if push_res.get("success"):
            if archive_collection:
                conn.execute(
                    "UPDATE videos SET download_status = 'success', mdc_status = 'collection_archived' WHERE code = ?",
                    (code,),
                )
            else:
                record_cd2_submission(conn, code, reset_mdc=not bool(push_res.get("already_present")))
        elif push_res.get("status") == "pending":
            conn.execute("UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'", (code,))
        else:
            conn.execute("UPDATE videos SET download_status = 'failed' WHERE code = ?", (code,))
        conn.commit()

    if push_res.get("success"):
        if archive_collection:
            push_res["collection_archived"] = True
            push_res["message"] = "合集已提交至 CD2 独立归档目录，不会进入 MDC-NG 单片流程"
        Notifier.send_download_accepted(dict(v), push_res)

    return push_res

@app.post("/api/videos/{code}/archive-detected-collection")
def archive_detected_collection(code: str, payload: CollectionReviewArchiveModel):
    """Archive only the exact verified directory shown to the reviewer."""
    return _queue_collection_review(code, CollectionReviewResolveModel(
        action='collection', review_revision=payload.review_revision))


def _collection_review_context(code: str, conn=None):
    if conn is None:
        with get_db() as owned:
            return _collection_review_context(code, owned)
    video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
    task = conn.execute(
        """SELECT id, dest_folder, staging_folder FROM download_tasks
           WHERE video_code = ? AND status = 'success' ORDER BY id DESC LIMIT 1""", (code,),
    ).fetchone()
    from app.source_resources import review_folder
    if task:
        task = {**dict(task), 'staging_folder': review_folder(conn, code, task) or task['staging_folder']}
    if not video:
        raise HTTPException(status_code=404, detail="视频不存在")
    if video["mdc_status"] != "collection_review":
        raise HTTPException(status_code=409, detail="该影片当前不是待确认的多视频任务")
    if not task:
        raise HTTPException(status_code=409, detail="没有可核验的成功转存记录")
    source_folder = str(task["staging_folder"] or task["dest_folder"] or "").strip()
    if not source_folder:
        raise HTTPException(status_code=409, detail="成功转存记录缺少候选目录")
    return video, task, source_folder


@app.get("/api/videos/{code}/collection-review")
def get_collection_review(code: str):
    """Read the last saved review; a GET never probes or changes candidates."""
    from app.source_resources import collection_review_snapshot
    with get_db() as conn:
        conn.execute('BEGIN')
        video, task, source_folder = _collection_review_context(code, conn)
        state = collection_review_snapshot(conn, code)
        saved = conn.execute('SELECT * FROM collection_review_snapshots WHERE video_code=?', (code,)).fetchone()
        if saved and saved['task_id'] == task['id'] and saved['source_revision'] == state['source_revision']:
            snapshot = json.loads(saved['snapshot_json'])
            if snapshot.get('source_folder') == source_folder and snapshot.get('review_revision'):
                decisions = {row['candidate_path']: row for row in list_collection_candidates(conn, code)}
                for item in snapshot.get('candidates', []):
                    row = decisions.get(item['path'])
                    if row:
                        item.update({'candidate_id':row['id'], 'review_state':row['state'], 'part_number':row['part_number']})
                return snapshot
        # Legacy manifests are useful for inspection, but cannot claim a fresh
        # verification. Once a saved generation expires, hide its old paths.
        rows = list_collection_candidates(conn, code) if not saved else []
    candidates = [{"path": row['candidate_path'], "name": row['name'], "size": row['size'],
                   "candidate_id": row['id'], "review_state": row['state'], "part_number": row['part_number']}
                  for row in rows]
    return {"success": True, "code": code, "title": video['title'], "source_folder": source_folder,
            "target_folder": str(task['dest_folder'] or ''), "collection_folder": '',
            "candidate_count": len(candidates), "duplicate_candidates": 0, "candidates": candidates,
            "resources": state['resources'], "source_revision": state['source_revision'],
            "resources_ready": False, "needs_refresh": True,
            "resource_warnings": ['尚未核查当前资源，请刷新候选后继续审核']}


@app.post("/api/videos/{code}/collection-review/refresh")
def refresh_collection_review(code: str):
    """Explicitly inspect CD2 and save an exact candidate review snapshot."""
    from app.resource_replacement import replacement_window
    with replacement_window('后台正在发布资源，请稍后重新核查候选'):
        return _refresh_collection_review(code)


def _refresh_collection_review(code: str):
    from app.source_resources import collection_review_snapshot, inspect_resources, assert_collection_review_queue_compatible
    with get_db() as conn:
        conn.execute('BEGIN')
        video, task, source_folder = _collection_review_context(code, conn)
        try:
            assert_collection_review_queue_compatible(conn, code)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        expected = collection_review_snapshot(conn, code)
    sources = inspect_resources(code)
    result = {'success': True, **sources} if sources else CD2Client().inspect_main_video_candidates(source_folder)
    if not result.get("success"):
        status_code = 409 if result.get("status") in {"waiting", "ambiguous"} else 503
        raise HTTPException(status_code=status_code, detail=result.get("message") or "候选读取失败")
    collection_template = get_setting(
        "cd2_collection_folder", "/115/麻豆影视合集/{actor}/[{code}] {title}"
    )
    collection_folder = CD2Client().format_dest_folder(
        collection_template, actor=video["actor_name"] or "未分类",
        code=video["code"], title=video["title"],
    )
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        current = collection_review_snapshot(conn, code)
        _current_video, current_task, current_folder = _collection_review_context(code, conn)
        try:
            assert_collection_review_queue_compatible(conn, code)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if (current['source_revision'] != expected['source_revision'] or current_task['id'] != task['id']
                or current_folder != source_folder or current_task['dest_folder'] != task['dest_folder']):
            raise HTTPException(409, '资源已变化，请重新核查候选')
        try:
            stored = sync_collection_candidates(conn, code, result.get("candidates") or [], expected_task_id=task['id'])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        by_path = {row["candidate_path"]: row for row in stored}
        candidates = []
        for candidate in result.get("candidates") or []:
            row = by_path.get(candidate.get("path"))
            item = dict(candidate)
            if row:
                item.update({"candidate_id": row["id"], "review_state": row["state"],
                             "part_number": row["part_number"]})
            candidates.append(item)
        snapshot = {
            "success": True, "code": video["code"], "title": video["title"],
            "source_folder": source_folder, "target_folder": str(task["dest_folder"] or ""),
            "collection_folder": collection_folder, "candidate_count": result["candidate_count"],
            "duplicate_candidates": result["duplicate_candidates"], "candidates": candidates,
            "resources_ready": True, "needs_refresh": False, "source_revision": current['source_revision'],
            "review_revision": secrets.token_hex(32),
            **({key: sources[key] for key in ('resources', 'resources_ready', 'resource_warnings', 'source_revision')} if sources else {}),
        }
        conn.execute('''INSERT INTO collection_review_snapshots
            (video_code,task_id,source_revision,snapshot_json,updated_at) VALUES(?,?,?,?,?)
            ON CONFLICT(video_code) DO UPDATE SET task_id=excluded.task_id,
            source_revision=excluded.source_revision,snapshot_json=excluded.snapshot_json,updated_at=excluded.updated_at''',
            (code,task['id'],current['source_revision'],json.dumps(snapshot, ensure_ascii=False),datetime.now().isoformat()))
    return snapshot


def _leftover_source(conn, code, resource_id=0):
    from app.collection_resources import candidate_source
    try:
        return candidate_source(conn, code, resource_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


def _retained_target(conn, source, target_code):
    from app.collection_resources import assert_retained_target
    try:
        assert_retained_target(conn, source, target_code)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/videos/{code}/collection-leftovers")
def get_collection_leftovers(code: str, resource_id: int = 0):
    """Read saved candidates for the selected generation without remote work."""
    with get_db() as conn:
        source = _leftover_source(conn, code, resource_id)
        stored = source.rows(conn, pending_only=True)
    return {'success':True, 'code':code, 'resource_id':resource_id,
            'title':source.video['title'], 'source_folder':str((source.task or {}).get('staging_folder') or '').strip(),
            'candidates':[dict(row) for row in stored], 'pending_count':len(stored), 'warning':''}


@app.post("/api/videos/{code}/collection-leftovers/refresh")
def refresh_collection_leftovers(code: str, resource_id: int = 0):
    """Explicitly rescan and save the selected candidate generation."""
    from app.resource_replacement import replacement_window
    with replacement_window('后台正在处理候选，请稍后核查来源文件'):
        return _refresh_collection_leftovers(code, resource_id)


def _refresh_collection_leftovers(code: str, resource_id: int = 0):
    from app.source_resources import collection_review_snapshot
    with get_db() as conn:
        conn.execute('BEGIN')
        source = _leftover_source(conn, code, resource_id)
        conflict = _leftover_refresh_conflict(conn, code, resource_id)
        if conflict:
            raise HTTPException(409, conflict)
        expected_revision = collection_review_snapshot(conn, code)['source_revision'] if not resource_id else None
        stored = source.rows(conn, pending_only=True)
    source_folder = str((source.task or {}).get('staging_folder') or '').strip()
    warning = '' if source_folder else '来源没有可核验的暂存目录，未读取候选文件'
    scan_completed = False
    scanned_candidate_count = None
    scanned_candidate_paths = None
    if source_folder:
        try:
            live = CD2Client().inspect_main_video_candidates(source_folder)
            if live.get('success'):
                live_candidates = live.get('candidates') or []
                paths = list(dict.fromkeys(CD2Client._normalize_candidate_path(item.get('path') or '')
                                          for item in live_candidates))
                with get_db() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    current = _leftover_source(conn, code, resource_id)
                    conflict = _leftover_refresh_conflict(conn, code, resource_id)
                    if conflict:
                        raise HTTPException(409, conflict)
                    if (current.task != source.task
                            or (not resource_id and collection_review_snapshot(conn, code)['source_revision'] != expected_revision)):
                        raise ValueError('资源已变化，请重新核查候选')
                    source.sync(conn, live_candidates)
                    stored = source.rows(conn, pending_only=True)
                scan_completed = True
                scanned_candidate_count = len(live_candidates)
                scanned_candidate_paths = paths
            else:
                warning = str(live.get('message') or '暂存目录当前无法读取，以下显示最近一次已记录候选')
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except HTTPException:
            raise
        except Exception:
            warning = '暂存目录当前无法读取，以下显示最近一次已记录候选'
    return {'success':True, 'code':code, 'resource_id':resource_id,
            'title':source.video['title'], 'source_folder':source_folder,
            'candidates':[dict(row) for row in stored], 'pending_count':len(stored), 'warning':warning,
            'scan_completed':scan_completed, 'scanned_candidate_count':scanned_candidate_count,
            'scanned_candidate_paths':scanned_candidate_paths}


def _leftover_refresh_conflict(conn, code, resource_id):
    from app.collection_resources import shared_confirmation_conflict
    if not resource_id:
        return shared_confirmation_conflict(conn, code, code)
    # A retained directory is independent of the corrected current resource.
    # Its own queued publication still owns the saved candidate evidence.
    for row in conn.execute("SELECT payload FROM background_jobs WHERE status IN ('queued','running')"):
        try:
            payload = json.loads(row['payload'] or '{}')
        except (TypeError, ValueError):
            return '后台存在无法核验的任务，请先核查任务队列'
        if not isinstance(payload, dict):
            return '后台存在无法核验的任务，请先核查任务队列'
        if payload.get('source_code') == code and payload.get('resource_id') == resource_id:
            return '来源候选已有任务正在处理，请等待完成后重新核查'
    if conn.execute('SELECT 1 FROM mdc_publish_gate WHERE lower(owner_code)=lower(?)', (code,)).fetchone():
        return '来源仍在发布处理中，请等待现有流程完成'
    return ''


@app.post("/api/videos/{code}/collection-leftovers/{candidate_id}/ignore")
def ignore_collection_leftover(code: str, candidate_id: int, resource_id: int = 0):
    """Hide one leftover candidate without deleting the remote file."""
    now = datetime.now().isoformat()
    from app.resource_replacement import replacement_window
    with replacement_window('后台正在处理候选，请稍后保存审核决定'), get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        source = _leftover_source(conn, code, resource_id)
        row = conn.execute(
            f"SELECT id, state FROM {source.table} WHERE id = ? AND {source.scope} AND state IN ('pending_review', 'assigned_pending')",
            (candidate_id, source.key),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="候选不存在")
        conn.execute(
            f"UPDATE {source.table} SET state='ignored', assigned_code=NULL, note=?, updated_at=? WHERE id=?",
            ("用户确认暂不处理；未删除 CD2 文件", now, candidate_id),
        )
    return {"success": True, "message": "已标记暂不处理，CD2 文件仍保留"}


@app.post("/api/videos/{code}/collection-leftovers/assign")
def assign_collection_leftovers(code: str, payload: CollectionCandidateAssignModel, resource_id: int = 0):
    """Save a cross-number grouping decision without moving any CD2 file."""
    target_code = payload.target_code.strip()
    candidate_ids = sorted({int(item) for item in payload.candidate_ids if int(item) > 0})
    if not candidate_ids:
        raise HTTPException(status_code=422, detail="至少选择一个候选")
    placeholders = ",".join("?" for _ in candidate_ids)
    now = datetime.now().isoformat()
    from app.resource_replacement import replacement_window
    with replacement_window('后台正在处理候选，请稍后保存审核决定'), get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        source = _leftover_source(conn, code, resource_id)
        target = conn.execute("SELECT code, title FROM videos WHERE code = ?", (target_code,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail=f"目标番号 [{target_code}] 不存在，请先录入影片记录")
        _retained_target(conn, source, target_code)
        rows = conn.execute(
            f"""SELECT id, candidate_path, state, assigned_code
                FROM {source.table}
                WHERE {source.scope} AND id IN ({placeholders})
                ORDER BY id""",
            [source.key, *candidate_ids],
        ).fetchall()
        if len(rows) != len(candidate_ids):
            raise HTTPException(status_code=409, detail="部分候选已变化，请重新打开审核窗口")
        if any(row["state"] not in {"pending_review", "assigned_pending"} for row in rows):
            raise HTTPException(status_code=409, detail="部分候选已发布或已忽略，未保存分组")
        if any(row["assigned_code"] not in (None, "", target_code) for row in rows):
            raise HTTPException(status_code=409, detail="部分候选已经分配给其他番号，请先撤销原分组")
        conn.execute(
            f"""UPDATE {source.table}
                SET assigned_code = ?, state = 'assigned_pending',
                    note = ?, updated_at = ?
                WHERE {source.scope} AND id IN ({placeholders})""",
            [target_code, f"已分组到 [{target_code}]，等待确认发布；未移动 CD2 文件", now, source.key, *candidate_ids],
        )
        conn.commit()
    log_event("INFO", f"保存共享资源分组: [{code}] -> [{target_code}]，候选 {len(candidate_ids)} 个；未移动文件", "cd2")
    return {
        "success": True,
        "source_code": code,
        "target_code": target_code,
        "candidate_ids": candidate_ids,
        "message": f"已保存 {len(candidate_ids)} 个候选到 [{target_code}]；尚未移动或发布文件",
    }


@app.post("/api/videos/{code}/collection-leftovers/publish-assigned")
def publish_assigned_collection_leftovers(code: str, payload: CollectionCandidatePublishModel, resource_id: int = 0):
    """Queue an explicit shared-resource publication after grouping review."""
    target_code = payload.target_code.strip()
    candidate_ids = sorted({int(item) for item in payload.candidate_ids if int(item) > 0})
    if not candidate_ids:
        raise HTTPException(status_code=422, detail="至少选择一个候选")
    if payload.action == "single" and len(candidate_ids) != 1:
        raise HTTPException(status_code=422, detail="单片发布只能选择一个候选")
    if payload.action == "multipart" and len(candidate_ids) < 2:
        raise HTTPException(status_code=422, detail="分集发布至少选择两个候选")
    placeholders = ",".join("?" for _ in candidate_ids)
    with get_db() as conn:
        source = _leftover_source(conn, code, resource_id)
        target = conn.execute("SELECT code, title, magnet FROM videos WHERE code = ?", (target_code,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail=f"目标番号 [{target_code}] 不存在")
        _retained_target(conn, source, target_code)
        rows = conn.execute(
            f"""SELECT id, candidate_path, state, assigned_code
                FROM {source.table}
                WHERE {source.scope} AND id IN ({placeholders})
                ORDER BY id""",
            [source.key, *candidate_ids],
        ).fetchall()
        if len(rows) != len(candidate_ids):
            raise HTTPException(status_code=409, detail="部分候选已变化，请重新打开审核窗口")
        if any(row["state"] != "assigned_pending" or row["assigned_code"] != target_code for row in rows):
            raise HTTPException(status_code=409, detail="候选尚未全部分配到该目标番号，请先保存分组")
        paths = [row["candidate_path"] for row in rows]
    from app.mdc_publish_gate import release_publish_slot
    release_publish_slot(target_code)
    job_type = "publish_assigned_collection_parts" if payload.action == "multipart" else "publish_assigned_collection_main"
    dedupe_key = f"{job_type}:{code}:{resource_id}:{target_code}:{','.join(str(item) for item in candidate_ids)}"
    job = enqueue_background_job(
        job_type,
        {"source_code": code, "resource_id":resource_id, "target_code": target_code,
         "source_task_id":source.task['id'] if source.task else None,
         "target_magnet":target['magnet'], "candidate_ids": candidate_ids, "candidate_paths": paths},
        dedupe_key=dedupe_key,
    )
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": f"已将 {len(paths)} 个共享候选排入串行发布队列；不会重新提交磁链",
    }


@app.get("/api/videos/{code}/shared-resource")
def get_shared_resource(code: str):
    """Summarize CNMuse records and staged candidates sharing one BTIH."""
    with get_db() as conn:
        conn.execute('BEGIN')
        return _shared_resource_records(conn, code)


def _shared_resource_records(conn, code):
    from app.collection_resources import candidate_source, shared_batch_members
    current = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
    if not current:
        raise HTTPException(status_code=404, detail="视频不存在")
    identity = CD2Client.magnet_identity(current["magnet"] or "")
    if not identity:
        return {"success": True, "shared": False, "code": code, "related_videos": [], "candidates": [],
                "same_title_in_library": []}
    rows = conn.execute(
        """SELECT code, title, actor_name, media_type, download_status, mdc_status, magnet, in_emby
           FROM videos WHERE magnet IS NOT NULL AND magnet != '' ORDER BY code"""
    ).fetchall()
    related = [dict(row) for row in rows if CD2Client.magnet_identity(row["magnet"] or "") == identity]
    # A shared link may be a secondary member of another film's batch.
    # Historical source links alone do not prove physical ownership.
    related_codes_seen = {row['code'] for row in related}
    row_by_code = {row['code']: row for row in rows}
    for row in conn.execute('''SELECT DISTINCT m.video_code FROM video_resource_members m
            JOIN video_source_links l ON l.id=m.link_id
            JOIN download_tasks t ON t.id=m.task_id
            WHERE l.identity=? AND m.included=1 AND t.status='success' AND t.video_code=m.video_code''', (identity,)):
        source_code = row['video_code']
        if source_code in related_codes_seen or source_code not in row_by_code:
            continue
        batch = shared_batch_members(conn, source_code)
        source_identity = CD2Client.magnet_identity(row_by_code[source_code]['magnet'] or '')
        if (batch and not batch['blocked_reason']
                and any(not item['blocked_reason'] and item['identity'] == identity for item in batch['owners'])
                and any(item['included'] and item['link_identity_valid'] and item['identity'] == source_identity for item in batch['owners'])):
            related.append(dict(row_by_code[source_code]))
            related_codes_seen.add(source_code)
    related_codes = [row["code"] for row in related]
    candidate_rows = []
    if related_codes:
        placeholders = ",".join("?" for _ in related_codes)
        candidate_rows = [dict(row) for row in conn.execute(
            f"""SELECT video_code AS source_code, id, candidate_path, name, size,
                       state, part_number, assigned_code, note, last_seen_at
                FROM collection_candidates
                WHERE video_code IN ({placeholders})
                  AND state IN ('pending_review', 'assigned_pending')
                ORDER BY video_code, id""", related_codes
        ).fetchall()]
    # Retain a source entry even before its first candidate scan. Otherwise
    # an unscanned shared directory would become unreachable after detach.
    retained_count = 0
    invalid_retained_count = 0
    for row in conn.execute('SELECT id,video_code,old_magnet,old_snapshot FROM video_resource_replacements ORDER BY id'):
        # A retained generation remains reachable from its originating
        # film after the primary pointer moves to another identity.
        if CD2Client.magnet_identity(row['old_magnet']) != identity and row['video_code'] != code:
            continue
        try:
            source = candidate_source(conn, row['video_code'], row['id'])
        except ValueError:
            invalid_retained_count += 1
            continue
        old = source.video
        related.append({k: old.get(k) for k in ('code','title','actor_name','media_type')}
                       | {'resource_id':row['id'], 'mdc_status':'旧资源已保留', 'has_staging':bool(source.task and source.task['staging_folder'])})
        retained_count += 1
        candidate_rows.extend(dict(c) | {'source_code':row['video_code'], 'resource_id':row['id'], 'retained':True}
                              for c in conn.execute("SELECT * FROM retained_resource_candidates WHERE resource_id=? AND state IN ('pending_review','assigned_pending') ORDER BY id",(row['id'],)))
    for item in related:
        if not item.get('resource_id'):
            task = conn.execute("SELECT staging_folder FROM download_tasks WHERE video_code=? AND status='success' ORDER BY id DESC LIMIT 1",(item['code'],)).fetchone()
            item['has_staging'] = bool(task and task['staging_folder'])

    from app.collection_resources import (shared_confirmation_snapshot,
        shared_confirmation_conflict, shared_candidate_blocked_reason)
    approval_groups = {}
    for candidate in candidate_rows:
        group = (candidate['source_code'], candidate.get('resource_id') or 0)
        if group not in approval_groups:
            try:
                approval = shared_confirmation_snapshot(conn, *group, code)
                reason = approval['blocked_reason'] or shared_confirmation_conflict(conn, group[0], code)
                approval_groups[group] = (approval['review_revision'], reason, approval['candidate_reasons'])
            except ValueError:
                revision = hashlib.sha256(json.dumps([*group, code], ensure_ascii=False).encode()).hexdigest()
                approval_groups[group] = (revision, '来源资源已变化，请重新核查共享候选', {})
        revision, reason, candidate_reasons = approval_groups[group]
        reason = reason or candidate_reasons.get(candidate['id'], '') or shared_candidate_blocked_reason(candidate, code)
        candidate.update(review_revision=revision, eligible=not bool(reason), blocked_reason=reason)

    title = str(current['title'] or '').strip()
    actor = str(current['actor_name'] or '').strip()
    actor_roots = {row['name']:row['root_id'] for row in conn.execute(
        'SELECT n.name,COALESCE(a.canonical_actor_id,a.id) root_id FROM (SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases) n JOIN actors a ON a.id=n.actor_id')}
    same_title_in_library = [row['code'] for row in related
        if row['code'] != code and not row.get('resource_id') and row.get('in_emby')
        and current['media_type'] == 'movie' and row.get('media_type') == 'movie'
        and title and actor and str(row.get('title') or '').strip() == title
        and (str(row.get('actor_name') or '').strip() == actor
             or (actor in actor_roots and actor_roots.get(str(row.get('actor_name') or '').strip()) == actor_roots[actor]))
        and CD2Client.magnet_identity(row.get('magnet') or '') == identity]

    return {
        "success": True,
        "shared": len(related) > 1,
        "code": code,
        "magnet_identity_suffix": identity.rsplit(":", 1)[-1][-8:] if identity else "",
        "related_videos": [
            {key: value for key, value in dict(row).items() if key != "magnet"}
            for row in related
        ],
        "candidates": candidate_rows,
        "same_title_in_library": same_title_in_library,
        "warning": f"已跳过 {invalid_retained_count} 条旧资源记录：历史快照缺少可核验的来源或转存信息，请人工核查记录" if invalid_retained_count else "",
        "message": "原来源影片已更换磁链；这份旧资源仍保留，可继续审核候选" if retained_count else ("多个 CNMuse 记录共用同一磁链；以下只展示审核记录，不会自动判断归属" if len(related) > 1 else "未发现其他记录共用该磁链"),
    }


def _group_review(conn, code):
    from app.collection_resources import (shared_confirmation_snapshot, shared_confirmation_conflict,
                                          shared_candidate_blocked_reason)
    records = _shared_resource_records(conn, code)
    from app.intake_projection import GROUP_LINKS_SQL
    register_intake_functions(conn)
    works = {v['code']:v for v in records['related_videos'] if not v.get('resource_id')}
    # Include targets referencing a retained or secondary identity of this row.
    for video in conn.execute(f'''WITH links AS ({GROUP_LINKS_SQL}) SELECT code,title,actor_name,in_emby FROM videos
            WHERE code IN (SELECT other.code FROM links own JOIN links other ON other.identity=own.identity
                          WHERE own.code=? AND own.identity!='') ORDER BY code''', (code,)):
        works.setdefault(video['code'],dict(video))
    targets = list(works.values())
    snapshots = {}
    for row in records['candidates']:
        row['options'] = []
        for target in targets:
            key = (row['source_code'], row.get('resource_id') or 0, target['code'])
            if key not in snapshots:
                try:
                    snapshot = shared_confirmation_snapshot(conn, *key)
                    reason = snapshot['blocked_reason'] or shared_confirmation_conflict(conn, key[0], key[2])
                    snapshots[key] = (snapshot['review_revision'], reason, snapshot['candidate_reasons'])
                except ValueError as exc:
                    snapshots[key] = ('', str(exc), {})
            revision, reason, candidate_reasons = snapshots[key]
            row['options'].append(dict(code=key[2], revision=revision, reason=reason or
                candidate_reasons.get(row['id']) or shared_candidate_blocked_reason(row, key[2])))
    return dict(candidates=records['candidates'], works=targets, warning=records.get('warning',''))


@app.get('/api/videos/{code}/shared-resource/group')
def shared_group_review(code: str):
    with get_db() as conn:
        conn.execute('BEGIN')
        return _group_review(conn, code)


class GroupDecision(BaseModel):
    source_code: str
    resource_id: int = Field(ge=0)
    candidate_id: int = Field(gt=0)
    target_code: str = Field(min_length=1)
    revision: str = Field(pattern='^[a-f0-9]{64}$')


class GroupAssignment(BaseModel):
    request_id: str = Field(pattern='^[a-zA-Z0-9-]{16,80}$')
    decisions: list[GroupDecision] = Field(min_length=1, max_length=500)


@app.post('/api/videos/{code}/shared-resource/group')
def assign_shared_group(code: str, payload: GroupAssignment):
    from app.collection_resources import candidate_source
    from app.resource_replacement import replacement_window
    def response(body):
        status = 200 if body['success'] else (207 if any(r['saved'] for r in body['results']) else 409)
        return JSONResponse(body, status_code=status)
    decisions = payload.decisions
    keys = [(d.source_code,d.resource_id,d.candidate_id) for d in decisions]
    if len(keys) != len(set(keys)):
        raise HTTPException(422, '一个候选只能选择一个归属')
    digest = hashlib.sha256(json.dumps([code,[d.model_dump() for d in decisions]], sort_keys=True).encode()).hexdigest()
    with replacement_window('后台正在处理资源，请刷新后重选'), get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        receipt = conn.execute('SELECT * FROM shared_group_receipts WHERE request_id=?', (payload.request_id,)).fetchone()
        if receipt:
            if receipt['digest'] != digest:
                raise HTTPException(409, '请求编号已用于其它选择，请刷新后重选')
            return response(json.loads(receipt['result']))
        # Validate all decisions against the same pre-write snapshot. Writing one
        # attribution changes the source revision for every sibling candidate.
        review = _group_review(conn, code)
        rows = {(r['source_code'],r.get('resource_id') or 0,r['id']):r for r in review['candidates']}
        results = []
        for key, decision in zip(keys, decisions):
            row = rows.get(key, {})
            option = next((o for o in row.get('options',[]) if o['code']==decision.target_code), None)
            reason = '审核版本已过期，请刷新后重选'
            if option and option['revision']==decision.revision:
                reason = option['reason']
            if not reason:
                source = candidate_source(conn, key[0], key[1])
                conn.execute(f'''UPDATE {source.table} SET assigned_code=?,state='assigned_pending',note=?,updated_at=?
                    WHERE {source.scope} AND id=?''', (decision.target_code,'集中审核已保存归属，等待确认发布',
                    datetime.now().isoformat(),source.key,key[2]))
            results.append(dict(source_code=key[0],resource_id=key[1],candidate_id=key[2],target_code=decision.target_code,
                                saved=not reason, reason=reason))
        body = dict(results=results, success=all(item['saved'] for item in results))
        conn.execute('INSERT INTO shared_group_receipts VALUES(?,?,?)',(payload.request_id,digest,json.dumps(body)))
        return response(body)


@app.post('/api/videos/{code}/shared-resource/confirm')
def confirm_shared_resource(code: str, payload: SharedResourceConfirmModel):
    """Save the selected attribution and queue its exact approval atomically."""
    from app.collection_resources import (shared_confirmation_snapshot,
        shared_confirmation_conflict, shared_candidate_blocked_reason)
    from app.resource_replacement import replacement_window
    source_code = payload.source_code.strip()
    ids = list(payload.candidate_ids)
    if not source_code or len(set(ids)) != len(ids):
        raise HTTPException(422, '来源或候选编号无效，请重新选择候选')
    if payload.action == 'single' and len(ids) != 1:
        raise HTTPException(422, '单片发布只能选择一个候选')
    if payload.action == 'multipart' and len(ids) < 2:
        raise HTTPException(422, '分段发布至少选择两个候选，并确认 CD 顺序')
    request_evidence = {'source_code': source_code, 'resource_id': payload.resource_id,
        'target_code': code, 'review_revision': payload.review_revision,
        'candidate_ids': ids, 'action': payload.action}
    approval_key = hashlib.sha256(json.dumps(request_evidence, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    kind = 'publish_assigned_collection_parts' if payload.action == 'multipart' else 'publish_assigned_collection_main'
    dedupe_key = 'shared_confirm:' + approval_key
    with replacement_window('后台正在处理资源，请稍后重新打开共享审核'), get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            approval = shared_confirmation_snapshot(conn, source_code, payload.resource_id, code)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if approval['blocked_reason']:
            raise HTTPException(409, approval['blocked_reason'])
        by_id = {item['id']: item for item in approval['candidates']}
        if any(item_id not in by_id for item_id in ids):
            raise HTTPException(409, '部分候选已变化，请重新打开共享审核')
        selected = [by_id[item_id] for item_id in ids]
        reason = next(filter(None, (approval['candidate_reasons'].get(item['id'], '')
                      or shared_candidate_blocked_reason(item, code) for item in selected)), '')
        if reason:
            raise HTTPException(409, reason)
        existing = conn.execute("SELECT * FROM background_jobs WHERE dedupe_key=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1", (dedupe_key,)).fetchone()
        conflict = shared_confirmation_conflict(conn, source_code, code,
                                               exclude_job_id=existing['id'] if existing else None)
        if conflict:
            raise HTTPException(409, conflict)
        approved_rows = [{**item, 'state': 'assigned_pending', 'assigned_code': code} for item in selected]
        if existing:
            saved = json.loads(existing['payload'] or '{}')
            if (existing['job_type'] != kind or saved.get('shared_confirmation_request') != request_evidence
                    or saved.get('shared_binding') != approval['binding']
                    or saved.get('approved_shared_candidates') != selected):
                raise HTTPException(409, '已排队审核对应的资源已变化，请核查任务后重新打开共享审核')
            job = {'id': existing['id'], 'duplicate': True}
        else:
            if approval['review_revision'] != payload.review_revision:
                raise HTTPException(409, '共享候选或目标资源已变化，请重新打开共享审核后确认')
            source = approval['source']
            paths = [item['candidate_path'] for item in selected]
            now = datetime.now().isoformat()
            placeholders = ','.join('?' for _ in ids)
            conn.execute(f'''UPDATE {source.table} SET state='assigned_pending',assigned_code=?,note=?,updated_at=?
                WHERE {source.scope} AND id IN ({placeholders})''',
                [code, '已确认共享资源归属并排队发布；尚未移动文件', now, source.key, *ids])
            job_payload = {**approval['binding'], 'target_magnet': approval['target']['magnet'],
                'candidate_ids': ids, 'candidate_paths': paths, 'shared_confirmation_request': request_evidence,
                'shared_binding': approval['binding'], 'approved_shared_candidates': approved_rows}
            job = enqueue_background_job(kind, job_payload, dedupe_key=dedupe_key, conn=conn)
            if job['duplicate']:
                raise HTTPException(409, '已有共享审核决定正在处理，请重新打开审核')
    return {'success': True, 'queued': True, 'job_id': job['id'], 'duplicate': job['duplicate'],
            'source_code': source_code, 'target_code': code, 'candidate_ids': ids,
            'message': f'已确认 {len(ids)} 个共享候选并进入串行发布队列；不会重新提交磁链'}


@app.get("/api/videos/{code}/collection-leftovers/preview")
def preview_collection_leftover(code: str, path: str = Query(..., min_length=1, max_length=1000), resource_id: int = 0):
    """Preview one persisted leftover without reopening the main-video review."""
    try:
        candidate_path = CD2Client._normalize_candidate_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with get_db() as conn:
        source = _leftover_source(conn, code, resource_id)
        task = source.task
        candidate = conn.execute(
            f"""SELECT id FROM {source.table}
               WHERE {source.scope} AND candidate_path = ? AND state IN ('pending_review','assigned_pending')""",
            (source.key, candidate_path),
        ).fetchone()
    if not task or not task["staging_folder"]:
        raise HTTPException(status_code=409, detail="暂存目录不可用")
    if not candidate:
        raise HTTPException(status_code=409, detail="该候选已处理或状态发生变化，请重新打开列表")
    try:
        preview_url = CD2Client().get_file_preview_url(
            f"{str(task['staging_folder']).rstrip('/')}/{candidate_path}"
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return RedirectResponse(preview_url, status_code=307)


@app.get("/api/videos/{code}/collection-review/preview")
def preview_collection_candidate(code: str, path: str = Query(..., min_length=1, max_length=1000),
                                 review_revision: str | None = None):
    """Preview only a candidate from the unchanged manifest the user saw."""
    if not review_revision:
        raise HTTPException(409, '审核快照缺失，请重新核查候选后预览')
    try:
        candidate_path = CD2Client._normalize_candidate_path(path)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    from app.source_resources import collection_review_approval, inspect_resources
    with get_db() as conn:
        conn.execute('BEGIN')
        try:
            approved = collection_review_approval(conn, code, review_revision, paths=[candidate_path])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    binding = approved['binding']
    source_folder = binding['expected_review_source_folder']
    client = CD2Client()
    resources = inspect_resources(code)
    current = {'success': True, **resources} if resources else client.inspect_main_video_candidates(source_folder)
    if not current.get("success"):
        status_code = 409 if current.get("status") in {"waiting", "ambiguous"} else 503
        raise HTTPException(status_code=status_code, detail=current.get("message") or "候选读取失败")
    valid_paths = {item.get("path") for item in current.get("candidates", [])}
    if candidate_path not in valid_paths:
        raise HTTPException(status_code=409, detail="该文件已不在当前候选列表，请重新打开审核窗口")
    with get_db() as conn:
        conn.execute('BEGIN')
        try:
            current_approval = collection_review_approval(conn, code, review_revision, paths=[candidate_path])
            if current_approval['binding'] != binding:
                raise ValueError('审核快照或资源已变化，请重新核查候选')
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    try:
        preview_url = client.get_file_preview_url(f"{source_folder.rstrip('/')}/{candidate_path}")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return RedirectResponse(
        preview_url, status_code=307,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@app.post("/api/videos/{code}/resolve-collection-review")
def resolve_collection_review(code: str, payload: CollectionReviewResolveModel):
    """Queue an approval bound to the exact manifest the user reviewed."""
    return _queue_collection_review(code, payload)


def _queue_collection_review(code: str, payload: CollectionReviewResolveModel):
    candidate_paths = []
    raw_paths = (payload.candidate_paths or []) if payload.action == 'multipart' else ([payload.candidate_path] if payload.action == 'single' else [])
    for raw in raw_paths:
        path = str(raw or '').strip()
        if not path or len(path) > 1000:
            raise HTTPException(422, '候选路径无效，请重新选择视频')
        try:
            path = CD2Client._normalize_candidate_path(path)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if path not in candidate_paths:
            candidate_paths.append(path)
    if payload.action == 'single' and len(candidate_paths) != 1:
        raise HTTPException(422, '请选择一个有效的主视频候选')
    if payload.action == 'multipart' and not 2 <= len(candidate_paths) <= 50:
        raise HTTPException(422, '分集发布须选择 2–50 个视频并确认顺序')
    kind = {'single':'resolve_collection_main_video', 'multipart':'resolve_collection_parts',
            'collection':'archive_detected_collection'}[payload.action]
    from app.resource_replacement import replacement_window
    from app.source_resources import collection_review_approval, assert_collection_review_queue_compatible
    with replacement_window('后台正在处理候选，请稍后提交审核决定'):
        with get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            _video, task, _source_folder = _collection_review_context(code, conn)
            if payload.action != 'collection' and not task['staging_folder']:
                raise HTTPException(409, '该任务缺少独立暂存区，请先移回暂存区再选择主视频')
            try:
                approved = collection_review_approval(conn, code, payload.review_revision,
                    paths=candidate_paths, archive=payload.action == 'collection')
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            job_payload = {'code':code, **approved['binding']}
            if payload.action == 'single':
                job_payload['candidate_path'] = candidate_paths[0]
            elif payload.action == 'multipart':
                job_payload['candidate_paths'] = candidate_paths
            try:
                assert_collection_review_queue_compatible(conn, code, job_type=kind, payload=job_payload)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            job = enqueue_background_job(kind, job_payload, dedupe_key=f'{kind}:{code}', conn=conn)
            if job['duplicate']:
                existing = conn.execute('SELECT payload FROM background_jobs WHERE id=?', (job['id'],)).fetchone()
                if not existing or json.loads(existing['payload']) != job_payload:
                    raise HTTPException(409, '已有另一份审核决定正在排队，请等待完成后重新打开审核')
        from app.mdc_publish_gate import release_publish_slot
        release_publish_slot(code)
    message = {'single':'主视频确认已进入串行发布队列；其他候选会保留在暂存区',
               'multipart':f'{len(candidate_paths)} 个分集已进入串行发布队列，将按 CD1–CD{len(candidate_paths)} 一次性发布',
               'collection':'已进入现有目录合集归档队列，不会重新提交 Magnet'}[payload.action]
    return {'success':True, 'queued':True, 'job_id':job['id'], 'duplicate':job['duplicate'], 'message':message}


class AttributionRefreshModel(BaseModel):
    source_kind: Literal["collection_review", "leftovers", "supplement"]
    source_code: Optional[str] = Field(default=None, max_length=100)
    resource_id: int = Field(default=0, ge=0, le=2**63 - 1)
    batch_id: Optional[int] = Field(default=None, gt=0)


class AttributionIgnoreItemModel(BaseModel):
    source_code: str = Field(min_length=1, max_length=100)
    resource_id: int = Field(default=0, ge=0, le=2**63 - 1)
    candidate_id: int = Field(gt=0, le=2**63 - 1)


class AttributionApplyModel(BaseModel):
    operation: Literal[
        "collection_resolve",
        "shared_confirm",
        "group_assign",
        "leftover_ignore",
        "leftover_assign",
        "supplement_decide",
        "supplement_finish",
        "supplement_publish_plan",
        "supplement_publish_confirm",
        "supplement_publish_resume",
    ]
    role: Optional[Literal["main", "part", "alternative", "assign", "collection", "ignore", "defer"]] = None
    ignore_kind: Literal["duplicate", "unrelated"] = "duplicate"
    review_revision: Optional[str] = None
    source_code: Optional[str] = Field(default=None, max_length=100)
    resource_id: int = Field(default=0, ge=0, le=2**63 - 1)
    target_code: Optional[str] = Field(default=None, max_length=100)
    candidate_path: Optional[str] = Field(default=None, max_length=1000)
    candidate_paths: List[str] = Field(default_factory=list, max_length=500)
    candidate_ids: List[int] = Field(default_factory=list, max_length=200)
    ignore_items: List[AttributionIgnoreItemModel] = Field(default_factory=list, max_length=200)
    request_id: Optional[str] = Field(default=None, max_length=80)
    decisions: List[GroupDecision] = Field(default_factory=list, max_length=500)
    publish_after_assign: bool = False
    member_id: Optional[int] = Field(default=None, gt=0)
    batch_id: Optional[int] = Field(default=None, gt=0)
    publication_id: Optional[str] = Field(default=None, max_length=80)
    kind: Optional[Literal["append", "replace", "merge_parts"]] = None
    layout: Optional[Literal["single", "parts"]] = None
    selected: List[Dict[str, Any]] = Field(default_factory=list, max_length=200)
    confirmed: bool = False
    finish_batch: bool = False
    note: str = Field(default="", max_length=500)


def _read_attribution_workspace(code: str, *, batch_id: int | None = None,
                                supplement_override: dict | None = None,
                                primary_files: dict | None = None,
                                incorporated_files: list | None = None):
    from app.file_attribution import build_attribution_workspace
    from app.supplemental_resources import snapshot as supplement_snapshot_fn
    from app.supplement_publication import _row as publication_row, _active_provenance

    with get_db() as conn:
        conn.execute('BEGIN')
        video = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()
        if not video:
            raise HTTPException(status_code=404, detail="视频不存在")
        video_dict = dict(video)

        collection_data = None
        if video_dict.get("mdc_status") == "collection_review":
            try:
                collection_data = get_collection_review(code)
            except HTTPException:
                collection_data = None

        shared_data = _shared_resource_records(conn, code)
        group_data = _group_review(conn, code) if (shared_data.get("candidates") or shared_data.get("shared")) else None
        sup_batches = [
            dict(row) for row in conn.execute(
                "SELECT id, state, created_at FROM supplement_batches WHERE video_id=? ORDER BY id DESC",
                (video_dict["id"],),
            )
        ]
        pub_plans = [
            publication_row(conn, code, row["id"])
            for row in conn.execute(
                "SELECT id FROM supplement_publications WHERE video_id=? ORDER BY created_at DESC, id DESC",
                (video_dict["id"],),
            )
        ]
        if incorporated_files is None:
            provenance = _active_provenance(conn, video_dict["id"])
            incorporated_files = [
                {"member_id": mid, "path": p}
                for mid, p in sorted({(ref["member_id"], ref["path"]) for refs in provenance.values() for ref in refs})
            ]

    sup_data = supplement_override
    if sup_data is None and (sup_batches or batch_id):
        try:
            sup_data = supplement_snapshot_fn(code, inspect=False, batch_id=batch_id)
        except ValueError:
            sup_data = None

    return build_attribution_workspace(
        video=video_dict,
        collection_review=collection_data,
        shared_records=shared_data,
        group_review=group_data,
        supplement_snapshot=sup_data,
        supplement_batches=sup_batches,
        publication_plans=pub_plans,
        primary_files=primary_files,
        incorporated_files=incorporated_files,
    )


@app.get("/api/videos/{code}/attribution")
def get_video_attribution(code: str, batch_id: int | None = Query(default=None, gt=0)):
    """Pure read-only unified file-attribution workspace snapshot (zero CD2 RPCs)."""
    return _read_attribution_workspace(code, batch_id=batch_id)


@app.post("/api/videos/{code}/attribution/refresh")
def refresh_video_attribution(code: str, payload: AttributionRefreshModel):
    """Explicitly scan CD2 for one attribution source and return the updated workspace."""
    if payload.source_kind == "collection_review":
        refreshed = refresh_collection_review(code)
        workspace = _read_attribution_workspace(code, batch_id=payload.batch_id)
        return {"success": True, "source_kind": "collection_review", "refresh": refreshed, "workspace": workspace}

    if payload.source_kind == "leftovers":
        target_source = (payload.source_code or code).strip()
        refreshed = refresh_collection_leftovers(target_source, resource_id=payload.resource_id)
        workspace = _read_attribution_workspace(code, batch_id=payload.batch_id)
        return {"success": True, "source_kind": "leftovers", "refresh": refreshed, "workspace": workspace}

    if payload.source_kind == "supplement":
        from app.supplement_publication import listing as publication_listing
        try:
            listed = publication_listing(code, batch_id=payload.batch_id)
        except ValueError as exc:
            raise HTTPException(status_code=404 if "不存在" in str(exc) else 409, detail=str(exc)) from exc
        workspace = _read_attribution_workspace(
            code,
            batch_id=payload.batch_id,
            supplement_override=listed.get("supplements"),
            primary_files=listed.get("primary_files"),
            incorporated_files=listed.get("incorporated_files"),
        )
        return {"success": True, "source_kind": "supplement", "refresh": listed, "workspace": workspace}

    raise HTTPException(status_code=422, detail="不支持的刷新来源")


@app.post("/api/videos/{code}/attribution/apply")
def apply_video_attribution(code: str, payload: AttributionApplyModel):
    """Dispatch a unified file-attribution decision through existing guarded flows."""
    from app.file_attribution import batch_ignore_leftovers, map_supplement_role_to_decision

    op = payload.operation
    if op == "collection_resolve":
        role_map = {"main": "single", "part": "multipart", "collection": "collection"}
        action = role_map.get(payload.role or "")
        if not action:
            raise HTTPException(status_code=422, detail="多视频审核仅支持正片、分段或合集归档")
        if not payload.review_revision or len(payload.review_revision) != 64:
            raise HTTPException(status_code=422, detail="缺少有效的审核版本标识，请刷新后重试")
        return _queue_collection_review(
            code,
            CollectionReviewResolveModel(
                review_revision=payload.review_revision,
                action=action,
                candidate_path=payload.candidate_path or (payload.candidate_paths[0] if len(payload.candidate_paths) == 1 else None),
                candidate_paths=payload.candidate_paths if action == "multipart" else None,
            ),
        )

    if op == "shared_confirm":
        role_map = {"main": "single", "part": "multipart"}
        action = role_map.get(payload.role or "")
        if not action:
            raise HTTPException(status_code=422, detail="共享资源确认仅支持正片（单片）或分段")
        if not payload.source_code or not payload.review_revision or not payload.candidate_ids:
            raise HTTPException(status_code=422, detail="缺少来源番号、审核版本或候选文件")
        return confirm_shared_resource(
            code,
            SharedResourceConfirmModel(
                source_code=payload.source_code,
                resource_id=payload.resource_id,
                review_revision=payload.review_revision,
                candidate_ids=payload.candidate_ids,
                action=action,
            ),
        )

    if op == "group_assign":
        if not payload.request_id or not payload.decisions:
            raise HTTPException(status_code=422, detail="缺少请求编号或分配决定")
        return assign_shared_group(code, GroupAssignment(request_id=payload.request_id, decisions=payload.decisions))

    if op == "leftover_ignore":
        items = [item.model_dump() for item in payload.ignore_items]
        if not items and payload.candidate_ids:
            src = (payload.source_code or code).strip()
            items = [
                {"source_code": src, "resource_id": payload.resource_id, "candidate_id": cid}
                for cid in payload.candidate_ids
            ]
        try:
            return batch_ignore_leftovers(items)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    if op == "leftover_assign":
        src = (payload.source_code or code).strip()
        target = (payload.target_code or "").strip()
        if not target or not payload.candidate_ids:
            raise HTTPException(status_code=422, detail="缺少目标番号或候选文件")
        assigned = assign_collection_leftovers(
            src,
            CollectionCandidateAssignModel(candidate_ids=payload.candidate_ids, target_code=target),
            resource_id=payload.resource_id,
        )
        if not payload.publish_after_assign:
            return assigned
        pub_action = "multipart" if payload.role == "part" or len(payload.candidate_ids) > 1 else "single"
        published = publish_assigned_collection_leftovers(
            src,
            CollectionCandidatePublishModel(
                candidate_ids=payload.candidate_ids,
                target_code=target,
                action=pub_action,
            ),
            resource_id=payload.resource_id,
        )
        return {**published, "assigned": assigned}

    if op == "supplement_decide":
        if not payload.member_id or not payload.review_revision or not payload.role:
            raise HTTPException(status_code=422, detail="缺少补充资源编号、版本或角色")
        try:
            decision = map_supplement_role_to_decision(payload.role, ignore_kind=payload.ignore_kind)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result = decide_supplement_resource(
            code,
            payload.member_id,
            SupplementDecisionModel(
                revision=payload.review_revision,
                decision=decision,
                selected_paths=payload.candidate_paths,
                note=payload.note,
            ),
        )
        if payload.finish_batch and result.get("revision"):
            finished = finish_supplement_resources(code, SupplementFinishModel(revision=result["revision"]))
            return {**finished, "decision": result}
        return result

    if op == "supplement_finish":
        if not payload.review_revision:
            raise HTTPException(status_code=422, detail="缺少补充批次版本标识")
        return finish_supplement_resources(code, SupplementFinishModel(revision=payload.review_revision))

    if op == "supplement_publish_plan":
        if not payload.batch_id or not payload.review_revision or not payload.kind or not payload.layout:
            raise HTTPException(status_code=422, detail="缺少补充发布计划参数")
        return plan_supplement_publication(
            code,
            SupplementPublicationPlanModel(
                batch_id=payload.batch_id,
                revision=payload.review_revision,
                kind=payload.kind,
                layout=payload.layout,
                selected=payload.selected,
            ),
        )

    if op == "supplement_publish_confirm":
        if not payload.publication_id or not payload.review_revision:
            raise HTTPException(status_code=422, detail="缺少发布计划编号或版本标识")
        return confirm_supplement_publication(
            code,
            payload.publication_id,
            SupplementPublicationConfirmModel(revision=payload.review_revision, confirmed=payload.confirmed),
        )

    if op == "supplement_publish_resume":
        if not payload.publication_id or not payload.review_revision:
            raise HTTPException(status_code=422, detail="缺少发布计划编号或版本标识")
        return resume_supplement_publication(
            code,
            payload.publication_id,
            SupplementPublicationConfirmModel(revision=payload.review_revision, confirmed=payload.confirmed),
        )

    raise HTTPException(status_code=422, detail="不支持的审核操作")


@app.post("/api/videos/{code}/organize")
def organize_video_files(code: str):
    """将单片整理放入可恢复队列，避免请求中断造成半完成状态。"""
    with get_db() as conn:
        v = conn.execute("SELECT * FROM videos WHERE code = ?", (code,)).fetchone()

    if not v:
        raise HTTPException(status_code=404, detail="视频不存在")

    job = enqueue_background_job("organize_video", {"code": code}, dedupe_key=f"organize_video:{code}")
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": f"影片 [{code}] 已进入可恢复整理队列",
    }

@app.post("/api/videos/organize-all")
def organize_all_videos():
    """排队批量核查已提交 CD2 任务的影片。"""
    job = enqueue_background_job("organize_all", dedupe_key="organize_all")
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "批量目录核查与整理已进入可恢复任务队列",
    }


def _validated_video_codes(payload: VideoBatchModel) -> List[str]:
    codes = []
    seen = set()
    for raw in payload.codes:
        code = str(raw or "").strip()
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    if not codes:
        raise HTTPException(status_code=422, detail="至少选择一部影片")
    if len(codes) > 100:
        raise HTTPException(status_code=422, detail="单次最多操作 100 部影片")
    return codes


@app.post("/api/videos/batch-push")
def batch_push_videos(payload: VideoBatchModel):
    codes = _validated_video_codes(payload)
    queued = []
    skipped = []
    with get_db() as conn:
        placeholders = ",".join("?" for _ in codes)
        rows = conn.execute(
            f"SELECT code, magnet, media_type, download_status, mdc_status FROM videos WHERE code IN ({placeholders})",
            codes,
        ).fetchall()
    by_code = {row["code"]: row for row in rows}
    for code in codes:
        row = by_code.get(code)
        reason = None
        if not row:
            reason = "影片不存在"
        elif (row["media_type"] or "movie") == "collection":
            reason = "合集需单独归档"
        elif row["mdc_status"] == "collection_review":
            reason = "多视频待确认"
        elif not row["magnet"]:
            reason = "缺少磁力链接"
        elif row["download_status"] == "success":
            reason = "已提交或仍受本地保护"
        if reason:
            skipped.append({"code": code, "reason": reason})
            continue
        job = enqueue_background_job("push_video", {"code": code}, dedupe_key=f"push_video:{code}")
        queued.append({"code": code, "job_id": job["id"], "duplicate": job["duplicate"]})
    return {
        "success": True,
        "queued_count": len(queued),
        "skipped_count": len(skipped),
        "queued": queued,
        "skipped": skipped,
        "message": f"已排队转存 {len(queued)} 部，跳过 {len(skipped)} 部",
    }


@app.post("/api/videos/batch-organize")
def batch_organize_videos(payload: VideoBatchModel):
    codes = _validated_video_codes(payload)
    queued = []
    skipped = []
    with get_db() as conn:
        placeholders = ",".join("?" for _ in codes)
        rows = conn.execute(
            f"SELECT code, media_type, download_status, mdc_status FROM videos WHERE code IN ({placeholders})",
            codes,
        ).fetchall()
    by_code = {row["code"]: row for row in rows}
    for code in codes:
        row = by_code.get(code)
        reason = None
        if not row:
            reason = "影片不存在"
        elif row["download_status"] != "success":
            reason = "尚未提交 CD2"
        elif (row["media_type"] or "movie") == "collection":
            reason = "合集不进入单片整理"
        elif row["mdc_status"] == "collection_review":
            reason = "多视频待确认"
        if reason:
            skipped.append({"code": code, "reason": reason})
            continue
        job = enqueue_background_job("organize_video", {"code": code}, dedupe_key=f"organize_video:{code}")
        queued.append({"code": code, "job_id": job["id"], "duplicate": job["duplicate"]})
    return {
        "success": True,
        "queued_count": len(queued),
        "skipped_count": len(skipped),
        "queued": queued,
        "skipped": skipped,
        "message": f"已排队整理 {len(queued)} 部，跳过 {len(skipped)} 部",
    }


@app.post("/api/videos/batch-delete")
def batch_delete_videos(payload: VideoBatchModel):
    """Delete only local, non-Emby records that have never completed transfer."""
    codes = _validated_video_codes(payload)
    deleted = []
    skipped = []
    with get_db() as conn:
        for code in codes:
            row = conn.execute(
                "SELECT id, download_status, in_emby FROM videos WHERE code = ?", (code,)
            ).fetchone()
            reason = None
            if not row:
                reason = "影片不存在"
            elif int(row["in_emby"] or 0) == 1:
                reason = "已入库 Emby"
            elif row["download_status"] == "success":
                reason = "已提交 CD2，不能按未转存记录删除"
            else:
                protected = conn.execute(
                    """SELECT 1 FROM download_tasks
                       WHERE video_code = ? AND status IN ('pending', 'queued', 'running', 'success', 'superseded')
                       LIMIT 1""",
                    (code,),
                ).fetchone()
                if protected:
                    reason = "仍有受保护的 CD2 提交记录"
            if not reason:
                try:
                    _assert_supplements_preserved(conn,code)
                except HTTPException as exc:
                    reason=exc.detail
            if reason:
                skipped.append({"code": code, "reason": reason})
                continue
            conn.execute("DELETE FROM videos WHERE code = ?", (code,))
            deleted.append(code)
        conn.commit()
    if deleted:
        log_event("INFO", f"批量删除未转存片库记录: {', '.join(deleted)}；未操作 CD2 文件", "api")
    return {
        "success": True,
        "deleted_count": len(deleted),
        "skipped_count": len(skipped),
        "deleted": deleted,
        "skipped": skipped,
        "message": f"已删除 {len(deleted)} 条未转存本地记录，跳过 {len(skipped)} 条",
    }

# ----------------- Download Tasks -----------------
@app.get("/api/tasks")
def list_tasks(
    status: Optional[Literal["active", "pending", "success", "failed", "skipped", "released", "superseded"]] = None,
    q: Optional[str] = Query(default=None, max_length=100),
    actor: Optional[str] = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
):
    offset = (page - 1) * limit
    where_clauses = []
    params = []
    if status == "active":
        # The UI's "排队中" filter is intentionally a single operational
        # bucket: a task may still be waiting in pending, already queued for
        # the worker, or currently being submitted.
        where_clauses.append("status IN ('pending', 'queued', 'running')")
    elif status:
        where_clauses.append("status = ?")
        params.append(status)
    q_text = q.strip() if isinstance(q, str) else ""
    actor_text = actor.strip() if isinstance(actor, str) else ""
    if q_text:
        query = f"%{q_text}%"
        where_clauses.append("(video_code LIKE ? OR video_title LIKE ? OR actor_name LIKE ? OR dest_folder LIKE ?)")
        params.extend([query, query, query, query])
    if actor_text:
        where_clauses.append("actor_name = ?")
        params.append(actor_text)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM download_tasks {where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM download_tasks {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()

    return {
        "tasks": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "limit": limit,
    }


@app.get("/api/tasks/actors")
def list_task_actors():
    with get_db() as conn:
        rows = conn.execute(
            """SELECT actor_name, COUNT(*) AS task_count
               FROM download_tasks
               WHERE actor_name IS NOT NULL AND TRIM(actor_name) != ''
               GROUP BY actor_name
               ORDER BY actor_name COLLATE NOCASE ASC"""
        ).fetchall()
    return {"actors": [dict(row) for row in rows]}


def _validated_task_ids(payload: TaskBatchModel) -> List[int]:
    ids = sorted({int(task_id) for task_id in payload.ids if int(task_id) > 0})
    if not ids:
        raise HTTPException(status_code=422, detail="至少选择一条任务")
    if len(ids) > 100:
        raise HTTPException(status_code=422, detail="单次最多操作 100 条任务")
    return ids


@app.post("/api/tasks/batch-release")
def release_tasks_batch(payload: TaskBatchModel):
    """Release local CD2 idempotence locks in one explicit, auditable action."""
    ids = _validated_task_ids(payload)
    now = datetime.now().isoformat()
    released_codes = set()
    released_count = 0
    with get_db() as conn:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, video_code, magnet, status FROM download_tasks WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="未找到可操作的任务")
        active_rows = [row for row in rows if row["status"] in ("pending", "queued", "running", "success")]
        if not active_rows:
            raise HTTPException(status_code=409, detail="所选任务没有可解除的 CD2 提交保护")

        groups = {(row["video_code"], row["magnet"]) for row in active_rows}
        for video_code, magnet in groups:
            changed = conn.execute(
                """UPDATE download_tasks
                   SET status = 'released',
                       error_message = ?,
                       updated_at = ?
                   WHERE video_code = ? AND magnet = ?
                     AND status IN ('pending', 'queued', 'running', 'success')""",
                ("用户确认 CD2 任务及文件已删除；已解除本地重复保护，可重新提交", now, video_code, magnet),
            ).rowcount
            released_count += changed
            released_codes.add(video_code)
            remaining = conn.execute(
                """SELECT 1 FROM download_tasks
                   WHERE video_code = ? AND magnet = ?
                     AND status IN ('pending', 'queued', 'running', 'success')
                   LIMIT 1""",
                (video_code, magnet),
            ).fetchone()
            if not remaining:
                conn.execute(
                    "UPDATE videos SET download_status = 'pending' WHERE code = ? AND download_status = 'success'",
                    (video_code,),
                )
        conn.commit()

    log_event("WARNING", f"批量解除 CD2 本地重复保护: {', '.join(sorted(released_codes))}，共 {released_count} 条记录", "cd2")
    return {"success": True, "released_count": released_count, "message": f"已解除 {released_count} 条本地重复保护，可重新提交"}


@app.delete("/api/tasks/batch-delete")
def delete_tasks_batch(payload: TaskBatchModel):
    """Delete local task history only; never deletes remote CD2 tasks or files."""
    ids = _validated_task_ids(payload)
    with get_db() as conn:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, video_code, status FROM download_tasks WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="未找到可删除的任务记录")
        protected = [row for row in rows if row["status"] in ("pending", "queued", "running", "success", "superseded")]
        if protected:
            codes = sorted({row["video_code"] for row in protected})
            raise HTTPException(
                status_code=409,
                detail=f"所选任务包含仍受保护的提交记录（{', '.join(codes)}）；请先确认 CD2 已删除并解除本地保护",
            )
        conn.execute(f"DELETE FROM download_tasks WHERE id IN ({placeholders})", ids)
        deleted = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()

    log_event("INFO", f"批量删除本地转存记录: {deleted} 条；未操作 CD2 远端任务或文件", "cd2")
    return {"success": True, "deleted_count": int(deleted), "message": f"已删除 {deleted} 条本地任务记录（未操作 CD2 文件）"}


@app.post("/api/tasks/{task_id}/release")
def release_task(task_id: int):
    """Release a stale local CD2 idempotence lock after the user verified remote deletion.

    CNMuse deliberately cannot infer that a task/file was deleted manually in the
    CD2 console. This explicit action preserves the audit row while allowing a
    later sync or manual push to submit the magnet again.
    """
    now = datetime.now().isoformat()
    with get_db() as conn:
        task = conn.execute("SELECT * FROM download_tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["status"] not in ("pending", "queued", "running", "success"):
            raise HTTPException(status_code=409, detail="该任务当前没有可解除的 CD2 提交保护")

        changed = conn.execute(
            """UPDATE download_tasks
               SET status = 'released',
                   error_message = ?,
                   updated_at = ?
               WHERE video_code = ? AND magnet = ?
                 AND status IN ('pending', 'queued', 'running', 'success')""",
            ("用户确认 CD2 任务及文件已删除；已解除本地重复保护，可重新提交", now,
             task["video_code"], task["magnet"]),
        ).rowcount
        remaining_active = conn.execute(
            """SELECT 1 FROM download_tasks
               WHERE video_code = ? AND magnet = ?
                 AND status IN ('pending', 'queued', 'running', 'success')
               LIMIT 1""",
            (task["video_code"], task["magnet"]),
        ).fetchone()
        if not remaining_active:
            conn.execute(
                "UPDATE videos SET download_status = 'pending' WHERE code = ? AND download_status = 'success'",
                (task["video_code"],),
            )
        conn.commit()

    log_event(
        "WARNING",
        f"已解除 CD2 本地重复保护: [{task['video_code']}]，影响 {changed} 条本地记录；请确认远端任务和文件确已删除",
        "cd2",
    )
    return {
        "success": True,
        "released_count": changed,
        "message": f"已解除 [{task['video_code']}] 的本地重复保护，可重新提交 CD2",
    }


@app.post("/api/tasks/{task_id}/retry")
def retry_task(task_id: int):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        task_row = conn.execute("SELECT * FROM download_tasks WHERE id = ?", (task_id,)).fetchone()
        task = dict(task_row) if task_row else None
        video_row = conn.execute(
            "SELECT * FROM videos WHERE code = ?", (task["video_code"],)
        ).fetchone() if task else None
        video = dict(video_row) if video_row else None

        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        member = conn.execute('SELECT link_id FROM video_resource_members WHERE video_code=? AND task_id=?', (task['video_code'], task_id)).fetchone()
        if task['status'] == 'superseded' or (not member and video and CD2Client.magnet_identity(task['magnet']) != CD2Client.magnet_identity(video['magnet'])):
            raise HTTPException(409, "影片资源已经更换，不能重试旧资源任务；请从当前影片发起转存")
        if task['status'] in ('pending','queued','running','success'):
            raise HTTPException(409, "该任务仍在排队或已被接受，不能重复提交")
        if member:
            link_id = member['link_id']
        else:
            link_id = None
        # Reserve before leaving SQLite, including retries started outside the
        # worker. Replacement sees pending and must wait for this RPC to finish.
        if not member:
            conn.execute("UPDATE download_tasks SET status='pending',updated_at=? WHERE id=?", (datetime.now().isoformat(),task_id))

    if link_id is not None:
        from app.source_resources import submit_resources
        try:
            return submit_resources(task['video_code'], retry_failed=True, only_link_id=link_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    cd2 = CD2Client()
    stage = (video or {}).get('resource_staging_folder') or task['staging_folder'] or None
    try:
        push_res = cd2.add_offline_task(
            magnet=task["magnet"], actor=task["actor_name"] or "",
            code=task["video_code"] or "", title=task["video_title"] or "",
            dest_folder=task["dest_folder"], staging_override=stage, force_direct=not bool(stage)
        )
    except Exception:
        with get_db() as conn:
            conn.execute("UPDATE download_tasks SET error_message=?,updated_at=? WHERE id=? AND status='pending'",
                         ("CD2 提交结果未确认；请先核查远端任务及文件，本地预留保护保留", datetime.now().isoformat(), task_id))
            conn.execute("UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'", (task['video_code'],))
        raise

    now = datetime.now().isoformat()
    with get_db() as conn:
        conn.execute("""
        UPDATE download_tasks SET
            status = ?,
            error_message = ?,
            external_task_id = ?,
            dest_folder = ?,
            staging_folder = ?,
            updated_at = ?
        WHERE id = ?
        """, (
            push_res.get("status"), push_res.get("error"), push_res.get("task_id"),
            push_res.get("dest_folder") or task.get("dest_folder"),
            push_res.get("staging_folder") or task.get("staging_folder"),
            now, task_id,
        ))
        if push_res.get("success"):
            record_cd2_submission(conn, task["video_code"], reset_mdc=not bool(push_res.get("already_present")))
        elif push_res.get("status") == "pending":
            conn.execute("UPDATE videos SET download_status='pending' WHERE code=? AND COALESCE(download_status,'')!='success'", (task['video_code'],))
        conn.commit()

    if push_res.get("success"):
        notification_video = video or {
            "code": task.get("video_code") or "",
            "title": task.get("video_title") or task.get("video_code") or "未命名作品",
            "actor_name": task.get("actor_name") or "",
            "magnet": task.get("magnet") or "",
        }
        Notifier.send_download_accepted(notification_video, push_res)

    return push_res

# ----------------- Local Account -----------------
@app.get("/api/account")
def get_account_api():
    account = current_control_account()
    return {
        "username": account["username"],
        "credential_source": account["source"],
        "password_min_length": 16,
    }


@app.post("/api/account/credentials")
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
    response = JSONResponse({
        "success": True,
        "message": "登录账号已更新，请使用新账号重新登录",
        "username": current_control_account()["username"],
        "reauthenticate": True,
    })
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return response


# ----------------- Settings & Service Testing -----------------
class TestNetworkModel(BaseModel):
    base_url: Optional[str] = None
    proxy: Optional[str] = None
    direct: bool = False


@app.post("/api/settings/test-network")
def test_network_connection(payload: TestNetworkModel):
    from app.network_proxy import test_source_connection
    current = get_all_settings()
    overrides = {key: getattr(payload, key) for key in ("base_url", "proxy")
                 if key in payload.model_fields_set}
    try:
        normalized = validate_settings_update(
            current, overrides, set(DEFAULT_SETTINGS), SECRET_SETTING_KEYS
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return test_source_connection(normalized["base_url"], normalized["proxy"], direct=payload.direct)



@app.get("/api/settings")
def get_settings_api():
    return get_public_settings()

@app.post("/api/settings")
def update_settings_api(payload: SettingsUpdateModel):
    current = get_all_settings()
    try:
        normalized = validate_settings_update(
            current, payload.settings, set(DEFAULT_SETTINGS), SECRET_SETTING_KEYS
        )
        CD2Client.validate_staging_template(
            normalized.get("cd2_staging_folder", ""), normalized.get("cd2_dest_folder", "")
        )
        # Legacy installs may still carry the old /115 collection default while
        # their active library already uses /115open. Do not block unrelated
        # settings edits; validate the archive path when it is explicitly saved,
        # and always validate it again immediately before an archive submission.
        if "cd2_collection_folder" in payload.settings:
            CD2Client.validate_staging_template(
                normalized.get("cd2_collection_folder", ""),
                normalized.get("cd2_dest_folder", ""),
            )
            CD2Client.validate_staging_template(
                normalized.get("cd2_staging_folder", ""),
                normalized.get("cd2_collection_folder", ""),
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    update_settings(normalized)
    normalized_count = 0
    # A source-domain change should not leave old detail/tag links behind.
    # Covers remain untouched because they are CDN assets, not source pages.
    if normalized.get("base_url") != current.get("base_url"):
        normalized_count = _normalize_stored_source_urls(
            normalized["base_url"],
            ",".join(filter(None, [current.get("base_url", ""), normalized.get("source_url_aliases", "")])),
        )
    start_scheduler()
    return {"success": True, "settings": get_public_settings(), "source_urls_normalized": normalized_count}


def _normalize_stored_source_urls(base_url: str, aliases: str = "") -> int:
    changed = 0
    with get_db() as conn:
        for table, column in (("actors", "tag_url"), ("videos", "detail_url")):
            rows = conn.execute(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ''").fetchall()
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


@app.post("/api/source-urls/normalize")
def normalize_source_urls():
    settings = get_all_settings()
    count = _normalize_stored_source_urls(settings["base_url"], settings.get("source_url_aliases", ""))
    return {"success": True, "normalized": count, "message": f"已规范化 {count} 条历史来源链接"}

@app.post("/api/services/test-cd2")
def test_cd2_service():
    client = CD2Client()
    return client.test_connection()

@app.post("/api/services/test-notification")
def test_notification_legacy():
    return Notifier.send_test_notification()

# ----------------- Logs -----------------
@app.get("/api/logs")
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
        # The horizon and rows must come from one snapshot, even when retention
        # or a log write runs concurrently. These endpoints use the integer PK.
        conn.execute("BEGIN")
        first = conn.execute("SELECT id FROM system_logs ORDER BY id LIMIT 1").fetchone()
        last = conn.execute("SELECT id FROM system_logs ORDER BY id DESC LIMIT 1").fetchone()
        first_id, last_id = (first[0] if first else 0), (last[0] if last else 0)
        reset = after_id is not None and after_id > last_id
        if after_id is not None and not reset:
            clauses.append("id > ?")
            params.append(after_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = conn.execute(f"SELECT * FROM system_logs{where} ORDER BY id DESC LIMIT ?", params + [limit]).fetchall()
    # Keep the array response for existing clients. The global cursor advances
    # even if the newest messages are excluded by a filter.
    response.headers.update({
        "Cache-Control": "no-store",
        "X-Log-First-Id": str(first_id),
        "X-Log-Last-Id": str(last_id),
        "X-Log-Reset": "true" if reset else "false",
    })
    return [dict(r) for r in rows]

@app.delete("/api/logs")
def clear_logs():
    with get_db() as conn:
        conn.execute("DELETE FROM system_logs")
        conn.commit()
    return {"success": True}


# ----------------- Durable Background Jobs -----------------
@app.get("/api/jobs")
def get_jobs(limit: int = Query(default=50, ge=1, le=200)):
    return {"jobs": list_background_jobs(limit), "summary": get_background_job_summary()}


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: int):
    job = get_background_job_status(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="后台任务不存在")
    return job


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: int):
    try:
        result = retry_background_job(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log_event("INFO", f"后台任务 #{job_id} 已由控制台手动重新排队", "jobs")
    return {"success": True, **result}


# ----------------- Image Proxy -----------------
from app.cover_cache import (
    cache_path, variant_cache_path, cover_request_lock, invalidate_cover_variants,
    read_cached_cover, write_cached_cover, prune_cover_cache,
)
from app.image_proxy import fetch_cover_as_jpeg, resize_cover_as_jpeg, validate_cover_url
from app import database as database_module

COVERS_DIR = os.path.join(database_module.DATA_DIR, 'covers')
os.makedirs(COVERS_DIR, exist_ok=True)


class CoverRefreshModel(BaseModel):
    url: str


def _cover_response(content: bytes) -> Response:
    return Response(content=content, media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=86400'})


@app.get('/api/image-proxy')
def image_proxy(
    url: str = Query(min_length=8, max_length=2048),
    size: Literal["original", "avatar", "card"] = "original",
):
    try:
        # Validate even cached requests; an old cache entry must not bypass the allowlist.
        validate_cover_url(url)
        prune_cover_cache(COVERS_DIR)
        changed = False
        # Share cold fetches across all sizes. Locks are per URL and released
        # from the registry after the last reader; unrelated covers proceed.
        with cover_request_lock(COVERS_DIR, url):
            path = variant_cache_path(COVERS_DIR, url, size)
            content = read_cached_cover(path)
            if content is None:
                original_path = cache_path(COVERS_DIR, url)
                original = read_cached_cover(original_path)
                if original is None:
                    original = fetch_cover_as_jpeg(url)
                    write_cached_cover(original_path, original)
                    changed = True
                content = original if size == "original" else resize_cover_as_jpeg(original, size)
                if size != "original":
                    write_cached_cover(path, content)
                    changed = True
        if changed:
            prune_cover_cache(COVERS_DIR, force=True)
        return _cover_response(content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        raise HTTPException(status_code=502, detail="封面来源暂不可用")


@app.post('/api/image-proxy/refresh')
def refresh_cover(payload: CoverRefreshModel):
    """Fetch before replacing: a failed origin never destroys an existing cover."""
    try:
        validate_cover_url(payload.url)
        with cover_request_lock(COVERS_DIR, payload.url):
            content = fetch_cover_as_jpeg(payload.url)
            write_cached_cover(cache_path(COVERS_DIR, payload.url), content)
            # Keep the previous derivatives if fetching/replacing the original fails.
            invalidate_cover_variants(COVERS_DIR, payload.url)
        prune_cover_cache(COVERS_DIR, force=True)
        return {'success': True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        raise HTTPException(status_code=502, detail="封面来源暂不可用；旧缓存已保留")

# ----------------- NFO Generator (参照 mdc-ng 规范) -----------------
@app.get('/api/videos/{code}/nfo')
def get_video_nfo(code: str):
    with get_db() as conn:
        v = conn.execute('SELECT * FROM videos WHERE code = ?', (code,)).fetchone()
    if not v:
        raise HTTPException(status_code=404, detail='视频不存在')

    xml_content = build_movie_nfo(
        title=v["title"],
        code=v["code"],
        actor=v["actor_name"] or "未知演员",
        cover_url=v["cover_url"] or "",
        publish_time=v["publish_time"] or "",
        category=v["category"] or "国产传媒",
    )
    safe_filename = ''.join(ch for ch in code if ch.isalnum() or ch in ('-', '_')) or 'movie'
    return Response(
        content=xml_content,
        media_type='application/xml',
        headers={'Content-Disposition': f'attachment; filename="{safe_filename}.nfo"'},
    )

# ----------------- Emby -----------------
@app.post("/api/emby/test")
def test_emby():
    from app.emby_client import EmbyClient
    client = EmbyClient()
    return client.test_connection()

@app.post("/api/emby/sync")
def sync_emby():
    job = enqueue_background_job("emby_sync", dedupe_key="emby_sync")
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "Emby 全量入库比对已进入任务队列",
    }

@app.get("/api/emby/status")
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
        "total_videos": total_videos
    }

# ----------------- Notifications -----------------
@app.post("/api/settings/test-notification")
def test_notification():
    from app.notifier import Notifier
    return Notifier.send_test_notification()

# ----------------- MDC-NG 刮削器联动与 Webhook -----------------
@app.post("/api/mdcng/test-bridge")
def test_mdcng_bridge():
    return JSONResponse(status_code=410, content={"success": False, "error": "已改为目录监控协作，不再直连或测试 Docker/SSH 桥梁"})

@app.post("/api/videos/{code}/trigger-mdc")
def trigger_mdc_manual(code: str):
    return JSONResponse(status_code=410, content={"success": False, "error": "不能从 CNMuse 确认 MDC-NG 刮削。请在 MDC-NG 中配置目录监控，并以真实回调确认状态"})

class TestMDCModel(BaseModel):
    server_url: Optional[str] = None
    api_key: Optional[str] = None

@app.post("/api/mdcng/test")
def test_mdcng_connection(payload: Optional[TestMDCModel] = None):
    from app.mdc_client import MDCClient
    url = payload.server_url if payload and payload.server_url else None
    key = payload.api_key if payload and payload.api_key else None
    client = MDCClient(server_url=url, api_key=key)
    return client.test_connection()

@app.post("/api/webhook/mdcng")
async def mdcng_webhook_callback(request: Request):
    """Accept authenticated, explicit MDC-NG results for known videos only."""
    query_data = {k: v for k, v in request.query_params.items() if k != "token"}
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Webhook 请求体必须为对象")

    # MDC-NG can keep its built-in JSON body while putting template variables
    # in the URL. Merge both sources and also flatten its optional {"data": ...}
    # envelope so upgrades do not require a custom body template.
    data = dict(body)
    nested = data.get("data")
    if isinstance(nested, dict):
        for key, value in nested.items():
            data.setdefault(key, value)
    for key, value in query_data.items():
        data.setdefault(key, value)
    if not data:
        raise HTTPException(status_code=400, detail="Webhook 需要 JSON 或查询参数")

    from app.mdc_identity import callback_identity
    try:
        normalized, parser_review = callback_identity(data)
    except ValueError as exc:
        log_event("WARNING", "MDC-NG 回调来源番号与结果番号冲突，已拒绝更新与解锁", "mdcng")
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not normalized:
        raise HTTPException(status_code=422, detail="Webhook 缺少可识别的影片番号")

    status = str(data.get("status") or "").lower()
    event = str(data.get("event") or "").lower()
    if status in ("success", "ok", "completed", "finished") or (not status and event in ("success", "scrape_success", "completed", "finished")):
        is_success = True
    elif status in ("failed", "error") or event in ("failed", "error", "scrape_failed"):
        is_success = False
    else:
        raise HTTPException(status_code=422, detail="Webhook 必须明确报告成功或失败")
    # A contradictory failure event must not be interpreted as success.
    if event in ("failed", "error", "scrape_failed"):
        is_success = False

    duplicate = False
    metadata_verification = None
    metadata_evidence = None
    if is_success and get_setting("mdcng_require_metadata_verification", "true").lower() == "true":
        # Only explicit NFO/metadata fields can prove ownership. The callback
        # filename/number alone is deliberately not accepted as proof.
        from app.mdc_verification import verify_callback_evidence
        for key in ("nfo", "nfo_content", "metadata", "movie", "result"):
            candidate = data.get(key)
            if candidate:
                metadata_evidence = candidate
                break
        if metadata_evidence is None:
            # The top-level callback ``code``/``number`` is only the event
            # identity and can be copied from the source filename. It is not
            # proof that MDC-NG wrote the matching NFO. Only explicit NFO-like
            # fields are accepted here; nested metadata/NFO objects are still
            # parsed by verify_callback_evidence.
            direct = {
                key: data.get(key) for key in
                ("num", "sorttitle", "website", "url", "detail_url")
                if data.get(key)
            }
            metadata_evidence = direct or None

    with get_db() as conn:
        from app.mdc_slug_identity import chinese_slug
        if chinese_slug(normalized):
            # Encoded Chinese slugs are exact source identities. Hyphens are
            # semantic, and an ASCII parser alias must never claim this row.
            candidates = conn.execute(
                "SELECT * FROM videos WHERE LOWER(code) = ? ORDER BY id",
                (normalized,),
            ).fetchall()
        else:
            candidates = conn.execute(
                """SELECT * FROM videos
                   WHERE REPLACE(LOWER(code), '-', '') = ?
                      OR REPLACE(LOWER(COALESCE(mdc_parser_code, '')), '-', '') = ?
                   ORDER BY id""",
                (normalized, normalized),
            ).fetchall()
            candidates = [row for row in candidates if not chinese_slug(row["code"])]
        if not candidates:
            raise HTTPException(status_code=404, detail="Webhook 影片未在 CNMuse 片库中找到")
        if len(candidates) > 1:
            explicit_urls = {
                str(data.get(key) or "").strip().rstrip("/")
                for key in ("website", "url", "detail_url", "source_url", "original_url")
                if str(data.get(key) or "").strip()
            }
            url_matches = [
                row for row in candidates
                if any(
                    candidate.rstrip("/") in explicit_urls
                    for candidate in (row["mdc_override_url"], row["detail_url"])
                    if candidate
                )
            ]
            if len(url_matches) == 1:
                candidates = url_matches
            else:
                raise HTTPException(status_code=409, detail="Webhook 短番号映射存在多个候选，缺少唯一详情页")
        v = candidates[0]
        code = v["code"]
        from app.ngi_pipeline import owns_current
        if owns_current(conn, v['id']):
            return {'success': True, 'ignored': True,
                    'message': '当前资源由原生 URL 队列核验，已忽略旧式回调'}
        from app.source_resources import batch_for
        resource_batch = batch_for(conn, code)
        if resource_batch and resource_batch['state'] == 'review':
            return {'success': True, 'ignored': True, 'message': '多磁链资源尚未人工确认发布，已忽略回调'}
        if v['resource_staging_folder'] and v['mdc_status'] in ('none','pending','collection_review'):
            # The replacement has not entered the watch tree. An unsolicited
            # callback for its code cannot prove anything about this generation.
            return {"success": True, "ignored": True, "message": "新资源尚未发布，已忽略旧资源回调"}
        aliases = tuple(alias for alias in (v["mdc_parser_code"],) if alias)
        new_status = "success" if is_success else "failed"
        if is_success and get_setting("mdcng_require_metadata_verification", "true").lower() == "true":
            if metadata_evidence is not None:
                metadata_verification = verify_callback_evidence(code, metadata_evidence, aliases=aliases)
                if metadata_verification.status == "conflict":
                    new_status = "metadata_conflict"
                elif metadata_verification.status != "verified" or all(
                    os.environ.get(key) for key in
                    ("CNMUSE_MDC_TASK_DB", "CNMUSE_MDC_NFO_ROOT", "CNMUSE_MDC_TARGET_PREFIX")
                ):
                    new_status = "verification_pending"
            else:
                new_status = "verification_pending"
        if v["mdc_status"] == new_status or (not is_success and v["mdc_status"] in ("fallback_cleaned", "success")):
            duplicate = True
        elif not (not is_success and v["mdc_status"] == "metadata_conflict"):
            conn.execute("UPDATE videos SET mdc_status = ?, updated_at = ? WHERE id = ?", (new_status, datetime.now().isoformat(), v["id"]))
            conn.commit()

    from app.mdc_publish_gate import release_publish_slot
    release_publish_slot(code)
    if duplicate:
        return {"success": True, "duplicate": True, "message": "此结果已记录，或已有更新的成功状态；未重复处理"}

    log_event("INFO", f"收到 MDC-NG 刮削结果: [{code}] {new_status}", "mdcng")
    if not is_success:
        from app.notifications import record_event
        record_event(f'MDC-NG 处理失败：[{code}]', '已收到失败回调，请核查刮削任务与资源状态。', event_type='mdc_failed', code=code)
    if is_success and new_status == "verification_pending":
        nfo_path = None
        if get_setting("mdcng_nfo_root", "").strip():
            for key in ("nfo_path", "nfo_file", "source_path", "path"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    nfo_path = value.strip()
                    break
        verify_job = enqueue_background_job(
            "verify_mdc_result", {
                "code": code,
                "aliases": list(aliases),
                "evidence": metadata_evidence,
                "nfo_path": nfo_path,
                "callback_at": datetime.now().astimezone().isoformat(),
            },
            dedupe_key=f"verify_mdc:{code}", max_attempts=3,
        )
        return {
            "success": True, "verification_pending": True, "job_id": verify_job["id"],
            "message": f"已收到 MDC-NG 成功回调: [{code}]；正在只读核验落盘 NFO，未标记为刮削完成",
        }
    if is_success and new_status == "metadata_conflict":
        found = ", ".join(metadata_verification.found_codes) if metadata_verification else "未知"
        message = f"[{code}] MDC-NG 成功回调的元数据归属冲突，读取到: {found}"
        log_event("ERROR", message, "mdcng")
        Notifier.send_notification(
            title=f"MDC-NG 元数据冲突: [{code}]", content=message,
            cover_url=v["cover_url"], event_type="mdc_metadata_conflict",
            extra={"code": code, "title": v["title"], "actor": v["actor_name"]},
        )
        return {"success": True, "review_required": True, "message": "已拦截错误元数据，未通知成功或触发 Emby 刷新"}
    if is_success:
        Notifier.send_notification(
            title=f"MDC-NG 刮削完成: [{code}]",
            content=f"• 片名: {v['title']}\n• 状态: 已收到刮削成功回调；Emby 入库仍待单独核对",
            cover_url=v["cover_url"], event_type="mdc_success",
            extra={"code": code, "title": v["title"], "actor": v["actor_name"]},
        )
        emby_job = enqueue_background_job("emby_refresh", dedupe_key="emby_refresh")
        verified = bool(metadata_verification and metadata_verification.status == "verified")
        return {
            "success": True,
            "verified": verified,
            "message": (
                f"已记录并核验 MDC-NG 成功回调: [{code}]; Emby 刷新任务 #{emby_job['id']} 已排队"
                if verified else
                f"已记录 MDC-NG 成功回调: [{code}]; Emby 刷新任务 #{emby_job['id']} 已排队"
            ),
        }

    if parser_review:
        log_event("WARNING", f"[{code}] MDC-NG 返回未解析的文件名番号；已记录失败并释放匹配锁，保留资源等待人工核对，未自动洗版", "mdcng")
        return {"success": True, "review_required": True, "message": f"已记录 MDC-NG 失败回调: [{code}]；请核对番号与详情页，未自动清理资源"}
    if get_setting("mdcng_fallback_clean", "true").lower() != "true":
        return {"success": True, "message": f"已记录 MDC-NG 失败回调: [{code}]"}

    job = enqueue_background_job("mdc_fallback", {"code": code}, dedupe_key=f"mdc_fallback:{code}")
    return {
        "success": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": f"已记录失败回调，洗版兜底任务 #{job['id']} 已排队",
    }


# ----------------- MCP & AI 对话协同 -----------------
@app.get("/api/mcp/info")
def get_mcp_info(request: Request):
    """Metadata, connection guide, and client templates for the desktop MCP adapter."""
    host_header = request.headers.get("host", "127.0.0.1:8000")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    base_url = f"{proto}://{host_header}"
    repo_root = str(pathlib.Path(__file__).resolve().parent.parent)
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

    claude_json = json.dumps({
        "mcpServers": {
            "cnmuse": {
                "command": chosen_python,
                "args": [server_script, "--env-file", target_env]
            }
        }
    }, indent=2, ensure_ascii=False)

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


@app.post("/api/mcp/test")
def test_mcp_service():
    """Verify local files, dependencies, and API accessibility for MCP."""
    repo_root = pathlib.Path(__file__).resolve().parent.parent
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
