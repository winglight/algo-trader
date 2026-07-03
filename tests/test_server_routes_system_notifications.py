from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.routes import system as system_routes


class _FakeNotification:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def to_dict(self) -> dict[str, object]:
        return dict(self._payload)


class _FakeNotificationManager:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def push(
        self,
        message: str,
        *,
        level: str,
        category: str,
        title: str,
        metadata: dict[str, object],
    ) -> _FakeNotification:
        payload = {
            "id": f"test:{len(self.calls) + 1}",
            "message": message,
            "level": level,
            "category": category,
            "title": title,
            "metadata": dict(metadata),
        }
        self.calls.append(payload)
        return _FakeNotification(payload)


class _FakeWebsocketHub:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    async def broadcast(self, event: str, payload: dict[str, object]) -> None:
        self.events.append((event, payload))


def test_restart_ib_gateway_notification_uses_request_reason_and_source(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, object] | None]] = []

    async def _fake_watchdog_action(settings, path: str, *, timeout: float, payload=None):  # noqa: ANN001
        calls.append((path, payload))
        return {
            "container": "ib-gateway",
            "action": "restart",
            "succeeded": True,
            "status_code": 204,
            "detail": "执行成功",
        }

    app = FastAPI()
    app.include_router(system_routes.router)
    app.state.settings = SimpleNamespace(
        ib_gateway_docker_container="ib-gateway",
        ib_gateway_docker_host="unix:///var/run/docker.sock",
        service_restart_timeout=5.0,
        service_watchdog_url="http://service-watchdog:8110",
    )
    app.state.notifications = _FakeNotificationManager()
    app.state.websocket_hub = _FakeWebsocketHub()
    monkeypatch.setattr(system_routes, "_invoke_watchdog_action", _fake_watchdog_action)

    with TestClient(app) as client:
        response = client.post(
            "/system/runtime/ib-gateway/restart",
            json={
                "reason": "ib_market_data_recovery",
                "source": "market-data:auto-recovery",
            },
        )

    assert response.status_code == 200
    assert calls == [
        (
            "/watchdog/actions/ib-gateway/restart",
            {
                "reason": "ib_market_data_recovery",
                "source": "market-data:auto-recovery",
            },
        )
    ]
    manager = app.state.notifications
    hub = app.state.websocket_hub
    assert len(manager.calls) == 1
    assert len(hub.events) == 1
    record = manager.calls[0]
    metadata = record["metadata"]
    assert isinstance(metadata, dict)
    assert record["title"] == "IB Gateway 重启通知"
    assert "IB Gateway 重启已完成" in str(record["message"])
    assert metadata["service"] == "ib-gateway"
    assert metadata["reason"] == "ib_market_data_recovery"
    assert metadata["source"] == "market-data:auto-recovery"
    assert metadata["error"] is None
