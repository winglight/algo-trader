import pytest

pytest.importorskip("anyio")
pytest.importorskip("fastapi")

from datetime import datetime, timezone

import pytest
from fastapi import status
from starlette.websockets import WebSocketState

from src.server.websocket import WebSocketHub


class DummyWebSocket:
    def __init__(self) -> None:
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self.close_codes: list[int] = []
        self.sent_messages: list[dict] = []
        self.close_errors: list[str] = []
        self.send_errors: list[str] = []

    async def close(
        self,
        *,
        code: int = status.WS_1000_NORMAL_CLOSURE,
        reason: str | None = None,
    ) -> None:
        if self.application_state == WebSocketState.DISCONNECTED:
            raise RuntimeError("Cannot call \"send\" once a close message has been sent.")
        self.close_codes.append(code)
        self.client_state = WebSocketState.DISCONNECTED
        self.application_state = WebSocketState.DISCONNECTED

    async def send_json(self, message: dict) -> None:
        if self.application_state != WebSocketState.CONNECTED:
            raise RuntimeError("connection already closing")
        self.sent_messages.append(message)


class FailingSendWebSocket(DummyWebSocket):
    async def send_json(self, message: dict) -> None:  # type: ignore[override]
        raise RuntimeError("close message has been sent")


@pytest.mark.anyio("asyncio")
async def test_unregister_client_ignores_repeated_disconnect(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("WARNING", logger="server.websocket")
    hub = WebSocketHub()
    websocket = DummyWebSocket()

    await hub.register_client("client-1", websocket)
    assert hub.client_count() == 1

    await hub.unregister_client("client-1")
    assert websocket.close_codes == [status.WS_1000_NORMAL_CLOSURE]
    assert hub.client_count() == 0

    await hub.unregister_client("client-1")
    assert websocket.close_codes == [status.WS_1000_NORMAL_CLOSURE]


@pytest.mark.anyio("asyncio")
async def test_safe_send_swallows_runtime_error() -> None:
    hub = WebSocketHub()
    websocket = FailingSendWebSocket()

    await hub.register_client("client-1", websocket)
    await hub._safe_send("client-1", websocket, {"hello": "world"})

    # RuntimeError should not propagate and the client should remain registered.
    assert hub.client_count() == 1
    assert websocket.sent_messages == []


@pytest.mark.anyio("asyncio")
async def test_safe_send_serializes_datetime() -> None:
    hub = WebSocketHub()
    websocket = DummyWebSocket()

    await hub.register_client("client-1", websocket)
    payload = {
        "event": "strategy.status",
        "payload": {"updated_at": datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)},
    }

    await hub._safe_send("client-1", websocket, payload)

    assert hub.client_count() == 1
    assert websocket.sent_messages == [
        {
            "event": "strategy.status",
            "payload": {"updated_at": "2025-01-02T03:04:05+00:00"},
        }
    ]


@pytest.mark.anyio("asyncio")
async def test_route_message_allows_dynamic_backfill_topic() -> None:
    hub = WebSocketHub(allowed_topics=["market_data.backfill", "risk.alert"])
    websocket = DummyWebSocket()

    await hub.register_client("client-1", websocket)

    subscribe_response = await hub.route_message(
        "client-1",
        {"action": "subscribe", "topics": ["market_data.backfill.job-123", "risk.alert"]},
    )

    assert subscribe_response == {
        "type": "ack",
        "action": "subscribe",
        "topics": ["market_data.backfill.job-123", "risk.alert"],
    }

    subscriptions = await hub.list_subscriptions("client-1")
    assert subscriptions == ["market_data.backfill.job-123", "risk.alert"]

    error_response = await hub.route_message(
        "client-1",
        {"action": "subscribe", "topics": ["market_data.backfill.job-456", "invalid.topic"]},
    )

    assert error_response["type"] == "error"
    assert "Invalid topics" in error_response["message"]
