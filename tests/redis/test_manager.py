from __future__ import annotations

import asyncio
from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings


class DummyRedis:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self.ping_calls = 0

    async def ping(self):
        self.ping_calls += 1
        await asyncio.sleep(0)
        return True

    async def close(self):
        self.closed = True
        await asyncio.sleep(0)


def test_init_pool_creates_client_once():
    settings = RedisSettings(host="redis", port=6380, db=2, decode_responses=True)

    created_clients: list[DummyRedis] = []

    def factory(kwargs):
        client = DummyRedis(**kwargs)
        created_clients.append(client)
        return client

    manager = RedisClientManager(settings, client_factory=factory)

    async def _runner():
        client_a = await manager.init_pool()
        client_b = await manager.get_client()
        return client_a, client_b

    client_a, client_b = asyncio.run(_runner())

    assert client_a is client_b is created_clients[0]
    assert created_clients[0].kwargs["host"] == "redis"
    assert created_clients[0].kwargs["db"] == 2
    assert "socket_timeout" not in created_clients[0].kwargs
    assert created_clients[0].ping_calls == 1


def test_close_resets_cached_client():
    manager = RedisClientManager(RedisSettings(), client_factory=lambda kwargs: DummyRedis(**kwargs))

    async def _runner():
        client = await manager.get_client()
        await manager.close()
        return client

    client = asyncio.run(_runner())

    assert client.closed is True
    assert len(manager._client_states) == 0


def test_clients_are_scoped_to_event_loop():
    manager = RedisClientManager(RedisSettings(), client_factory=lambda kwargs: DummyRedis(**kwargs))

    async def _runner():
        return await manager.get_client()

    client_a = asyncio.run(_runner())
    client_b = asyncio.run(_runner())

    assert client_a is not client_b
    assert client_a.closed is False
    assert client_b.closed is False


def test_client_kwargs_include_socket_timeout_when_configured():
    settings = RedisSettings(socket_timeout=2.5)

    kwargs = settings.client_kwargs()

    assert kwargs["socket_timeout"] == 2.5
