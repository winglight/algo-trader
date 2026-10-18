from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.server.application import _persist_forwarded_notification
from src.server.websocket import forward_redis_events
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.data_layer.redis_manager import _RedisEventBus


@pytest.mark.asyncio
async def test_fallback_forwarder_blocks_without_timed_empty_reads_and_stop_wakes():
    pending = asyncio.Event()
    async def get_message(**kwargs):
        assert kwargs['timeout'] is None
        await pending.wait()
    pubsub = SimpleNamespace(get_message=AsyncMock(side_effect=get_message),
        psubscribe=AsyncMock(), punsubscribe=AsyncMock(), close=AsyncMock())
    manager = SimpleNamespace(get_pubsub_client=AsyncMock(return_value=SimpleNamespace(pubsub=lambda:pubsub)))
    stop = asyncio.Event()
    task = asyncio.create_task(forward_redis_events(manager, SimpleNamespace(broadcast=AsyncMock()),
        ['events'], stop_event=stop, listen_timeout=.001))
    await asyncio.sleep(.025)
    pubsub.get_message.assert_awaited_once()
    stop.set()
    await asyncio.wait_for(task, 1)
    pubsub.close.assert_awaited_once()


class _TimeoutPublishClient:
    async def publish(self, channel: str, payload: str) -> int:
        raise asyncio.TimeoutError("simulated timeout")


class _PublishManager:
    async def get_client(self) -> _TimeoutPublishClient:
        return _TimeoutPublishClient()

    async def ensure_connected(self, **_: object) -> bool:
        return False


class _BrokenPubSub:
    async def subscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def psubscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def unsubscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def punsubscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def close(self) -> None:  # pragma: no cover - no-op
        return None

    def listen(self):
        async def _iterator():
            raise ConnectionResetError("simulated closed connection")
            yield  # pragma: no cover - never reached

        return _iterator()


class _PubSubClient:
    async def ping(self) -> None:  # pragma: no cover - no-op
        return None

    def pubsub(self) -> _BrokenPubSub:
        return _BrokenPubSub()

    async def close(self) -> None:  # pragma: no cover - no-op
        return None


class _ListenManager:
    async def get_pubsub_client(self) -> _PubSubClient:
        return _PubSubClient()

    async def close_pubsub_client(self, **_: object) -> None:  # pragma: no cover
        return None

    async def ensure_connected(self, **_: object) -> bool:
        return False


class _NotificationPubSub:
    def __init__(
        self,
        payload: str,
        *,
        channel: bytes = b"notifications",
        pattern: bytes = b"notifications",
    ) -> None:
        self.payload = payload
        self.channel = channel
        self.pattern = pattern
        self.patterns: tuple[str, ...] = tuple()

    async def psubscribe(self, *channels: str) -> None:
        self.patterns = tuple(channels)

    async def punsubscribe(self, *channels: str) -> None:  # pragma: no cover - cleanup
        return None

    async def close(self) -> None:  # pragma: no cover - cleanup
        return None

    async def ping(self) -> None:  # pragma: no cover - no-op
        return None

    async def listen(self):
        yield {
            "type": "pmessage",
            "pattern": self.pattern,
            "channel": self.channel,
            "data": self.payload.encode("utf-8"),
        }


class _NotificationPubSubClient:
    def __init__(self, pubsub: _NotificationPubSub) -> None:
        self._pubsub = pubsub

    def pubsub(self) -> _NotificationPubSub:
        return self._pubsub


class _NotificationListenManager:
    def __init__(self, pubsub: _NotificationPubSub) -> None:
        self._pubsub = pubsub

    async def get_pubsub_client(self) -> _NotificationPubSubClient:
        return _NotificationPubSubClient(self._pubsub)

    async def close_pubsub_client(self, **_: object) -> None:  # pragma: no cover
        return None

    async def ensure_connected(self, **_: object) -> bool:
        return True


class _ForwardingHub:
    def __init__(
        self,
        stop_event: asyncio.Event,
        *,
        subscribed_topics: set[str] | None = None,
    ) -> None:
        self.events: list[tuple[str, object]] = []
        self._stop_event = stop_event
        self._subscribed_topics = subscribed_topics or set()

    async def broadcast(self, topic: str, payload: object) -> None:
        self.events.append((topic, payload))
        self._stop_event.set()

    def has_subscribers(self, topic: str) -> bool:
        return topic in self._subscribed_topics


class _NotificationManager:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def push(self, message: str, **kwargs: object) -> object:
        self.calls.append({"message": message, **kwargs})
        return {"id": "n-1", "message": message, **kwargs}


@pytest.mark.asyncio
async def test_publish_reconnect_failure_does_not_raise_system_exit() -> None:
    channel = PubSubChannel(
        _PublishManager(),  # type: ignore[arg-type]
        restart_on_reconnect_failure=True,
        reconnect_attempts=1,
        reconnect_initial_delay=0.01,
        reconnect_max_delay=0.05,
    )

    with pytest.raises(RuntimeError, match="unrecoverable"):
        await channel.publish("market.dom-MES", {"ok": True})


@pytest.mark.asyncio
async def test_listen_reconnect_failure_stays_in_retry_loop_without_system_exit() -> None:
    channel = PubSubChannel(
        _ListenManager(),  # type: ignore[arg-type]
        restart_on_reconnect_failure=True,
        reconnect_attempts=1,
        reconnect_initial_delay=0.01,
        reconnect_max_delay=0.05,
    )

    listener = await channel.listen("market.dom-*")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(listener.__anext__(), timeout=0.1)
    await listener.aclose()


@pytest.mark.asyncio
async def test_forward_redis_events_broadcasts_notifications_channel() -> None:
    payload = '{"id":"sys:redis-forward","title":"Redis notification"}'
    pubsub = _NotificationPubSub(payload)
    manager = _NotificationListenManager(pubsub)
    stop_event = asyncio.Event()
    hub = _ForwardingHub(stop_event)

    await asyncio.wait_for(
        forward_redis_events(
            manager,  # type: ignore[arg-type]
            hub,  # type: ignore[arg-type]
            ("notifications",),
            stop_event=stop_event,
            channel_mappings={"notifications": "notifications"},
            heartbeat_interval=60.0,
        ),
        timeout=1.0,
    )

    assert pubsub.patterns == ("notifications",)
    assert hub.events == [
        (
            "notifications",
            {"id": "sys:redis-forward", "title": "Redis notification"},
        )
    ]


@pytest.mark.asyncio
async def test_forwarded_notifications_are_persisted() -> None:
    class _State:
        pass

    class _App:
        state = _State()

    manager = _NotificationManager()
    _App.state.notifications = manager

    await _persist_forwarded_notification(
        _App(),  # type: ignore[arg-type]
        "notifications",
        {
            "title": "Order blocked",
            "message": "Spec order blocked before submission",
            "level": "error",
            "category": "orders",
            "metadata": {"intentId": "intent-1"},
        },
    )

    assert manager.calls == [
        {
            "message": "Spec order blocked before submission",
            "level": "error",
            "category": "orders",
            "title": "Order blocked",
            "metadata": {"intentId": "intent-1"},
        }
    ]


@pytest.mark.asyncio
async def test_forward_redis_events_routes_symbol_bar_channel_to_base_subscriber() -> None:
    payload = (
        '{"symbol":"MNQ","timeframe":"bar_5m","bar":'
        '{"timestamp":"2026-06-16T05:50:00+00:00","open":30809.75,'
        '"high":30823.5,"low":30809.25,"close":30820.25,"volume":596}}'
    )
    pubsub = _NotificationPubSub(
        payload,
        channel=b"market.bar-MNQ-5m",
        pattern=b"market.bar-*",
    )
    manager = _NotificationListenManager(pubsub)
    stop_event = asyncio.Event()
    hub = _ForwardingHub(stop_event, subscribed_topics={"market.bar"})

    await asyncio.wait_for(
        forward_redis_events(
            manager,  # type: ignore[arg-type]
            hub,  # type: ignore[arg-type]
            ("market.bar-*",),
            stop_event=stop_event,
            channel_mappings={"market.bar": "market.bar"},
            heartbeat_interval=60.0,
        ),
        timeout=1.0,
    )

    assert pubsub.patterns == ("market.bar-*",)
    assert hub.events == [
        (
            "market.bar",
            {
                "symbol": "MNQ",
                "timeframe": "bar_5m",
                "bar": {
                    "timestamp": "2026-06-16T05:50:00+00:00",
                    "open": 30809.75,
                    "high": 30823.5,
                    "low": 30809.25,
                    "close": 30820.25,
                    "volume": 596.0,
                },
            },
        )
    ]


class _SequenceListener:
    def __init__(self, messages):
        self._messages = list(messages)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def aclose(self) -> None:
        return None


class _SequencePubSub:
    def __init__(self) -> None:
        self.calls = 0
        self._lock = threading.Lock()

    async def listen(self, pattern: str) -> _SequenceListener:
        del pattern
        with self._lock:
            self.calls += 1
            if self.calls == 1:
                return _SequenceListener([])
            return _SequenceListener([{"symbol": "MNQ", "price": 1, "timestamp": "2026-04-28T00:00:00+00:00"}])


def test_redis_event_bus_restarts_listener_after_unexpected_stop() -> None:
    pubsub = _SequencePubSub()
    bus = _RedisEventBus(pubsub)  # type: ignore[arg-type]
    received: list[str] = []
    token = bus.subscribe("market.bar-*", lambda envelope: received.append(envelope.symbol or ""))

    async def _wait_for_message() -> None:
        deadline = asyncio.get_running_loop().time() + 1.0
        while asyncio.get_running_loop().time() < deadline:
            if received:
                return
            await asyncio.sleep(0.02)
        raise AssertionError("timed out waiting for event bus restart")

    loop = bus._loop
    assert loop is not None
    future = asyncio.run_coroutine_threadsafe(_wait_for_message(), loop)
    future.result(timeout=2.0)

    assert received == ["MNQ"]
    assert pubsub.calls >= 2

    bus.unsubscribe(token)
    bus.close()
