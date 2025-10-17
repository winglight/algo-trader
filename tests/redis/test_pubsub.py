from __future__ import annotations

import asyncio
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
        return results

    results = asyncio.run(_consume())

    assert results == [{"foo": "bar"}]
    assert dummy_pubsub.unsubscribed == ["events"]
    assert dummy_pubsub.closed is True


def test_publish_retries_after_timeout():
    class TimeoutOnceRedis(DummyRedis):
        def __init__(self):
            super().__init__()
            self._should_timeout = True
            self.closed = False

        async def publish(self, channel: str, payload: str) -> int:
            if self._should_timeout:
                self._should_timeout = False
                raise asyncio.TimeoutError("timeout")
            return await super().publish(channel, payload)

        async def close(self):
            self.closed = True
            await asyncio.sleep(0)
            await super().close()

    first_client = TimeoutOnceRedis()
    second_client = DummyRedis()
    clients = [first_client, second_client]

    def factory(_: dict[str, Any]) -> DummyRedis:
        return clients.pop(0)

    manager = RedisClientManager(RedisSettings(), client_factory=factory)
    asyncio.run(manager.init_pool())

    pubsub = PubSubChannel(manager)
    result = asyncio.run(pubsub.publish("orders", {"id": 42}))

    assert result == 1
    assert first_client.closed is True
    assert len(second_client.published) == 1
    channel, payload = second_client.published[0]
    assert channel == "orders"
    assert json.loads(payload) == {"id": 42}
