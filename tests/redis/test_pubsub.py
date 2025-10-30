from __future__ import annotations

import asyncio
import logging
import json
from collections.abc import AsyncIterator
from typing import Any

from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.settings import RedisSettings


class DummyPubSub:
    def __init__(self, messages: list[dict[str, Any]]):
        self._messages = messages
        self.subscriptions: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscriptions.append(channel)
        await asyncio.sleep(0)

    async def unsubscribe(self, channel: str) -> None:
        self.unsubscribed.append(channel)
        await asyncio.sleep(0)

    def close(self):
        self.closed = True

    async def listen(self) -> AsyncIterator[dict[str, Any]]:
        for message in list(self._messages):
            await asyncio.sleep(0)
            yield message


class DummyRedis:
    def __init__(self):
        self.published: list[tuple[str, str]] = []
        self.pubsub_instances: list[DummyPubSub] = []

    async def ping(self):
        return True

    def pubsub(self) -> DummyPubSub:
        pubsub = DummyPubSub([])
        self.pubsub_instances.append(pubsub)
        return pubsub

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        await asyncio.sleep(0)
        return 1

    async def close(self):
        return None


class TimeoutRedis(DummyRedis):
    def __init__(self):
        super().__init__()
        self.closed = False

    async def publish(self, channel: str, payload: str) -> int:
        raise asyncio.TimeoutError

    async def close(self):
        self.closed = True
        await asyncio.sleep(0)


class ConnectionErrorRedis(DummyRedis):
    def __init__(self, exc: Exception):
        super().__init__()
        self._exc = exc
        self.closed = False

    async def publish(self, channel: str, payload: str) -> int:
        raise self._exc

    async def close(self):
        self.closed = True
        await asyncio.sleep(0)


def test_publish_serialises_payload():
    redis_client = DummyRedis()
    manager = RedisClientManager(RedisSettings(), client_factory=lambda _: redis_client)
    asyncio.run(manager.init_pool())

    pubsub = PubSubChannel(manager)
    asyncio.run(pubsub.publish("orders", {"id": 1, "status": "created"}))

    channel, payload = redis_client.published[0]
    assert channel == "orders"
    assert json.loads(payload) == {"id": 1, "status": "created"}


def test_listen_yields_decoded_messages():
    messages = [
        {"type": "subscribe"},
        {"type": "message", "data": json.dumps({"foo": "bar"})},
    ]
    dummy_pubsub = DummyPubSub(messages)

    class DummyRedisWithPubSub(DummyRedis):
        def pubsub(self):
            return dummy_pubsub

    redis_client = DummyRedisWithPubSub()
    manager = RedisClientManager(RedisSettings(), client_factory=lambda _: redis_client)
    asyncio.run(manager.init_pool())

    pubsub_channel = PubSubChannel(manager)
    async def _consume():
        listener = await pubsub_channel.listen("events")
        results = []
        async for item in listener:
            results.append(item)
            break
        await listener.aclose()
        return results

    results = asyncio.run(_consume())

    assert results == [{"foo": "bar"}]
    assert dummy_pubsub.unsubscribed == ["events"]
    assert dummy_pubsub.closed is True


def test_publish_logs_truncated_payload(caplog):
    redis_client = DummyRedis()
    manager = RedisClientManager(RedisSettings(), client_factory=lambda _: redis_client)
    asyncio.run(manager.init_pool())

    pubsub = PubSubChannel(manager)
    caplog.set_level(logging.DEBUG)

    long_payload = {"data": "x" * 200}
    asyncio.run(pubsub.publish("orders", long_payload))

    log_messages = [record.getMessage() for record in caplog.records]
    assert any("Publishing to channel orders payload:" in message for message in log_messages)

    truncated_messages = [
        message
        for message in log_messages
        if "Publishing to channel orders payload:" in message
    ]
    assert truncated_messages, "Expected truncated log entry to be recorded"

    for message in truncated_messages:
        logged_payload = message.split("payload: ", 1)[1]
        assert len(logged_payload) <= 100
        assert logged_payload.endswith("...")


def test_publish_retries_after_timeout_and_reconnects():
    timeout_client = TimeoutRedis()
    success_client = DummyRedis()
    clients = iter([timeout_client, success_client])

    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: next(clients)
    )
    asyncio.run(manager.init_pool())

    pubsub = PubSubChannel(manager)
    result = asyncio.run(pubsub.publish("orders", {"id": 42}))

    assert result == 1
    assert timeout_client.closed is True
    assert len(success_client.published) == 1
    channel, payload = success_client.published[0]
    assert channel == "orders"
    assert json.loads(payload) == {"id": 42}


def test_publish_retries_after_connection_error(monkeypatch):
    class DummyRedisExceptions:
        class RedisError(Exception):
            pass

        class TimeoutError(RedisError):
            pass

        class ConnectionError(RedisError):
            pass

    monkeypatch.setattr(
        "src.redis_client.pubsub.redis_exceptions", DummyRedisExceptions, raising=False
    )

    error = DummyRedisExceptions.RedisError("Buffer is closed")
    failing_client = ConnectionErrorRedis(error)
    success_client = DummyRedis()
    clients = iter([failing_client, success_client])

    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: next(clients)
    )
    asyncio.run(manager.init_pool())

    pubsub = PubSubChannel(manager)
    result = asyncio.run(pubsub.publish("orders", {"id": 7}))

    assert result == 1
    assert failing_client.closed is True
    assert len(success_client.published) == 1
    channel, payload = success_client.published[0]
    assert channel == "orders"
    assert json.loads(payload) == {"id": 7}
