from __future__ import annotations

import asyncio
import json
from typing import Any

from src.redis_client.service_registry import (
    ServiceRegistrationConfig,
    ServiceRegistrar,
)


class DummyRedisClient:
    def __init__(self) -> None:
        self.hset_calls: list[tuple[str, str, str]] = []
        self.hdel_calls: list[tuple[str, str]] = []

    async def hset(self, key: str, field: str, value: str) -> None:
        self.hset_calls.append((key, field, value))
        await asyncio.sleep(0)

    async def hdel(self, key: str, field: str) -> None:
        self.hdel_calls.append((key, field))
        await asyncio.sleep(0)


class DummyManager:
    def __init__(self, client: DummyRedisClient) -> None:
        self.client = client

    async def get_client(self) -> DummyRedisClient:
        await asyncio.sleep(0)
        return self.client


def _parse_payload(value: str) -> dict[str, Any]:
    return json.loads(value)


def test_start_and_stop_without_heartbeat() -> None:
    dummy_client = DummyRedisClient()
    manager = DummyManager(dummy_client)
    config = ServiceRegistrationConfig(
        name="account",
        registry_key="services:registry",
        host="0.0.0.0",
        port=8001,
        metadata={
            "version": "1.2.3",
            "restart_mode": "docker",
            "docker_container": "account-service",
            "docker_host": "unix:///var/run/docker.sock",
            "config": {
                "rest": {"base_url": "http://0.0.0.0:8001"},
                "redis": {
                    "channel_prefix": "accounts.",
                    "channels": {
                        "account": "account.snapshots",
                        "positions": "account.positions",
                    },
                },
            },
        },
        heartbeat_interval=0,
    )

    async def scenario() -> None:
        registrar = ServiceRegistrar(manager, config)

        await registrar.start()
        assert len(dummy_client.hset_calls) == 1
        key, field, raw_payload = dummy_client.hset_calls[0]
        assert (key, field) == ("services:registry", "account")
        payload = _parse_payload(raw_payload)
        assert payload["url"] == "http://0.0.0.0:8001"
        assert payload["status"] == "online"
        assert payload["metadata"]["version"] == "1.2.3"
        assert payload["metadata"]["config"]["rest"]["base_url"] == "http://0.0.0.0:8001"
        assert payload["metadata"]["config"]["redis"]["channel_prefix"] == "accounts."
        assert payload["metadata"]["config"]["redis"]["channels"]["account"] == "account.snapshots"
        assert payload["metadata"]["config"]["redis"]["channels"]["positions"] == "account.positions"
        assert payload["metadata"]["restart_mode"] == "docker"
        assert payload["metadata"]["docker_container"] == "account-service"
        assert payload["metadata"]["docker_host"] == "unix:///var/run/docker.sock"
        assert "updated_at" in payload
        assert registrar._task is None

        await registrar.stop()
        assert dummy_client.hdel_calls == [("services:registry", "account")]

    asyncio.run(scenario())


def test_heartbeat_refreshes_registration() -> None:
    dummy_client = DummyRedisClient()
    manager = DummyManager(dummy_client)
    config = ServiceRegistrationConfig(
        name="orders",
        registry_key="services:registry",
        host="127.0.0.1",
        port=8002,
        metadata={
            "config": {
                "redis": {
                    "channel_prefix": "orders.",
                    "channels": {"status": "orders.status"},
                }
            }
        },
        heartbeat_interval=0.01,
    )

    async def scenario() -> None:
        registrar = ServiceRegistrar(manager, config)
        await registrar.start()

        await asyncio.sleep(0.035)
        await registrar.stop()

    asyncio.run(scenario())

    assert len(dummy_client.hset_calls) >= 2
    assert dummy_client.hdel_calls == [("services:registry", "orders")]

    payloads = [_parse_payload(value) for (_, _, value) in dummy_client.hset_calls]
    assert all(entry["url"] == "http://127.0.0.1:8002" for entry in payloads)
    assert all(entry["status"] == "online" for entry in payloads)
    assert all("updated_at" in entry for entry in payloads)
    assert all(
        entry["metadata"]["config"]["redis"]["channels"]["status"] == "orders.status"
        for entry in payloads
    )
