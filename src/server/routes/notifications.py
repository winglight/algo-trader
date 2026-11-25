"""Routes implementing the notification center APIs."""

from __future__ import annotations

from typing import Any


from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, ConfigDict

from src.server.notification_settings import NotificationSettings, NotificationSettingsManager
from src.server.notifications import NotificationManager
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/notifications", tags=["notifications"])


class NotificationCreate(BaseModel):
    message: str = Field(..., description="Human readable notification body")
    level: str = Field("info", description="Severity level of the notification")
    category: str = Field("general", description="Logical grouping for the notification")
    title: str | None = Field(None, description="Short title for the notification")
    metadata: dict[str, Any] | None = Field(None, description="Additional structured data")


class NotificationAckMany(BaseModel):
    ids: list[str] = Field(default_factory=list, description="Identifiers to acknowledge")


class ChannelPreferencesModel(BaseModel):
    chrome: bool = True
    telegram: bool = False
    email: bool = False


class TelegramSettingsModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    enabled: bool = False
    bot_token: str = Field("", alias="botToken")
    chat_id: str = Field("", alias="chatId")


class EmailSettingsModel(BaseModel):
    enabled: bool = False
    address: str = ""


class ReminderSettingsModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    start_time: str = Field("20:30", alias="startTime")
    end_time: str = Field("22:30", alias="endTime")
    browser: bool = True
    telegram: bool = False


class NotificationSettingsPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    telegram: TelegramSettingsModel = Field(default_factory=TelegramSettingsModel)
    email: EmailSettingsModel = Field(default_factory=EmailSettingsModel)
    reminder: ReminderSettingsModel = Field(default_factory=ReminderSettingsModel)
    modules: dict[str, ChannelPreferencesModel] = Field(default_factory=dict)


class NotificationSettingsResponse(NotificationSettingsPayload):
    module_definitions: dict[str, str] = Field(
        default_factory=dict, alias="moduleDefinitions", description="Mapping of event keys to labels"
    )


def _normalize_identifier(value: Any) -> str | None:
    if value in (None, "", b""):
        return None
    text = str(value).strip()
    return text or None


def _get_manager(request: Request) -> NotificationManager:
    manager = getattr(request.app.state, "notifications", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notification manager not configured",
        )
    return manager


def _owner_scope(request: Request) -> dict[str, str]:
    user = getattr(getattr(request, "state", None), "user", None)
    return {"username": user.username} if isinstance(user, AuthenticatedUser) and not user.is_expired else {}


def _get_settings_manager(request: Request) -> NotificationSettingsManager:
    manager = getattr(request.app.state, "notification_settings", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notification settings manager not configured",
        )
    return manager


@router.get("", summary="List notifications")
async def list_notifications(
    request: Request,
    limit: int | None = Query(None, ge=0, le=500, description="Maximum items to return"),
    unread_only: bool = Query(False, description="Return only unread notifications"),
) -> dict[str, Any]:
    manager = _get_manager(request)
    list_with_stats = getattr(manager, "list_with_stats", None)
    if list_with_stats is not None:
        notifications, total, unread = await list_with_stats(
            limit=limit,
            unread_only=unread_only,
            **_owner_scope(request),
        )
    else:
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
    identifier = _normalize_identifier(notification_id)
    if identifier is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid notification identifier")
    notification = await manager.acknowledge(identifier, **_owner_scope(request))
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return notification.to_dict()


@router.post("/ack", summary="Acknowledge multiple notifications")
async def acknowledge_many(request: Request, payload: NotificationAckMany) -> dict[str, Any]:
    manager = _get_manager(request)
    identifiers = [
        identifier
        for identifier in (_normalize_identifier(value) for value in payload.ids)
        if identifier is not None
    ]
    updated = await manager.acknowledge_many(identifiers, **_owner_scope(request))
    return {"updated": updated}


@router.post("/ack-all", summary="Mark all notifications as read")
async def acknowledge_all(request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    updated = await manager.acknowledge_all(**_owner_scope(request))
    return {"updated": updated}


@router.delete(
    "/{notification_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a notification",
)
async def delete_notification(request: Request, notification_id: str) -> Response:
    manager = _get_manager(request)
    identifier = _normalize_identifier(notification_id)
    if identifier is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid notification identifier")
    removed = await manager.remove(identifier, **_owner_scope(request))
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/settings", summary="Get notification delivery preferences")
async def get_notification_settings(
    request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> NotificationSettingsResponse:
    manager = _get_settings_manager(request)
    settings = await manager.get_settings()
    payload = settings.to_dict()
    payload["moduleDefinitions"] = dict(manager.definitions)
    return NotificationSettingsResponse.model_validate(payload)


@router.put("/settings", summary="Update notification delivery preferences")
async def update_notification_settings(
    request: Request,
    payload: NotificationSettingsPayload,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NotificationSettingsResponse:
    manager = _get_settings_manager(request)
    current = await manager.get_settings()
    incoming = NotificationSettings.from_mapping(
        payload.model_dump(by_alias=True),
        module_definitions=manager.definitions,
        defaults=current,
    )
    updated = await manager.update_settings(incoming)
    result = updated.to_dict()
    result["moduleDefinitions"] = dict(manager.definitions)
    return NotificationSettingsResponse.model_validate(result)
