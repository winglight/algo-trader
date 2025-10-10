from __future__ import annotations

import asyncio

from pathlib import Path
import sys

from ib import ConnectionState, GatewayEndpoint, IBReconnectPolicy, SessionRegistry

_HELPERS_DIR = Path(__file__).resolve().parent
if str(_HELPERS_DIR) not in sys.path:
    sys.path.append(str(_HELPERS_DIR))

from helpers import FakeGatewayBehaviour, build_settings, create_manager, wait_for


def test_connection_manager_connects_and_reconnects() -> None:
    asyncio.run(_test_connection_manager_connects_and_reconnects())


async def _test_connection_manager_connects_and_reconnects() -> None:
    behaviour = FakeGatewayBehaviour(failures={})
    settings = build_settings(hosts=[GatewayEndpoint(host="gw", port=4001)])
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    transitions: list[ConnectionState] = []
    manager.add_state_listener(lambda _prev, new: transitions.append(new))

    await manager.start()
    await wait_for(lambda: manager.state == ConnectionState.READY)

    manager.notify_disconnect()
    await wait_for(lambda: transitions.count(ConnectionState.READY) >= 2)

    await manager.stop()
    assert manager.state == ConnectionState.STOPPED

    history = list(registry.history())
    ready_events = [event for event in history if event.state == ConnectionState.READY]
    assert len(ready_events) >= 2


def test_connection_manager_failover_between_hosts() -> None:
    asyncio.run(_test_connection_manager_failover_between_hosts())


async def _test_connection_manager_failover_between_hosts() -> None:
    behaviour = FakeGatewayBehaviour(failures={"gw-primary": -1})  # always fail primary host
    settings = build_settings(
        hosts=[
            GatewayEndpoint(host="gw-primary", port=4001, priority=1),
            GatewayEndpoint(host="gw-secondary", port=4002, priority=2),
        ]
    )
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    await manager.start()

    await wait_for(lambda: manager.state == ConnectionState.READY and manager.current_endpoint is not None)
    assert manager.current_endpoint is not None
    assert manager.current_endpoint.host == "gw-secondary"

    await manager.stop()

    failure_events = [event for event in registry.history() if event.state == ConnectionState.FAILED]
    assert failure_events  # records the failed primary attempts


def test_connection_manager_marks_failed_after_max_attempts() -> None:
    asyncio.run(_test_connection_manager_marks_failed_after_max_attempts())


async def _test_connection_manager_marks_failed_after_max_attempts() -> None:
    behaviour = FakeGatewayBehaviour(failures={"gw1": -1, "gw2": -1})
    settings = build_settings(
        hosts=[
            GatewayEndpoint(host="gw1", port=4001, priority=1),
            GatewayEndpoint(host="gw2", port=4002, priority=2),
        ],
        reconnect=IBReconnectPolicy(enabled=True, max_attempts=2, backoff_initial=0.01, backoff_max=0.02),
    )
    registry = SessionRegistry(client_id_base=settings.gateway.client_id_base)

    manager = create_manager(settings, behaviour, registry)
    await manager.start()

    await wait_for(lambda: manager.state == ConnectionState.FAILED)
    await manager.stop()
