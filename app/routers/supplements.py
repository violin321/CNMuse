"""Source resources, supplemental batches, primary resource preview, and supplement publication endpoints."""
from __future__ import annotations

from typing import List, Literal, Union

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from app.database import enqueue_background_job, get_db
from app.media_rules import normalize_candidate_path

router = APIRouter()


class SourceResourceIncludedModel(BaseModel):
    included: bool


class SupplementDecisionModel(BaseModel):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["duplicate", "alternative", "parts", "collection", "unrelated", "deferred"]
    selected_paths: List[str] = Field(default_factory=list, max_length=500)
    note: str = Field(default="", max_length=500)


class SupplementSubmitModel(BaseModel):
    retry_rejected: bool = False
    confirm_source_change: bool = False
    source_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class SourceChangeDecisionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["keep_primary"]
    note: str = Field(default="", max_length=500)


class SupplementFinishModel(BaseModel):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class SupplementPublicationFileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    member_id: int = Field(gt=0, strict=True)
    path: str = Field(min_length=1, max_length=1000)


class SupplementPublicationPrimaryModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    primary_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class SupplementPublicationPlanModel(SupplementFinishModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: int = Field(gt=0)
    selected: List[Union[SupplementPublicationFileModel, SupplementPublicationPrimaryModel]] = Field(
        min_length=1, max_length=50
    )
    kind: Literal["supplement", "replace", "merge_parts"]
    layout: Literal["single", "parts"]


class SupplementPublicationConfirmModel(SupplementFinishModel):
    confirmed: bool = False


@router.get("/api/videos/{code}/supplement-publications")
def list_supplement_publications(code: str, batch_id: int | None = Query(default=None, gt=0)):
    from app.supplement_publication import listing

    try:
        return JSONResponse(listing(code, batch_id), headers={"Cache-Control": "no-store"})
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/videos/{code}/supplement-publications/plan")
def plan_supplement_publication(code: str, payload: SupplementPublicationPlanModel):
    from app.supplement_publication import prepare

    try:
        return prepare(code, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, "暂时无法核验发布文件，请稍后重试") from exc


@router.post("/api/videos/{code}/supplement-publications/{publication_id}/confirm")
def confirm_supplement_publication(code: str, publication_id: str, payload: SupplementPublicationConfirmModel):
    from app.supplement_publication import queue

    try:
        return queue(code, publication_id, payload.revision, payload.confirmed)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/videos/{code}/supplement-publications/{publication_id}/resume")
def resume_supplement_publication(code: str, publication_id: str, payload: SupplementPublicationConfirmModel):
    from app.supplement_publication import queue

    try:
        return queue(code, publication_id, payload.revision, payload.confirmed, resume=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/api/videos/{code}/primary-resource")
def get_primary_resource(code: str):
    """Inspect the original resource without changing its review or library state."""
    from app.primary_resource_preview import snapshot

    try:
        data = snapshot(code)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, "暂时无法核查原资源，请稍后重试") from exc
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/api/videos/{code}/primary-resource/preview")
def preview_primary_resource(
    code: str,
    candidate_id: str = Query(..., pattern=r"^[a-f0-9]{64}$"),
    revision: str = Query(..., pattern=r"^[a-f0-9]{64}$"),
):
    from app.primary_resource_preview import preview_candidate

    try:
        preview_url = preview_candidate(code, candidate_id, revision)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, "暂时无法生成原资源播放地址，请稍后重试") from exc
    return RedirectResponse(
        preview_url,
        status_code=307,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/api/videos/{code}/source-resources/supplements")
def get_supplement_resources(code: str, batch_id: int | None = Query(default=None, gt=0)):
    from app.supplemental_resources import snapshot

    try:
        return snapshot(code, inspect=True, batch_id=batch_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/videos/{code}/source-resources/supplements")
def submit_supplement_resources(code: str, payload: SupplementSubmitModel = SupplementSubmitModel()):
    from app.source_change_review import assert_source_transfer
    from app.source_resources import source_links
    from app.source_review import check_record

    with get_db() as conn:
        video = conn.execute("SELECT * FROM videos WHERE code=?", (code,)).fetchone()
        if not video:
            raise HTTPException(404, "影片不存在")
        try:
            context = assert_source_transfer(
                video,
                check_record(conn, code),
                source_links(conn, code),
                confirm_source_change=payload.confirm_source_change,
                source_revision=payload.source_revision,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    job = enqueue_background_job(
        "push_source_supplements",
        {
            "code": code,
            "retry_rejected": payload.retry_rejected,
            "confirm_source_change": payload.confirm_source_change,
            "source_revision": context["source_revision"],
        },
        dedupe_key="push_video:" + code,
    )
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "新增源链已排队补充转存；原影片状态保留，补充资源单独待确认",
    }


@router.post("/api/videos/{code}/source-resources/source-decision")
def decide_source_change(code: str, payload: SourceChangeDecisionModel):
    from app.source_change_review import keep_primary_source

    try:
        return keep_primary_source(code, source_revision=payload.source_revision, note=payload.note)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.patch("/api/videos/{code}/source-resources/supplements/{member_id}")
def decide_supplement_resource(code: str, member_id: int, payload: SupplementDecisionModel):
    from app.supplemental_resources import decide

    try:
        return decide(code, member_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/api/videos/{code}/source-resources/supplements/{member_id}/preview")
def preview_supplement_resource(
    code: str,
    member_id: int,
    path: str = Query(..., min_length=1, max_length=1000),
    revision: str = Query(..., pattern=r"^[a-f0-9]{64}$"),
    batch_id: int | None = Query(default=None, gt=0),
):
    from app.supplemental_resources import preview_candidate

    try:
        if path.startswith(("/", "\\")):
            raise ValueError("候选路径必须位于当前补充资源暂存目录内")
        candidate_path = normalize_candidate_path(path)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        preview_url = preview_candidate(code, member_id, path=candidate_path, revision=revision, batch_id=batch_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, "暂时无法生成补充资源播放地址，请稍后重试") from exc
    return RedirectResponse(
        preview_url,
        status_code=307,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.post("/api/videos/{code}/source-resources/supplements/finish")
def finish_supplement_resources(code: str, payload: SupplementFinishModel):
    from app.supplemental_resources import finish

    try:
        return finish(code, payload.revision)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/api/videos/{code}/source-resources")
def get_source_resources(code: str):
    from app.source_resources import resource_snapshot

    try:
        return resource_snapshot(code)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/videos/{code}/source-resources/refresh")
def refresh_source_resources(code: str):
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM videos WHERE code=?", (code,)).fetchone():
            raise HTTPException(404, "影片不存在")
    job = enqueue_background_job(
        "refresh_source_resources",
        {"code": code},
        dedupe_key=f"refresh_source_resources:{code}",
    )
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "已排队重新读取源站全部磁链",
    }


@router.patch("/api/videos/{code}/source-resources/{link_id}")
def set_source_resource_included(code: str, link_id: int, payload: SourceResourceIncludedModel):
    from app.source_resources import set_resource_included

    try:
        return set_resource_included(code, link_id, payload.included)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/videos/{code}/source-resources/submit")
def submit_source_resources(code: str):
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM videos WHERE code=?", (code,)).fetchone():
            raise HTTPException(404, "影片不存在")
    job = enqueue_background_job("push_source_resources", {"code": code}, dedupe_key=f"push_video:{code}")
    return {
        "success": True,
        "queued": True,
        "job_id": job["id"],
        "duplicate": job["duplicate"],
        "message": "全部磁链已排队分别转存，已接受的资源将跳过",
    }
