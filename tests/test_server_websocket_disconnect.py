from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.websockets import WebSocketState

from src.server.routes.websocket import websocket_events


class _FakeHub:
    def __init__(self) -> None:
        self.registered: list[str] = []
        self.unregistered: list[str] = []

    async def register_client(self, client_id, websocket, *, user=None):  # noqa: ANN001
        self.registered.append(client_id)

    async def unregister_client(self, client_id):  # noqa: ANN001
        self.unregistered.append(client_id)

    async def list_subscriptions(self, client_id):  # noqa: ANN001
        return []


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


@pytest.mark.asyncio
async def test_websocket_receive_disconnected_runtime_error_is_cleanup_only() -> None:
    hub = _FakeHub()
    websocket = _DisconnectedReceiveWebSocket(hub)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.accepted is True
    assert hub.registered == ["client-1"]
    assert hub.unregistered == ["client-1"]
    assert websocket.sent[0]["type"] == "welcome"
