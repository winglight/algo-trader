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
        self.psubscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.punsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, *channels: str) -> None:  # pragma: no cover - trivial
        self.subscribed.extend(channels)

    async def psubscribe(self, *patterns: str) -> None:  # pragma: no cover - trivial
        self.psubscribed.extend(patterns)

    async def get_message(self, *, ignore_subscribe_messages: bool, timeout: float) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        try:
            message = await asyncio.wait_for(self.messages.get(), timeout)
        except asyncio.TimeoutError:
            return None
        return message

    async def unsubscribe(self, *channels: str) -> None:  # pragma: no cover - trivial
        self.unsubscribed.extend(channels)

    async def punsubscribe(self, *patterns: str) -> None:  # pragma: no cover - trivial
        self.punsubscribed.extend(patterns)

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
    await hub.subscribe("client-1", ["market.dom-ES"])

    pubsub = FakePubSub()
    redis = FakeRedis(pubsub)
    manager = FakeRedisManager(redis)

    stop_event = asyncio.Event()
    task = asyncio.create_task(
        forward_redis_events(
            manager,
            hub,
            ["stream.market.depth-*"],
            stop_event=stop_event,
            channel_prefix="stream.",
            channel_mappings={"market.depth": "market.dom"},
            listen_timeout=0.05,
        )
    )

    payload = {
        "subscription_id": "sub-1",
        "symbol": "MNQ",
        "sec_type": "FUT",
        "bids": [
            {"price": 4500.5, "size": 10.0, "market_maker": "MM1", "position": 0}
        ],
        "asks": [
            {"price": 4501.0, "size": 5.0, "market_maker": "MM2", "position": 0}
        ],
        "best_bid": {"price": 4500.5, "size": 10.0, "market_maker": "MM1", "position": 0},
        "best_ask": {"price": 4501.0, "size": 5.0, "market_maker": "MM2", "position": 0},
        "mid_price": 4500.75,
        "spread": 0.5,
        "metadata": {"price_scale": 1.0, "price_scale_source": "service"},
        "price_scale": 1.0,
        "price_scale_source": "service",
    }
    await pubsub.messages.put(
        {
            "channel": b"stream.market.depth-ES",
            "pattern": b"stream.market.depth-*",
            "data": json.dumps(payload).encode("utf-8"),
        }
    )

    message = await client.next_message()
    assert message["type"] == "event"
    assert message["event"] == "market.dom-ES"
    forwarded_payload = message["payload"]
    assert forwarded_payload["symbol"] == "ES"
    assert "price_scale" not in forwarded_payload
    assert "price_scale_source" not in forwarded_payload
    assert "price_scale" not in forwarded_payload.get("metadata", {})
    assert "price_scale_source" not in forwarded_payload.get("metadata", {})

    stop_event.set()
    await asyncio.wait_for(task, 1.0)

    assert pubsub.punsubscribed == ["stream.market.depth-*"]
    assert pubsub.closed is True


@pytest.mark.anyio
async def test_forward_redis_events_strips_explicit_price_scale(anyio_backend: str) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("forward_redis_events tests require the asyncio backend")

    hub = WebSocketHub()
    client = DummyWebSocket()
    await hub.register_client("client-2", client)
    await hub.subscribe("client-2", ["market.ticker-MNQ"])

    pubsub = FakePubSub()
    redis = FakeRedis(pubsub)
    manager = FakeRedisManager(redis)

    stop_event = asyncio.Event()
    task = asyncio.create_task(
        forward_redis_events(
            manager,
            hub,
            ["stream.market.ticker-*"],
            stop_event=stop_event,
            channel_prefix="stream.",
            listen_timeout=0.05,
        )
    )

    payload = {
        "subscription_id": "sub-raw",
        "symbol": "MNQ",
        "sec_type": "FUT",
        "bid": 20100.0,
        "ask": 20100.5,
        "last": 20100.25,
        "mid_price": 20100.25,
        "spread": 0.5,
        "metadata": {"price_scale": 0.5, "price_scale_source": "service"},
        "price_scale": 0.5,
        "price_scale_source": "service",
    }

    await pubsub.messages.put(
        {
            "channel": b"stream.market.ticker-MNQ",
            "pattern": b"stream.market.ticker-*",
            "data": json.dumps(payload).encode("utf-8"),
        }
    )

    message = await client.next_message()
    assert message["type"] == "event"
    assert message["event"] == "market.ticker-MNQ"
    forwarded = message["payload"]
    assert forwarded["symbol"] == "MNQ"

    assert forwarded["bid"] == pytest.approx(20100.0)
    assert forwarded["ask"] == pytest.approx(20100.5)
    assert forwarded["last"] == pytest.approx(20100.25)
    assert "price_scale" not in forwarded
    assert "price_scale_source" not in forwarded
    assert "price_scale" not in forwarded.get("metadata", {})
    assert "price_scale_source" not in forwarded.get("metadata", {})

    stop_event.set()
    await asyncio.wait_for(task, 1.0)


@pytest.mark.anyio
async def test_forward_redis_events_passes_through_prices(anyio_backend: str) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("forward_redis_events tests require the asyncio backend")

    hub = WebSocketHub()
    client = DummyWebSocket()
    await hub.register_client("client-3", client)
    await hub.subscribe("client-3", ["market.ticker"])

    pubsub = FakePubSub()
    redis = FakeRedis(pubsub)
    manager = FakeRedisManager(redis)

    stop_event = asyncio.Event()
    task = asyncio.create_task(
        forward_redis_events(
            manager,
            hub,
            ["stream.market.ticker"],
            stop_event=stop_event,
            channel_prefix="stream.",
            listen_timeout=0.05,
        )
    )

    raw_payload = {
        "subscription_id": "sub-2",
        "symbol": "MNQ",
        "sec_type": "FUT",
        "bid": 30000.0,
        "ask": 30002.0,
        "last": 30001.0,
        "mid_price": 30001.0,
        "spread": 2.0,
        "metadata": {"price_multiplier": 0.5},
    }

    await pubsub.messages.put(
        {
            "channel": b"stream.market.ticker",
            "data": json.dumps(raw_payload).encode("utf-8"),
        }
    )

    message = await client.next_message()
    assert message["type"] == "event"
    assert message["event"] == "market.ticker"
    payload = message["payload"]

    assert "price_scale" not in payload
    assert "price_scale_source" not in payload
    assert payload["bid"] == pytest.approx(30000.0)
    assert payload["ask"] == pytest.approx(30002.0)
    assert payload["last"] == pytest.approx(30001.0)
    assert payload["mid_price"] == pytest.approx(30001.0)
    assert payload["spread"] == pytest.approx(2.0)
    assert "price_scale" not in payload.get("metadata", {})
    assert "price_scale_source" not in payload.get("metadata", {})

    stop_event.set()
    await asyncio.wait_for(task, 1.0)


@pytest.mark.anyio
async def test_forward_redis_events_broadcasts_backfill_updates(anyio_backend: str) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("forward_redis_events tests require the asyncio backend")

    hub = WebSocketHub()
    client = DummyWebSocket()
    await hub.register_client("client-4", client)
    await hub.subscribe("client-4", ["market_data.backfill.job-123"])

    pubsub = FakePubSub()
    redis = FakeRedis(pubsub)
    manager = FakeRedisManager(redis)

    stop_event = asyncio.Event()
    patterns = ["market_data.backfill", "market_data.backfill.*"]
    task = asyncio.create_task(
        forward_redis_events(
            manager,
            hub,
            patterns,
            stop_event=stop_event,
            listen_timeout=0.05,
        )
    )

    await asyncio.sleep(0)
    assert pubsub.psubscribed == patterns

    payload = {"job_id": "job-123", "status": "completed"}
    await pubsub.messages.put(
        {
            "channel": b"market_data.backfill.job-123",
            "pattern": b"market_data.backfill.*",
            "data": json.dumps(payload).encode("utf-8"),
        }
    )

    message = await client.next_message()
    assert message["type"] == "event"
    assert message["event"] == "market_data.backfill.job-123"
    assert message["payload"] == payload

    stop_event.set()
    await asyncio.wait_for(task, 1.0)

    assert pubsub.punsubscribed == patterns
    assert pubsub.closed is True
