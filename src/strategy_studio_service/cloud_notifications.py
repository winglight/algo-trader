"""Cloud Platform-backed notifications for Strategy Studio."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

import httpx

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class StudioCloudNotification:
    message: str
    level: str = "info"
    category: str = "general"
    title: str | None = None
    tenant_id: str = ""
    user_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    id: str | None = None
    read: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    read_at: datetime | None = None

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "StudioCloudNotification":
        return cls(
            id=str(payload.get("id") or "") or None,
            message=str(payload.get("message") or ""),
            level=str(payload.get("level") or "info"),
            category=str(payload.get("category") or "general"),
            title=str(payload.get("title")) if payload.get("title") is not None else None,
            tenant_id=str(payload.get("tenantId") or payload.get("tenant_id") or ""),
            user_id=str(payload.get("userId") or payload.get("user_id") or ""),
            metadata=dict(payload.get("metadata") or {}),
            read=bool(payload.get("read")),
            created_at=_parse_datetime(payload.get("created_at")) or datetime.now(timezone.utc),
            read_at=_parse_datetime(payload.get("read_at")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "message": self.message,
            "level": self.level,
            "category": self.category,
            "title": self.title,
            "tenantId": self.tenant_id,
            "userId": self.user_id,
            "metadata": dict(self.metadata),
            "read": self.read,
            "created_at": self.created_at.isoformat(),
            "read_at": self.read_at.isoformat() if self.read_at else None,
        }


def _parse_datetime(value: Any) -> datetime | None:
    if value in (None, "", b""):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).astimezone(timezone.utc)


class StudioCloudNotificationManager:
    """Notification manager that keeps Strategy Studio notifications in Cloud Platform storage."""

    def __init__(
        self,
        *,
        platform_url: str,
        service_secret: str,
        default_tenant_id: str,
        default_user_id: str,
    ) -> None:
        self._platform_url = platform_url.rstrip("/")
        self._service_secret = service_secret
        self._default_tenant_id = default_tenant_id
        self._default_user_id = default_user_id

    def _headers(self) -> dict[str, str]:
        return {"X-Cloud-Service-Secret": self._service_secret}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.request(
                method,
                f"{self._platform_url}{path}",
                headers=self._headers(),
                json=json_payload,
                params=params,
            )
        if response.status_code >= 400:
            raise RuntimeError(
                f"Cloud notification request failed: status={response.status_code} body={response.text}"
            )
        if response.status_code == 204:
            return {}
        payload = response.json()
        return dict(payload) if isinstance(payload, Mapping) else {}

    def _scope_from_metadata(self, metadata: Mapping[str, Any] | None) -> tuple[str, str]:
        values = metadata if isinstance(metadata, Mapping) else {}
        tenant_id = str(values.get("tenantId") or values.get("tenant_id") or self._default_tenant_id or "").strip()
        user_id = str(values.get("userId") or values.get("user_id") or self._default_user_id or "").strip()
        if not tenant_id or not user_id:
            raise RuntimeError("Cloud notification scope is missing tenantId or userId")
        return tenant_id, user_id

    async def push(
        self,
        message: str,
        *,
        level: str = "info",
        category: str = "general",
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> StudioCloudNotification:
        scoped_metadata = dict(metadata or {})
        tenant_id, user_id = self._scope_from_metadata(scoped_metadata)
        scoped_metadata["tenantId"] = tenant_id
        scoped_metadata["userId"] = user_id
        payload = await self._request(
            "POST",
            "/internal/notifications",
            json_payload={
                "tenantId": tenant_id,
                "userId": user_id,
                "message": message,
                "level": level,
                "category": category,
                "title": title,
                "metadata": scoped_metadata,
            },
        )
        return StudioCloudNotification.from_mapping(payload)

    async def list_for_scope(
        self,
        *,
        tenant_id: str,
        user_id: str,
        limit: int | None = None,
        offset: int = 0,
        unread_only: bool = False,
    ) -> tuple[list[StudioCloudNotification], int, int]:
        params: dict[str, Any] = {
            "tenantId": tenant_id,
            "userId": user_id,
            "offset": offset,
            "unread_only": "true" if unread_only else "false",
        }
        if limit is not None:
            params["limit"] = limit
        payload = await self._request(
            "GET",
            "/internal/notifications",
            params=params,
        )
        items = [
            StudioCloudNotification.from_mapping(item)
            for item in payload.get("items", [])
            if isinstance(item, Mapping)
        ]
        return items, int(payload.get("total") or 0), int(payload.get("unread") or 0)

    async def acknowledge_for_scope(self, notification_id: str, *, tenant_id: str, user_id: str) -> StudioCloudNotification | None:
        payload = await self._request(
            "POST",
            f"/internal/notifications/{notification_id}/ack",
            json_payload={"tenantId": tenant_id, "userId": user_id},
        )
        return StudioCloudNotification.from_mapping(payload) if payload else None

    async def acknowledge_all_for_scope(self, *, tenant_id: str, user_id: str) -> int:
        payload = await self._request(
            "POST",
            "/internal/notifications/ack-all",
            json_payload={"tenantId": tenant_id, "userId": user_id},
        )
        return int(payload.get("updated") or 0)

    async def remove_for_scope(self, notification_id: str, *, tenant_id: str, user_id: str) -> bool:
        await self._request(
            "DELETE",
            f"/internal/notifications/{notification_id}",
            json_payload={"tenantId": tenant_id, "userId": user_id},
        )
        return True

    async def get_settings_for_scope(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/internal/notifications/settings",
            params={"tenantId": tenant_id, "userId": user_id},
        )

    async def update_settings_for_scope(self, *, tenant_id: str, user_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        return await self._request(
            "PUT",
            "/internal/notifications/settings",
            json_payload={"tenantId": tenant_id, "userId": user_id, "settings": settings},
        )
