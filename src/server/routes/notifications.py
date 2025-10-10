"""Routes implementing the notification center APIs."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from ..notifications import NotificationManager

router = APIRouter(prefix="/notifications", tags=["notifications"])


class NotificationCreate(BaseModel):
    message: str = Field(..., description="Human readable notification body")
    level: str = Field("info", description="Severity level of the notification")
    category: str = Field("general", description="Logical grouping for the notification")
    title: str | None = Field(None, description="Short title for the notification")
    metadata: dict[str, Any] | None = Field(None, description="Additional structured data")


class NotificationAckMany(BaseModel):
    ids: list[str] = Field(default_factory=list, description="Identifiers to acknowledge")


def _get_manager(request: Request) -> NotificationManager:
    manager = getattr(request.app.state, "notifications", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notification manager not configured",
        )
    return manager


@router.get("", summary="List notifications")
async def list_notifications(
    request: Request,
    limit: int | None = Query(None, ge=0, le=500, description="Maximum items to return"),
    unread_only: bool = Query(False, description="Return only unread notifications"),
) -> dict[str, Any]:
    manager = _get_manager(request)
    notifications = await manager.list(limit=limit, unread_only=unread_only)
    total, unread = await manager.stats()
    return {
        "items": [item.to_dict() for item in notifications],
        "total": total,
        "unread": unread,
    }


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a notification",
)
async def create_notification(request: Request, payload: NotificationCreate) -> dict[str, Any]:
    manager = _get_manager(request)
    notification = await manager.push(
        payload.message,
        level=payload.level,
        category=payload.category,
        title=payload.title,
        metadata=payload.metadata,
    )
    hub = getattr(request.app.state, "websocket_hub", None)
    if hub is not None:
        await hub.broadcast("notifications", notification.to_dict())
    return notification.to_dict()


@router.post(
    "/{notification_id}/ack",
    summary="Acknowledge a single notification",
)
async def acknowledge_notification(request: Request, notification_id: str) -> dict[str, Any]:
    manager = _get_manager(request)
    notification = await manager.acknowledge(notification_id)
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return notification.to_dict()


@router.post("/ack", summary="Acknowledge multiple notifications")
async def acknowledge_many(request: Request, payload: NotificationAckMany) -> dict[str, Any]:
    manager = _get_manager(request)
    updated = await manager.acknowledge_many(payload.ids)
    return {"updated": updated}


@router.post("/ack-all", summary="Mark all notifications as read")
async def acknowledge_all(request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    updated = await manager.acknowledge_all()
    return {"updated": updated}


@router.delete(
    "/{notification_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a notification",
)
async def delete_notification(request: Request, notification_id: str) -> Response:
    manager = _get_manager(request)
    removed = await manager.remove(notification_id)
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
