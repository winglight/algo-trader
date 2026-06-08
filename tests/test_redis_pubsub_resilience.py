from __future__ import annotations

import asyncio
import threading

import pytest

from src.server.websocket import forward_redis_events
from src.redis_client.pubsub import PubSubChannel
from src.data_layer.redis_manager import _RedisEventBus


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
    def __init__(self, payload: str) -> None:
        self.payload = payload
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
            "pattern": b"notifications",
            "channel": b"notifications",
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
    def __init__(self, stop_event: asyncio.Event) -> None:
        self.events: list[tuple[str, object]] = []
        self._stop_event = stop_event

    async def broadcast(self, topic: str, payload: object) -> None:
        self.events.append((topic, payload))
        self._stop_event.set()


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
