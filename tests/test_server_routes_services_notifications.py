from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.routes import services as services_routes
from src.server.services import RestartResult, ServiceDefinition


class _FakeController:
    def __init__(self, result: RestartResult) -> None:
        self._result = result
        self.calls: list[str] = []

    async def restart_service(self, name: str) -> RestartResult:
        self.calls.append(name)
        return self._result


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


def _create_app(controller: _FakeController) -> FastAPI:
    app = FastAPI()
    app.include_router(services_routes.router)
    app.state.service_controller = controller
    app.state.notifications = _FakeNotificationManager()
    app.state.websocket_hub = _FakeWebsocketHub()
    return app


def _build_success_result() -> RestartResult:
    service = ServiceDefinition(name="strategy")
    return RestartResult(
        service=service,
        command=("docker-api", "POST", "http://docker/containers/strategy/restart"),
        return_code=0,
        stdout="",
        stderr="",
        duration_ms=1.0,
        mode="docker",
        detail="Docker API 响应状态 204",
        status_code=204,
    )


def test_restart_service_notification_uses_request_reason_and_source() -> None:
    app = _create_app(_FakeController(_build_success_result()))
    client = TestClient(app)

    response = client.post(
        "/services/strategy/restart",
        json={
            "reason": "stream_recovery_failed",
            "source": "strategy:auto-recovery",
        },
    )

    assert response.status_code == 202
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


def test_restart_service_notification_dedupes_identical_events() -> None:
    controller = _FakeController(_build_success_result())
    app = _create_app(controller)
    client = TestClient(app)

    first = client.post("/services/strategy/restart")
    second = client.post("/services/strategy/restart")

    assert first.status_code == 202
    assert second.status_code == 202
    assert controller.calls == ["strategy", "strategy"]
    assert len(app.state.notifications.calls) == 1
    assert len(app.state.websocket_hub.events) == 1
