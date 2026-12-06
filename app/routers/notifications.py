"""In-app notification endpoints."""
from __future__ import annotations

from typing import Annotated, List, Literal, Optional, Union

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()


class NotificationReadModel(BaseModel):
    ids: List[int] = Field(default_factory=list, max_length=100)
    through_id: Optional[int] = Field(default=None, ge=0)


class NotificationDeleteSingleModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["single"]
    id: int = Field(gt=0, le=9223372036854775807, strict=True)


class NotificationDeleteReadModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["read"]
    through_id: int = Field(ge=0, le=9223372036854775807, strict=True)


class NotificationDeleteAllModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["all"]
    through_id: int = Field(ge=0, le=9223372036854775807, strict=True)


NotificationDeleteModel = Annotated[
    Union[NotificationDeleteSingleModel, NotificationDeleteReadModel, NotificationDeleteAllModel],
    Field(discriminator="scope"),
]


@router.get("/api/notifications")
def list_notifications(
    unread_only: bool = False,
    level: Literal["all", "info", "success", "warning", "error"] = "all",
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
):
    from app.notifications import snapshot

    return snapshot(unread_only=unread_only, level=level, page=page, limit=limit)


@router.post("/api/notifications/read")
def read_notifications(payload: NotificationReadModel):
    from app.notifications import mark_read

    if any(value <= 0 for value in payload.ids):
        raise HTTPException(422, "消息编号无效")
    try:
        return mark_read(ids=payload.ids, through_id=payload.through_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/notifications/delete")
def delete_notifications(payload: NotificationDeleteModel):
    from app.notifications import delete_notifications as delete_messages

    if payload.scope == "single":
        return delete_messages(scope="single", notification_id=payload.id)
    return delete_messages(scope=payload.scope, through_id=payload.through_id)
