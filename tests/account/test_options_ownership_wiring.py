import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.discovery import ServiceDiscovery, ServiceInstance
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.service_clients import DiscoveredServiceClientBootstrap
from src.account import application
from src.account.config import AccountServiceSettings
from src.account.resources import AccountServiceResources


@pytest.mark.parametrize("mode", ["discovered", "no-token", "injected"])
def test_application_discovers_ownership_lazily_preserves_injection_and_closes_owned_client(monkeypatch, mode):
    monkeypatch.setenv("ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER", "false")
    monkeypatch.setattr(application, "build_audit_reporter_from_env", lambda *args, **kwargs: None)
    legacy = SimpleNamespace(startup=AsyncMock(), shutdown=AsyncMock(), configure_market_data_helper=lambda *args, **kwargs: None)
    monkeypatch.setattr(application, "AccountDataService", lambda *args, **kwargs: legacy)
    class Discovery(ServiceDiscovery):
        async def get_service(self, name):
            return ServiceInstance(name="orders", url="http://orders") if name == "orders" else None
    bootstraps = []
    def bootstrap(**kwargs):
        value = DiscoveredServiceClientBootstrap(discovery=Discovery(), **kwargs)
        bootstraps.append(value)
        return value
    monkeypatch.setattr(application, "DiscoveredServiceClientBootstrap", bootstrap)
    clients = []
    # Use the real client, whose construction and discovery do not issue HTTP.
    def factory(*args, **kwargs):
        value = OptionOrdersClient(*args, **kwargs)
        value.option_ownership = AsyncMock()
        value.aclose = AsyncMock(wraps=value.aclose)
        clients.append(value)
        return value
    monkeypatch.setattr(application, "OptionOrdersClient", factory)
    async def scenario():
        injected = SimpleNamespace(option_ownership=AsyncMock(), close=AsyncMock()) if mode == "injected" else None
        resources = AccountServiceResources(option_account_repository=SimpleNamespace(), option_broker_evidence=SimpleNamespace(),
            option_orders_ownership=injected, options_service_tokens={} if mode == "no-token" else {"account": "a" * 32})
        instance = application.create_app(AccountServiceSettings(service_registry_enabled=False), resources)
        assert instance.state.option_account_service.orders is injected
        async with instance.router.lifespan_context(instance):
            if mode == "discovered":
                assert instance.state.option_account_service.orders is clients[0]
                assert resources.option_orders_ownership is clients[0]
                assert clients[0]._token == "a" * 32
                assert await clients[0]._path("/internal/options/v1/ownership") == "http://orders/internal/options/v1/ownership"
                clients[0].option_ownership.assert_not_awaited()
                assert len(bootstraps[0].clients) == 2
            else:
                assert not clients and instance.state.option_account_service.orders is injected
        if clients:
            clients[0].aclose.assert_awaited_once()
            assert clients[0]._client.is_closed
        if injected: injected.close.assert_not_awaited()
        legacy.startup.assert_awaited_once()
        legacy.shutdown.assert_awaited_once()
    asyncio.run(scenario())
