from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.strategy_studio_service.notification_api import router


@dataclass
class _FakeCloudNotification:
    id: str
    message: str
    level: str = "info"
    category: str = "strategy_studio.backtest"
    title: str | None = None
    read: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "message": self.message,
            "level": self.level,
            "category": self.category,
            "title": self.title,
            "read": self.read,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "metadata": {"tenantId": "tenant_1", "userId": "user_1"},
        }


class _FakeCloudNotificationManager:
    def __init__(self) -> None:
        self.scope: tuple[str, str] | None = None

    async def list_for_scope(
        self,
        *,
        tenant_id: str,
        user_id: str,
        limit: int | None = None,
        offset: int = 0,
        unread_only: bool = False,
    ) -> tuple[list[_FakeCloudNotification], int, int]:
        self.scope = (tenant_id, user_id)
        return [_FakeCloudNotification(id="ntf_1", message="Backtest failed")], 1, 1


def test_strategy_studio_notifications_accept_cloud_manager_scope() -> None:
    app = FastAPI()
    manager = _FakeCloudNotificationManager()
    app.state.notifications = manager
    app.include_router(router)
    client = TestClient(app)

    response = client.get(
        "/strategy-studio/notifications",
        headers={
            "X-Cloud-Tenant-Id": "tenant_1",
            "X-Cloud-User-Id": "user_1",
            "X-Cloud-Session-Id": "session_1",
        },
    )

    assert response.status_code == 200
    assert manager.scope == ("tenant_1", "user_1")
    assert response.json()["items"][0]["category"] == "strategy_studio.backtest"
