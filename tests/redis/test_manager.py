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

    client_a = asyncio.run(manager.init_pool())
    client_b = asyncio.run(manager.get_client())

    assert client_a is client_b is created_clients[0]
    assert created_clients[0].kwargs["host"] == "redis"
    assert created_clients[0].kwargs["db"] == 2
    assert "socket_timeout" not in created_clients[0].kwargs
    assert created_clients[0].ping_calls == 1


def test_close_resets_cached_client():
    manager = RedisClientManager(RedisSettings(), client_factory=lambda kwargs: DummyRedis(**kwargs))

    client = asyncio.run(manager.get_client())
    asyncio.run(manager.close())

    assert client.closed is True
    assert manager._client is None


def test_client_kwargs_include_socket_timeout_when_configured():
    settings = RedisSettings(socket_timeout=2.5)

    kwargs = settings.client_kwargs()

    assert kwargs["socket_timeout"] == 2.5
