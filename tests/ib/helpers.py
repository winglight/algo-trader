from __future__ import annotations

import asyncio
from dataclasses import dataclass

from ib import (
    GatewayEndpoint,
    GatewaySettings,
    IBAccountSettings,
    IBReconnectPolicy,
    IBSettings,
    SessionRegistry,
)


@dataclass
class FakeGatewayBehaviour:
    failures: dict[str, int]

    def should_fail(self, host: str) -> bool:
        remaining = self.failures.get(host, 0)
        if remaining == -1:
            return True
        if remaining > 0:
            self.failures[host] = remaining - 1
            return True
        return False


class FakeIBClient:
    def __init__(self, behaviour: FakeGatewayBehaviour) -> None:
        self._behaviour = behaviour
        self._connected = False
        self.host: str | None = None
        self.port: int | None = None

    async def connect(
        self, host: str, port: int, client_id: int, timeout: float | None = None
    ) -> None:
        if self._behaviour.should_fail(host):
            raise RuntimeError(f"gateway {host}:{port} unavailable")
        self._connected = True
        self.host = host
        self.port = port

    async def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected


def build_settings(
    *, hosts: list[GatewayEndpoint], reconnect: IBReconnectPolicy | None = None
) -> IBSettings:
    return IBSettings(
        environment="paper",
        gateway=GatewaySettings(
            hosts=hosts,
            client_id_base=9000,
            connect_timeout=0.1,
            read_timeout=0.1,
        ),
        account=IBAccountSettings(username="user", password="pass"),
        reconnect=(
            reconnect
            or IBReconnectPolicy(
                enabled=True, max_attempts=5, backoff_initial=0.05, backoff_max=0.2
            )
        ),
    )


async def wait_for(predicate, *, timeout: float = 1.0) -> None:
    end = asyncio.get_event_loop().time() + timeout
    while True:
        if predicate():
            return
        if asyncio.get_event_loop().time() > end:
            raise TimeoutError("Condition was not met within timeout")
        await asyncio.sleep(0.01)


def create_manager(
    settings: IBSettings, behaviour: FakeGatewayBehaviour, registry: SessionRegistry
):
    from ib import IBConnectionManager

    def factory() -> FakeIBClient:
        return FakeIBClient(behaviour)

    return IBConnectionManager(settings=settings, client_factory=factory, registry=registry)
