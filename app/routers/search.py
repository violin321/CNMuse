"""Live source search & single-item import/subscribe endpoints."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app import source_search

router = APIRouter()


class ImportSubscribeActorModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    tag_url: str = Field(min_length=1, max_length=1024)
    wordpress_tag_id: Optional[int] = Field(default=None, ge=1)
    tag_slug: str = Field(default="", max_length=200)
    video_count: int = Field(default=0, ge=0, le=1000000)
    subscribe: bool = True
    start_date: str = Field(default="today", max_length=20)
    backfill_history: bool = False


class ImportSourceVideoModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    detail_url: str = Field(min_length=1, max_length=1024)
    auto_push: bool = False


@router.get("/api/search/actors")
def api_search_source_actors(
    q: str = Query(min_length=1, max_length=80),
    limit: int = Query(default=20, ge=1, le=50),
):
    try:
        return source_search.search_source_actors(q, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except source_search.SourceSearchUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/search/actors/import-subscribe")
def api_import_subscribe_actor(payload: ImportSubscribeActorModel):
    try:
        return source_search.import_and_subscribe_actor(
            name=payload.name,
            tag_url=payload.tag_url,
            wordpress_tag_id=payload.wordpress_tag_id,
            tag_slug=payload.tag_slug,
            video_count=payload.video_count,
            subscribe=payload.subscribe,
            start_date=payload.start_date,
            backfill_history=payload.backfill_history,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except source_search.SourceSearchUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/api/search/videos")
def api_search_source_videos(
    q: str = Query(min_length=1, max_length=100),
    limit: int = Query(default=20, ge=1, le=30),
):
    try:
        return source_search.search_source_videos(q, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except source_search.SourceSearchUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/api/search/videos/import")
def api_import_source_video(payload: ImportSourceVideoModel):
    try:
        return source_search.import_source_video(payload.detail_url, auto_push=payload.auto_push)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except source_search.SourceSearchUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
