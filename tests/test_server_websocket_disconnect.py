from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.websockets import WebSocketState

from src.server.routes.websocket import websocket_events


class _FakeHub:
    def __init__(self) -> None:
        self.registered: list[str] = []
        self.unregistered: list[str] = []
        self.direct: list[tuple[str, dict[str, object]]] = []

    async def register_client(self, client_id, websocket, *, user=None):  # noqa: ANN001
        self.registered.append(client_id)

    async def unregister_client(self, client_id):  # noqa: ANN001
        self.unregistered.append(client_id)

    async def list_subscriptions(self, client_id):  # noqa: ANN001
        return []

    async def route_message(self, client_id, payload):  # noqa: ANN001
        topics = payload.get("topics") if isinstance(payload, dict) else None
        return {
            "type": "ack",
            "action": "subscribe",
            "topics": topics if isinstance(topics, list) else [],
        }

    async def send_direct(self, client_id, payload):  # noqa: ANN001
        self.direct.append((client_id, payload))


class _FakeNotification:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def to_dict(self) -> dict[str, object]:
        return dict(self._payload)


class _FakeNotificationManager:
    async def list(self, *, limit: int = 100, unread_only: bool = False):  # noqa: ARG002
        return [
            _FakeNotification(
                {
                    "id": "notification-1",
                    "title": "Market Data Recovery Escalated",
                    "message": "IB restart requested",
                    "severity": "warning",
                    "timestamp": "2026-06-08T00:00:00+00:00",
                    "channel": "system",
                }
            )
        ]

    async def stats(self) -> tuple[int, int]:
        return (1, 1)


class _DisconnectedReceiveWebSocket:
    query_params = {"client_id": "client-1"}
    application_state = WebSocketState.CONNECTED

    def __init__(self, hub: _FakeHub) -> None:
        self.app = SimpleNamespace(
            state=SimpleNamespace(
                settings=object(),
                websocket_hub=hub,
                market_subscription_coordinator=None,
                market_stream_manager=None,
            )
        )
        self.accepted = False
        self.sent: list[object] = []

    async def accept(self) -> None:
        self.accepted = True

    async def receive_json(self):  # noqa: ANN201
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')

    async def send_json(self, payload) -> None:  # noqa: ANN001
        self.sent.append(payload)


class _SubscribeNotificationsWebSocket(_DisconnectedReceiveWebSocket):
    def __init__(self, hub: _FakeHub) -> None:
        super().__init__(hub)
        self.app.state.notifications = _FakeNotificationManager()
        self._received = False

    async def receive_json(self):  # noqa: ANN201
        if not self._received:
            self._received = True
            return {"action": "subscribe", "topics": ["notifications"]}
        raise RuntimeError('WebSocket is not connected. Need to call "accept" first.')


@pytest.mark.asyncio
async def test_websocket_receive_disconnected_runtime_error_is_cleanup_only() -> None:
    hub = _FakeHub()
    websocket = _DisconnectedReceiveWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.accepted is True
    assert hub.registered == ["client-1"]
    assert hub.unregistered == ["client-1"]
    assert websocket.sent[0]["type"] == "welcome"


@pytest.mark.asyncio
async def test_websocket_notifications_subscribe_pushes_initial_snapshot() -> None:
    hub = _FakeHub()
    websocket = _SubscribeNotificationsWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.sent[1] == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["notifications"],
    }
    assert hub.direct[0][0] == "client-1"
    event = hub.direct[0][1]
    assert event["type"] == "event"
    assert event["event"] == "notifications"
    payload = event["payload"]
    assert isinstance(payload, dict)
    assert payload["snapshot"] is True
    assert payload["total"] == 1
    assert payload["unread"] == 1
    assert payload["items"][0]["id"] == "notification-1"
