"""Notification center routes for ATI Strategy Studio."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from src.server.notification_settings import NotificationSettings
from src.server.notifications import NotificationManager

from .notification_channels import (
    STUDIO_NOTIFICATIONS_REDIS_CHANNEL,
    STUDIO_NOTIFICATIONS_WEBSOCKET_TOPIC,
)

router = APIRouter(prefix="/strategy-studio/notifications", tags=["strategy-studio-notifications"])


class NotificationCreate(BaseModel):
    message: str = Field(..., min_length=1)
    level: str = "info"
    category: str = "general"
    title: str | None = None
    metadata: dict[str, Any] | None = None


class ChannelPreferencesPayload(BaseModel):
    chrome: bool = True
    telegram: bool = False
    email: bool = False


class TelegramSettingsPayload(BaseModel):
    enabled: bool = False
    botToken: str = ""
    chatId: str = ""


class EmailSettingsPayload(BaseModel):
    enabled: bool = False
    address: str = ""


class NotificationSettingsPayload(BaseModel):
    telegram: TelegramSettingsPayload = Field(default_factory=TelegramSettingsPayload)
    email: EmailSettingsPayload = Field(default_factory=EmailSettingsPayload)
    modules: dict[str, ChannelPreferencesPayload] = Field(default_factory=dict)


def _manager(request: Request) -> NotificationManager:
    manager = getattr(request.app.state, "notifications", None)
    if not isinstance(manager, NotificationManager):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notification manager is not configured",
        )
    return manager


def _scope(request: Request) -> tuple[str, str]:
    cloud_headers_present = any(key.lower().startswith("x-cloud-") for key in request.headers.keys())
    tenant_id = str(request.headers.get("x-cloud-tenant-id") or getattr(request.app.state, "default_tenant_id", "") or "").strip()
    user_id = str(request.headers.get("x-cloud-user-id") or getattr(request.app.state, "anonymous_username", "") or "").strip()
    if cloud_headers_present:
        session_id = str(request.headers.get("x-cloud-session-id") or "").strip()
        if not tenant_id or not user_id or not session_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Cloud session is required")
        if tenant_id == "public-cloud" or user_id == "guest" or session_id == "public-guest":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Cloud user session is required")
    return tenant_id or "public-cloud", user_id or "guest"


def _is_visible(item: Any, tenant_id: str, user_id: str) -> bool:
    metadata = dict(getattr(item, "metadata", {}) or {})
    item_tenant = str(metadata.get("tenantId") or "").strip()
    item_user = str(metadata.get("userId") or "").strip()
    if item_tenant and item_tenant != tenant_id:
        return False
    if item_user and item_user != user_id:
        return False
    return True


async def _broadcast(request: Request, payload: dict[str, Any]) -> None:
    hub = getattr(request.app.state, "websocket_hub", None)
    if hub is not None:
        await hub.broadcast(STUDIO_NOTIFICATIONS_WEBSOCKET_TOPIC, payload)
    publisher = getattr(request.app.state, "redis_publisher", None)
    if publisher is not None:
        await publisher.publish(STUDIO_NOTIFICATIONS_REDIS_CHANNEL, payload)


@router.get("")
async def list_notifications(
    request: Request,
    limit: int | None = Query(default=10, ge=0, le=500),
    offset: int = Query(default=0, ge=0),
    unread_only: bool = Query(default=False),
) -> dict[str, Any]:
    tenant_id, user_id = _scope(request)
    items, _total, _unread = await _manager(request).list_with_stats(limit=None, unread_only=unread_only)
    visible = [item for item in items if _is_visible(item, tenant_id, user_id)]
    total = len(visible)
    unread = sum(1 for item in visible if not item.read)
    if offset:
        visible = visible[offset:]
    if limit is not None:
        visible = visible[:limit]
    return {"items": [item.to_dict() for item in visible], "total": total, "unread": unread}


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_notification(request: Request, payload: NotificationCreate) -> dict[str, Any]:
    tenant_id, user_id = _scope(request)
    metadata = {"tenantId": tenant_id, "userId": user_id, **dict(payload.metadata or {})}
    notification = await _manager(request).push(
        payload.message,
        level=payload.level,
        category=payload.category,
        title=payload.title,
        metadata=metadata,
    )
    item = notification.to_dict()
    await _broadcast(request, item)
    return item


@router.post("/{notification_id}/ack")
async def acknowledge_notification(request: Request, notification_id: str) -> dict[str, Any]:
    tenant_id, user_id = _scope(request)
    existing = next((item for item in await _manager(request).list(limit=None) if item.id == notification_id), None)
    if existing is None or not _is_visible(existing, tenant_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    notification = await _manager(request).acknowledge(notification_id)
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return notification.to_dict()


@router.post("/ack-all")
async def acknowledge_all(request: Request) -> dict[str, int]:
    tenant_id, user_id = _scope(request)
    items = [item for item in await _manager(request).list(limit=None, unread_only=True) if _is_visible(item, tenant_id, user_id)]
    return {"updated": await _manager(request).acknowledge_many([str(item.id) for item in items if item.id])}


@router.delete("/{notification_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_notification(request: Request, notification_id: str) -> Response:
    tenant_id, user_id = _scope(request)
    existing = next((item for item in await _manager(request).list(limit=None) if item.id == notification_id), None)
    if existing is None or not _is_visible(existing, tenant_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    if not await _manager(request).remove(notification_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/settings")
async def get_notification_settings(request: Request) -> dict[str, Any]:
    manager = getattr(request.app.state, "notification_settings", None)
    if manager is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Notification settings manager is not configured")
    settings = await manager.get_settings()
    payload = settings.to_dict()
    payload["moduleDefinitions"] = dict(manager.definitions)
    return payload


@router.put("/settings")
async def update_notification_settings(request: Request, payload: NotificationSettingsPayload) -> dict[str, Any]:
    manager = getattr(request.app.state, "notification_settings", None)
    if manager is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Notification settings manager is not configured")
    updated = await manager.update_settings(
        NotificationSettings.from_mapping(
            payload.model_dump() if hasattr(payload, "model_dump") else payload.dict(),
            module_definitions=manager.definitions,
            defaults=await manager.get_settings(),
        )
    )
    result = updated.to_dict()
    result["moduleDefinitions"] = dict(manager.definitions)
    return result
