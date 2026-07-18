from __future__ import annotations

from typing import Any

import pytest

from ati_shared_sdk.common.service_clients import (
    DiscoveredServiceClientBootstrap,
    DiscoveredServiceClientSpec,
)
from ati_shared_sdk.shared.service_config import ServiceConfigResolver


class _State:
    pass


class _RedisManager:
    def __init__(self) -> None:
        self.connected = False
        self.ensure_calls = 0

    async def ensure_connected(self) -> bool:
        self.ensure_calls += 1
        return self.connected

    async def get_client(self) -> object:
        return object()


class _Client:
    def __init__(self, resolver: ServiceConfigResolver) -> None:
        self.resolver = resolver
        self.bound = None

    def set_base_url_resolver(self, resolver: Any) -> None:
        self.bound = resolver


class _Discovery:
    async def get_service(self, _name: str) -> None:
        return None


@pytest.mark.asyncio
async def test_discovered_service_client_bootstrap_recovers_after_redis_connects() -> None:
    state = _State()
    manager = _RedisManager()
    updates: list[tuple[object, dict[str, object], dict[str, ServiceConfigResolver]]] = []

    def _factory(resolver: ServiceConfigResolver) -> _Client:
        return _Client(resolver)

    def _on_update(discovery, clients, resolvers) -> None:
        updates.append((discovery, dict(clients), dict(resolvers)))

    bootstrap = DiscoveredServiceClientBootstrap(
        redis_manager=manager,  # type: ignore[arg-type]
        app_state=state,
        specs=(
            DiscoveredServiceClientSpec(
                service_name="market-data",
                state_attr="market_data_client",
                factory=_factory,
                channel_prefix="md.",
                channels={"latest_price": "market.price.latest"},
            ),
        ),
        on_update=_on_update,
    )

    assert await bootstrap.ensure_once() is False
    assert not hasattr(state, "market_data_client")

    manager.connected = True

    assert await bootstrap.ensure_once() is True
    assert hasattr(state, "service_discovery")
    assert isinstance(state.market_data_client, _Client)
    assert state.market_data_client.resolver.endpoint is not None
    assert state.market_data_client.resolver.current.redis.channel_prefix == "md."
    assert (
        state.market_data_client.resolver.current.redis.channels["latest_price"]
        == "market.price.latest"
    )
    assert state.market_data_client_resolver is state.market_data_client.resolver
    assert updates


@pytest.mark.asyncio
async def test_discovered_service_client_bootstrap_uses_existing_discovery() -> None:
    state = _State()
    discovery = _Discovery()

    bootstrap = DiscoveredServiceClientBootstrap(
        redis_manager=None,
        app_state=state,
        discovery=discovery,  # type: ignore[arg-type]
        specs=(
            DiscoveredServiceClientSpec(
                service_name="orders",
                state_attr="orders_client",
                factory=_Client,
            ),
        ),
    )

    assert await bootstrap.ensure_once() is True
    assert state.service_discovery is discovery
    assert isinstance(state.orders_client, _Client)


@pytest.mark.asyncio
async def test_discovered_service_client_bootstrap_preserves_explicit_base_url() -> None:
    state = _State()
    discovery = _Discovery()

    bootstrap = DiscoveredServiceClientBootstrap(
        redis_manager=None,
        app_state=state,
        discovery=discovery,  # type: ignore[arg-type]
        specs=(
            DiscoveredServiceClientSpec(
                service_name="market-data",
                state_attr="market_data_client",
                factory=_Client,
                explicit_base_url="http://market-data-service:8102",
            ),
        ),
    )

    assert await bootstrap.ensure_once() is True
    assert isinstance(state.market_data_client, _Client)
    assert (
        state.market_data_client.resolver.current.base_url
        == "http://market-data-service:8102"
    )
