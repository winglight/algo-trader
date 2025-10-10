from __future__ import annotations

import asyncio

import sys
from pathlib import Path

import pytest

from ib import (
    GatewayEndpoint,
    GatewayUnavailableError,
    IBReconnectPolicy,
    IBServiceClient,
    SessionRegistry,
)

_HELPERS_DIR = Path(__file__).resolve().parent
if str(_HELPERS_DIR) not in sys.path:
    sys.path.append(str(_HELPERS_DIR))

from helpers import FakeGatewayBehaviour, build_settings, create_manager


def test_service_client_acquire_context() -> None:
    asyncio.run(_test_service_client_acquire_context())


async def _test_service_client_acquire_context() -> None:
    behaviour = FakeGatewayBehaviour(failures={})
    settings = build_settings(hosts=[GatewayEndpoint(host="gw", port=4001)])
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    client = IBServiceClient(
        manager,
        owner="orders",
        default_scope="execution",
        default_metadata={"service": "orders"},
    )

    async with client.acquire(metadata={"strategy": "alpha"}) as session:
        assert session.client.is_connected()
        assert session.lease.owner == "orders"
        assert session.lease.scope == "execution"
        assert session.lease.metadata is not None
        assert session.lease.metadata["service"] == "orders"
        assert session.lease.metadata["strategy"] == "alpha"

    assert list(registry.active_leases()) == []
    await manager.stop()


def test_service_client_execute_returns_handler_result() -> None:
    asyncio.run(_test_service_client_execute_returns_handler_result())


async def _test_service_client_execute_returns_handler_result() -> None:
    behaviour = FakeGatewayBehaviour(failures={})
    settings = build_settings(hosts=[GatewayEndpoint(host="gw", port=4001)])
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    client = IBServiceClient(
        manager,
        owner="market-data",
        default_scope="subscription",
        default_metadata={"service": "md"},
    )

    async def handler(session):
        assert session.client.is_connected()
        return session.lease.metadata

    metadata = {"channel": "depth"}
    result = await client.execute(handler, metadata=metadata)

    assert result == {"service": "md", "channel": "depth"}
    assert list(registry.active_leases()) == []
    await manager.stop()


def test_service_client_raises_when_gateway_unavailable() -> None:
    asyncio.run(_test_service_client_raises_when_gateway_unavailable())


async def _test_service_client_raises_when_gateway_unavailable() -> None:
    behaviour = FakeGatewayBehaviour(failures={"gw": -1})
    settings = build_settings(
        hosts=[GatewayEndpoint(host="gw", port=4001)],
        reconnect=IBReconnectPolicy(enabled=True, max_attempts=1, backoff_initial=0.01, backoff_max=0.02),
    )
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    client = IBServiceClient(manager, owner="orders", default_scope="execution", connect_timeout=0.1)

    async def handler(_session):
        return True

    with pytest.raises(GatewayUnavailableError):
        await client.execute(handler)

    await manager.stop()
