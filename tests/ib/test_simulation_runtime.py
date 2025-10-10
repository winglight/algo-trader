from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from ib import (
    ConnectionState,
    GatewayEndpoint,
    IBReconnectPolicy,
    IBServiceClient,
    SessionRegistry,
)

_HELPERS_DIR = Path(__file__).resolve().parent
if str(_HELPERS_DIR) not in sys.path:
    sys.path.append(str(_HELPERS_DIR))

from helpers import FakeGatewayBehaviour, build_settings, create_manager, wait_for  # noqa: E402


def test_simulated_concurrent_sessions() -> None:
    asyncio.run(_test_simulated_concurrent_sessions())


async def _test_simulated_concurrent_sessions() -> None:
    behaviour = FakeGatewayBehaviour(failures={"gw-primary": 0})
    settings = build_settings(hosts=[GatewayEndpoint(host="gw-primary", port=4001)])
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    client = IBServiceClient(
        manager,
        owner="orders",
        default_scope="execution",
        default_metadata={"service": "orders"},
        connect_timeout=0.2,
    )

    await client.ensure_connection()
    await wait_for(lambda: manager.state == ConnectionState.READY, timeout=1.0)

    async def run_job(index: int) -> tuple[int, int]:
        async def handler(session):
            await asyncio.sleep(0.02)
            return session.lease.client_id

        client_id = await client.execute(
            handler,
            scope=f"execution-{index}",
            metadata={"job": str(index)},
        )
        return index, client_id

    results = await asyncio.gather(*(run_job(i) for i in range(6)))

    seen_ids = {client_id for _, client_id in results}
    assert len(seen_ids) == len(results)
    assert list(registry.active_leases()) == []

    history = registry.history()
    assert any(event.state == ConnectionState.READY for event in history)

    await manager.stop()


def test_simulated_failover_between_hosts() -> None:
    asyncio.run(_test_simulated_failover_between_hosts())


async def _test_simulated_failover_between_hosts() -> None:
    behaviour = FakeGatewayBehaviour(failures={"gw-primary": 0, "gw-backup": 0})
    settings = build_settings(
        hosts=[
            GatewayEndpoint(host="gw-primary", port=4001),
            GatewayEndpoint(host="gw-backup", port=4002),
        ],
        reconnect=IBReconnectPolicy(enabled=True, max_attempts=3, backoff_initial=0.01, backoff_max=0.05),
    )
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    client = IBServiceClient(
        manager,
        owner="market-data",
        default_scope="subscription",
        default_metadata={"service": "md"},
        connect_timeout=0.2,
    )

    await client.ensure_connection()
    await wait_for(lambda: manager.state == ConnectionState.READY, timeout=1.0)
    assert manager.current_endpoint is not None
    assert manager.current_endpoint.host == "gw-primary"

    async def sample_call(scope: str) -> str:
        async def handler(session):
            await asyncio.sleep(0.01)
            return session.client.host

        return await client.execute(handler, scope=scope, metadata={"scope": scope})

    # Warm-up call on the primary gateway.
    primary_host = await sample_call("warmup")
    assert primary_host == "gw-primary"

    # Simulate the primary gateway going offline before reconnecting.
    behaviour.failures["gw-primary"] = -1
    manager.notify_disconnect()

    await wait_for(
        lambda: (
            manager.state == ConnectionState.READY
            and manager.current_endpoint is not None
            and manager.current_endpoint.host == "gw-backup"
        ),
        timeout=1.0,
    )

    endpoint = manager.current_endpoint
    assert endpoint is not None
    assert endpoint.host == "gw-backup"

    # Ensure subsequent calls use the backup gateway.
    results = [await sample_call(f"post-{i}") for i in range(3)]
    assert all(host == "gw-backup" for host in results)
    assert list(registry.active_leases()) == []

    history = registry.history()
    assert any(
        event.host == "gw-primary" and event.state == ConnectionState.FAILED for event in history
    )
    assert any(
        event.host == "gw-backup" and event.state == ConnectionState.READY for event in history
    )
    assert any(event.state == ConnectionState.RECONNECTING for event in history)

    await manager.stop()
