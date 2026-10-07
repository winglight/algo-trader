import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ati_shared_sdk.common.discovery import ServiceDiscovery, ServiceInstance
from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.service_clients import DiscoveredServiceClientBootstrap
from src.risk_service import application
from src.risk_service.config import RiskServiceSettings
from src.risk_service.resources import RiskServiceResources


@pytest.mark.parametrize("mode", ["discovered", "no-token", "injected", "database-factory"])
def test_account_client_discovery_is_lazy_and_lifetime_ownership_is_explicit(monkeypatch, mode):
    monkeypatch.setattr(application, "build_audit_reporter_from_env", lambda *args, **kwargs: None)
    legacy = MagicMock(startup=AsyncMock(), shutdown=AsyncMock())
    monkeypatch.setattr(application, "RiskService", lambda *args, **kwargs: legacy)
    hydrate = AsyncMock()
    monkeypatch.setattr(application, "_hydrate_positions_from_account", hydrate)
    class Discovery(ServiceDiscovery):
        async def get_service(self, name):
            return ServiceInstance(name="account", url="http://account") if name == "account" else None
    bootstraps = []
    def bootstrap(**kwargs):
        kwargs["discovery"] = Discovery()
        value = DiscoveredServiceClientBootstrap(**kwargs)
        bootstraps.append(value)
        return value
    monkeypatch.setattr(application, "DiscoveredServiceClientBootstrap", bootstrap)
    clients = []
    def factory(*args, **kwargs):
        value = OptionAccountClient(*args, **kwargs)
        value.snapshot = AsyncMock()
        value.aclose = AsyncMock(wraps=value.aclose)
        clients.append(value)
        return value
    monkeypatch.setattr(application, "OptionAccountClient", factory)
    async def scenario():
        injected = SimpleNamespace(snapshot=AsyncMock(), aclose=AsyncMock()) if mode == "injected" else None
        session_factory = MagicMock(side_effect=AssertionError("Startup must not read admission tables"))
        db = SimpleNamespace(session_factory=lambda: session_factory, dispose=AsyncMock())
        repository = application.RiskRuleRepository(session_factory) if mode != "database-factory" else None
        resources = RiskServiceResources(repository=repository, database_factory=(lambda: db) if repository is None else None,
            exposure_account_evidence=injected, options_service_tokens={} if mode == "no-token" else {"risk": "r" * 32})
        instance = application.create_app(RiskServiceSettings(service_registry_enabled=False, orders_rest_base_url=None), resources)
        assert instance.state.exposure_service is None
        async with instance.router.lifespan_context(instance):
            service = instance.state.exposure_service
            assert service.repository.sessions is session_factory
            assert not service.certified_sources
            session_factory.assert_not_called()
            if mode in {"discovered", "database-factory"}:
                assert service.account is clients[0]
                assert clients[0]._token == "r" * 32
                assert await clients[0]._path("/internal/options/v1/accounts/paper/snapshots") == "http://account/internal/options/v1/accounts/paper/snapshots"
                clients[0].snapshot.assert_not_awaited()
                assert len(bootstraps[0].clients) == 5
            else:
                assert not clients and service.account is injected
                assert len(bootstraps[0].clients) == 4
        assert instance.state.exposure_service is None and instance.state.exposure_account_evidence is None
        if clients:
            clients[0].aclose.assert_awaited_once()
            assert clients[0]._client.is_closed
        if injected: injected.aclose.assert_not_awaited()
        if mode == "database-factory": db.dispose.assert_awaited_once()
        legacy.startup.assert_awaited_once()
        legacy.shutdown.assert_awaited_once()
    asyncio.run(scenario())
