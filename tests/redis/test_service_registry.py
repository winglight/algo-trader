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


class FlakyRedisClient(DummyRedisClient):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = max(0, failures)
        self.attempts = 0

    async def hset(self, key: str, field: str, value: str) -> None:
        self.attempts += 1
        if self.attempts <= self.failures:
            await asyncio.sleep(0)
            raise RuntimeError("transient failure")
        await super().hset(key, field, value)


class PermanentFailureClient(DummyRedisClient):
    def __init__(self) -> None:
        super().__init__()
        self.attempts = 0

    async def hset(self, key: str, field: str, value: str) -> None:
        self.attempts += 1
        await asyncio.sleep(0)
        raise RuntimeError("unavailable")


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


def test_registration_retries_until_success() -> None:
    dummy_client = FlakyRedisClient(failures=2)
    manager = DummyManager(dummy_client)
    config = ServiceRegistrationConfig(
        name="optimizer",
        registry_key="services:registry",
        host="127.0.0.1",
        port=8010,
        heartbeat_interval=0,
    )

    async def scenario() -> None:
        registrar = ServiceRegistrar(
            manager,
            config,
            retry_initial_delay=0.01,
            retry_max_delay=0.02,
            retry_multiplier=1.0,
            retry_jitter=0.0,
        )
        await registrar.start()
        await registrar.stop()

    asyncio.run(scenario())

    assert dummy_client.attempts == 3
    assert dummy_client.hdel_calls == [("services:registry", "optimizer")]


def test_stop_cancels_pending_registration() -> None:
    dummy_client = PermanentFailureClient()
    manager = DummyManager(dummy_client)
    config = ServiceRegistrationConfig(
        name="risk",
        registry_key="services:registry",
        host="127.0.0.1",
        port=8020,
        heartbeat_interval=5.0,
    )

    async def scenario() -> None:
        registrar = ServiceRegistrar(
            manager,
            config,
            retry_initial_delay=0.05,
            retry_max_delay=0.05,
            retry_multiplier=1.0,
            retry_jitter=0.0,
        )
        start_task = asyncio.create_task(registrar.start())
        await asyncio.sleep(0.06)
        await registrar.stop()
        await asyncio.wait_for(start_task, timeout=1.0)

    asyncio.run(scenario())

    assert dummy_client.attempts >= 1
    assert dummy_client.hdel_calls == [("services:registry", "risk")]
