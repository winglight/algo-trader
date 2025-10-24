from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from src.data_layer.redis_manager import _RedisEventBus
from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.settings import RedisSettings

from tests.data_layer.test_redis_manager import _LoopAwareRedisClient


@pytest.mark.anyio
async def test_event_bus_cleanup_on_secondary_loop(caplog, anyio_backend) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Redis event bus tests require asyncio backend")

    caplog.set_level(logging.ERROR)

    created_clients: list[_LoopAwareRedisClient] = []

    def _factory(_: dict[str, Any]) -> _LoopAwareRedisClient:
        loop = asyncio.get_running_loop()
        client = _LoopAwareRedisClient(loop)
        created_clients.append(client)
        return client

    settings = RedisSettings()
    redis_manager = RedisClientManager(settings, client_factory=_factory)
    channel = PubSubChannel(redis_manager)
    event_bus = _RedisEventBus(channel)

    received: list[str] = []

    def _callback(envelope) -> None:
        received.append(envelope.payload.get("symbol"))

    async def _await_messages(expected: int) -> None:
        while len(received) < expected:
            await asyncio.sleep(0.01)

    async def _await_new_pubsub(seen: set[int]) -> tuple[_LoopAwareRedisClient, Any]:
        while True:
            for client in created_clients:
                for candidate in client.pubsub_instances:
                    identifier = id(candidate)
                    if identifier not in seen:
                        seen.add(identifier)
                        return client, candidate
            await asyncio.sleep(0.01)

    seen_pubsubs: set[int] = set()
    for index in range(3):
        token = event_bus.subscribe("events.*", _callback)
        await asyncio.sleep(0.05)
        client, pubsub = await asyncio.wait_for(
            _await_new_pubsub(seen_pubsubs), timeout=1
        )
        payload = {
            "type": "pmessage",
            "channel": "events.foo",
            "data": json.dumps({"symbol": f"ES{index}"}),
        }
        future = asyncio.run_coroutine_threadsafe(pubsub.queue.put(payload), pubsub.loop)
        future.result(timeout=1)
        await asyncio.wait_for(_await_messages(index + 1), timeout=1)

        event_bus.unsubscribe(token)
        await asyncio.sleep(0.05)

    assert received == ["ES0", "ES1", "ES2"]
    assert not any(
        record.levelno >= logging.ERROR and "RuntimeError" in record.getMessage()
        for record in caplog.records
    )

    event_bus.close()

    assert created_clients
    assert any(client.close_calls for client in created_clients)
    for client in created_clients:
        if client.close_calls:
            assert all(call is client.loop for call in client.close_calls)
