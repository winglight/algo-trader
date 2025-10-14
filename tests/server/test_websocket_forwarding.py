"""Tests for Redis-to-WebSocket forwarding helpers."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from starlette.websockets import WebSocketState

from src.server.websocket import WebSocketHub, forward_redis_events


class DummyWebSocket:
    """Minimal WebSocket stand-in used for capturing broadcast payloads."""

    def __init__(self) -> None:
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED

    async def send_json(self, message: dict[str, Any]) -> None:  # pragma: no cover - trivial
        await self.sent.put(message)

    async def close(self, *, code: int | None = None) -> None:  # pragma: no cover - unused in tests
        self.client_state = WebSocketState.DISCONNECTED
        self.application_state = WebSocketState.DISCONNECTED

    async def next_message(self, timeout: float = 1.0) -> dict[str, Any]:
        return await asyncio.wait_for(self.sent.get(), timeout)


class FakePubSub:
    """Lightweight Pub/Sub stub for exercising the forwarding loop."""

    def __init__(self) -> None:
        self.messages: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, *channels: str) -> None:  # pragma: no cover - trivial
        self.subscribed.extend(channels)

    async def get_message(self, *, ignore_subscribe_messages: bool, timeout: float) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        try:
            message = await asyncio.wait_for(self.messages.get(), timeout)
        except asyncio.TimeoutError:
            return None
        return message

    async def unsubscribe(self, *channels: str) -> None:  # pragma: no cover - trivial
        self.unsubscribed.extend(channels)

    async def close(self) -> None:  # pragma: no cover - trivial
        self.closed = True


class FakeRedis:
    def __init__(self, pubsub: FakePubSub) -> None:
        self._pubsub = pubsub

    def pubsub(self) -> FakePubSub:  # pragma: no cover - trivial
        return self._pubsub


class FakeRedisManager:
    def __init__(self, client: FakeRedis) -> None:
        self._client = client

    async def get_client(self) -> FakeRedis:  # pragma: no cover - trivial
        return self._client


@pytest.mark.anyio
async def test_forward_redis_events_maps_and_broadcasts(anyio_backend: str) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("forward_redis_events tests require the asyncio backend")
    hub = WebSocketHub()
    client = DummyWebSocket()
    await hub.register_client("client-1", client)
    await hub.subscribe("client-1", ["market.dom"])

    pubsub = FakePubSub()
    redis = FakeRedis(pubsub)
    manager = FakeRedisManager(redis)

    stop_event = asyncio.Event()
    task = asyncio.create_task(
        forward_redis_events(
            manager,
            hub,
            ["stream.market.depth"],
            stop_event=stop_event,
            channel_prefix="stream.",
            channel_mappings={"market.depth": "market.dom"},
            listen_timeout=0.05,
        )
    )

    payload = {"bids": [["4500.5", "10"]], "asks": [["4501.0", "5"]]}
    await pubsub.messages.put(
        {
            "channel": b"stream.market.depth",
            "data": json.dumps(payload).encode("utf-8"),
        }
    )

    message = await client.next_message()
    assert message["type"] == "event"
    assert message["event"] == "market.dom"
    assert message["payload"] == payload

    stop_event.set()
    await asyncio.wait_for(task, 1.0)

    assert pubsub.unsubscribed == ["stream.market.depth"]
    assert pubsub.closed is True
