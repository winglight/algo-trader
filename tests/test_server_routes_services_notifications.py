from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.routes import services as services_routes
from types import SimpleNamespace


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


def _create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(services_routes.router)
    app.state.settings = SimpleNamespace(
        service_watchdog_url="http://service-watchdog:8110",
        service_restart_timeout=5.0,
    )
    app.state.notifications = _FakeNotificationManager()
    app.state.websocket_hub = _FakeWebsocketHub()
    return app


def test_restart_service_notification_uses_request_reason_and_source(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, object] | None]] = []

    async def _fake_watchdog_action(request, path: str, *, payload=None):  # noqa: ANN001
        calls.append((path, payload))
        return {
            "service": "strategy",
            "succeeded": True,
            "status": "completed",
            "mode": "watchdog",
            "detail": "重启执行成功",
            "return_code": 0,
        }

    monkeypatch.setattr(services_routes, "_post_watchdog_action", _fake_watchdog_action)
    app = _create_app()
    client = TestClient(app)

    response = client.post(
        "/services/strategy/restart",
        json={
            "reason": "stream_recovery_failed",
            "source": "strategy:auto-recovery",
        },
    )

    assert response.status_code == 202
    assert calls == [
        (
            "/watchdog/actions/services/strategy/restart",
            {
                "reason": "stream_recovery_failed",
                "source": "strategy:auto-recovery",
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
    assert metadata["reason"] == "stream_recovery_failed"
    assert metadata["source"] == "strategy:auto-recovery"
    assert "错误：" not in str(record["message"])
    localized = metadata["localized_content"]
    assert localized["en"]["title"] == "Service Restart Notification"
    assert "service restart completed" in localized["en"]["message"]


def test_restart_service_notification_dedupes_identical_events(monkeypatch) -> None:
    calls: list[str] = []

    async def _fake_watchdog_action(request, path: str, *, payload=None):  # noqa: ANN001
        calls.append(path)
        return {
            "service": "strategy",
            "succeeded": True,
            "status": "completed",
            "mode": "watchdog",
            "detail": "重启执行成功",
            "return_code": 0,
        }

    monkeypatch.setattr(services_routes, "_post_watchdog_action", _fake_watchdog_action)
    app = _create_app()
    client = TestClient(app)

    first = client.post("/services/strategy/restart")
    second = client.post("/services/strategy/restart")

    assert first.status_code == 202
    assert second.status_code == 202
    assert calls == [
        "/watchdog/actions/services/strategy/restart",
        "/watchdog/actions/services/strategy/restart",
    ]
    assert len(app.state.notifications.calls) == 1
    assert len(app.state.websocket_hub.events) == 1


def test_broker_runner_restart_uses_watchdog_http_action_without_fallback(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, object] | None]] = []

    async def _fake_watchdog_action(request, path: str, *, payload=None):  # noqa: ANN001
        calls.append((path, payload))
        return {
            "service": "broker-runner",
            "succeeded": True,
            "status": "completed",
            "mode": "watchdog",
            "detail": "restart accepted",
            "return_code": 0,
        }

    monkeypatch.setattr(services_routes, "_post_watchdog_action", _fake_watchdog_action)
    app = _create_app()

    response = TestClient(app).post(
        "/services/broker-runner/restart",
        json={
            "reason": "adapter_switch_requested",
            "source": "broker-adapter-switch:test",
        },
    )

    assert response.status_code == 202
    assert calls == [
        (
            "/watchdog/actions/services/broker-runner/restart",
            {
                "reason": "adapter_switch_requested",
                "source": "broker-adapter-switch:test",
            },
        )
    ]
    assert response.json()["mode"] == "watchdog"


def test_discovered_service_without_restart_metadata_uses_watchdog_in_status(monkeypatch) -> None:
    from datetime import datetime, timezone
    from src.server.services import ServiceDefinition, ServiceStatus
    app = _create_app()
    service = ServiceDefinition(name='orders', health_url='http://orders-service:8101/healthz')
    status_entry = ServiceStatus(service=service, status='online', healthy=True, last_checked=datetime.now(timezone.utc))
    class Checker:
        async def check_all(self):
            return [status_entry]
    app.state.service_health_checker = Checker()
    client = TestClient(app)
    response = client.get('/services')
    assert response.status_code == 200
    restart = response.json()['services'][0]['restart']
    assert restart['available'] is True
    assert restart['mode'] == 'watchdog'
    app.state.settings.service_watchdog_url = None
    assert client.get('/services').json()['services'][0]['restart']['available'] is False


def test_watchdog_status_keeps_explicitly_disabled_services_disabled() -> None:
    from datetime import datetime, timezone
    from src.server.services import ServiceDefinition, ServiceStatus
    service = ServiceDefinition(name='orders', restart_mode='disabled')
    entry = ServiceStatus(service=service, status='offline', healthy=False, last_checked=datetime.now(timezone.utc))
    assert entry.to_dict(watchdog_available=True)['restart']['available'] is False
