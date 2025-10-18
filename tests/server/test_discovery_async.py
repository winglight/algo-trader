"""Async integration tests for Redis-backed service discovery."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.discovery import RedisServiceDiscovery, ServiceDiscoveryError


@pytest.mark.asyncio
async def test_redis_service_discovery_parses_metadata() -> None:
    """Ensure Redis payloads are normalised into ``ServiceInstance`` records."""

    redis_client = AsyncMock()
    payload = {
        "url": "https://risk.example/api",
        "status": "online",
        "updated_at": "2024-05-01T12:00:00Z",
        "metadata": {
            "restart_mode": "docker",
            "docker_container": "risk-service",
            "docker_host": "tcp://docker.example:2375",
        },
    }
    redis_client.hget.return_value = json.dumps(payload).encode("utf-8")

    manager = AsyncMock()
    manager.get_client.return_value = redis_client

    discovery = RedisServiceDiscovery(manager, registry_key="services:test")
    instance = await discovery.get_service("risk")

    assert instance is not None, "expected a service instance to be returned"
    assert instance.url == "https://risk.example/api"
    assert instance.status == "online"
    assert instance.updated_at == "2024-05-01T12:00:00Z"
    assert instance.metadata == {
        "restart_mode": "docker",
        "docker_container": "risk-service",
        "docker_host": "tcp://docker.example:2375",
    }

    redis_client.hget.assert_awaited_once_with("services:test", "risk")


@pytest.mark.asyncio
async def test_redis_service_discovery_invalid_json_raises() -> None:
    """Invalid JSON payloads should surface a ``ServiceDiscoveryError``."""

    redis_client = AsyncMock()
    redis_client.hget.return_value = b"{not valid json}"

    manager = AsyncMock()
    manager.get_client.return_value = redis_client

    discovery = RedisServiceDiscovery(manager)

    with pytest.raises(ServiceDiscoveryError):
        await discovery.get_service("orders")

    redis_client.hget.assert_awaited_once()


@pytest.mark.asyncio
async def test_redis_service_discovery_constructs_url_from_host() -> None:
    """Fallback host/port entries should produce a usable service URL."""

    redis_client = AsyncMock()
    payload: dict[str, Any] = {
        "host": "strategy.internal",
        "port": 8081,
        "status": "degraded",
        "metadata": {"restart_mode": "command", "command": "./restart-strategy"},
    }
    redis_client.hget.return_value = json.dumps(payload)

    manager = AsyncMock()
    manager.get_client.return_value = redis_client

    discovery = RedisServiceDiscovery(manager)
    instance = await discovery.get_service("strategy")

    assert instance is not None
    assert instance.url == "http://strategy.internal:8081"
    assert instance.status == "degraded"
    assert instance.metadata == {
        "restart_mode": "command",
        "command": "./restart-strategy",
    }

    redis_client.hget.assert_awaited_once_with("services:registry", "strategy")
