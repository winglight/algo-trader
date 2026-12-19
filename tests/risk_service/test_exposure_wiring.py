import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ati_shared_sdk.common.discovery import ServiceDiscovery, ServiceInstance
from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.service_clients import DiscoveredServiceClientBootstrap
from src.risk_service import application
from src.risk_service.config import RiskServiceSettings
from src.risk_service.resources import RiskServiceResources


@pytest.mark.parametrize("mode", ["discovered", "no-token", "injected", "database-factory"])
def test_account_client_discovery_is_lazy_and_lifetime_ownership_is_explicit(monkeypatch, mode):
    if mode in {"discovered", "database-factory"}:
        monkeypatch.setenv("RISK_OPTIONS_ACCOUNT_POLICIES", json.dumps([dict(
            account=dict(broker="ALPACA", environment="PAPER", account_id="configured-account"),
            policy_id="configured-account-policy", revision=1, source_ref="fixture-risk-policy",
            cash_estimator_certification="PAPER_CERTIFIED", baseline_open_risk_cash="0",
            max_open_risk_cash="100", bp_limit_cash="100", as_of="2026-10-01T00:00:00Z", expires_at="2026-10-09T00:00:00Z")]))
    monkeypatch.setattr(application, "build_audit_reporter_from_env", lambda *args, **kwargs: None)
    legacy = MagicMock(stop_live_position_orders=AsyncMock(), startup=AsyncMock(), shutdown=AsyncMock())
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
                assert len(bootstraps[0].clients) == 9
                activation = instance.state.account_admission_activation
                assert isinstance(activation.orders, OptionOrdersClient)
                assert isinstance(activation.runner, BrokerRunnerClient)
                assert activation.exposure is service and activation.policies.rules[0].account.account_id == "configured-account"
                assert service.admission_policies is activation.policies
                assert service.repository.admission_policies is activation.policies
                assert service.terminal_orders is activation.orders
            else:
                assert not clients and service.account is injected
                assert len(bootstraps[0].clients) == (8 if mode == "injected" else 6)
                assert "broker_calendar_client" in bootstraps[0].clients
                assert isinstance(service.terminal_orders, OptionOrdersClient) if mode == "injected" else service.terminal_orders is None
        assert instance.state.exposure_service is None and instance.state.exposure_account_evidence is None
        if clients:
            clients[0].aclose.assert_awaited_once()
            assert clients[0]._client.is_closed
        if injected:
            injected.aclose.assert_not_awaited()
        if mode == "database-factory":
            db.dispose.assert_awaited_once()
        legacy.startup.assert_awaited_once()
        legacy.shutdown.assert_awaited_once()
    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize('blocked_phase', ['risk-startup', 'monitor-startup'])
async def test_spec_replay_waits_for_completed_lifespan_initialization(monkeypatch, blocked_phase):
    """The peer's replay calls back into this API, which cannot serve during startup."""
    from src.risk_service import spec_replay

    blocked, release, entered, leave = (asyncio.Event() for _ in range(4))
    replay_started, replay_stopped = asyncio.Event(), asyncio.Event()

    async def initialize():
        blocked.set()
        await release.wait()

    async def replay(*_args):
        replay_started.set()
        try:
            await asyncio.Future()
        finally:
            replay_stopped.set()

    monkeypatch.setattr(spec_replay, 'run_spec_replay', replay)
    monkeypatch.setattr(application, 'build_audit_reporter_from_env', lambda *args, **kwargs: None)
    legacy = MagicMock(stop_live_position_orders=AsyncMock(), startup=AsyncMock(side_effect=initialize if blocked_phase == 'risk-startup' else None),
                       shutdown=AsyncMock(), recover_market_data_subscriptions=AsyncMock())
    monkeypatch.setattr(application, 'RiskService', lambda *args, **kwargs: legacy)
    monkeypatch.setattr(application, '_hydrate_positions_from_account', AsyncMock())

    class Discovery(ServiceDiscovery):
        async def get_service(self, name):
            return None

    session_factory = MagicMock(side_effect=AssertionError('No financial table reads during this lifecycle test'))
    monitor = SimpleNamespace(start=AsyncMock(side_effect=initialize if blocked_phase == 'monitor-startup' else None),
                              stop=AsyncMock())
    resources = RiskServiceResources(repository=application.RiskRuleRepository(session_factory),
        service_discovery=Discovery(), monitor=monitor, options_service_tokens={})
    instance = application.create_app(RiskServiceSettings(service_registry_enabled=False), resources)

    async def lifespan():
        async with instance.router.lifespan_context(instance):
            entered.set()
            await leave.wait()

    task = asyncio.create_task(lifespan())
    try:
        async with asyncio.timeout(2):
            await blocked.wait()
            # Let already scheduled tasks run while startup remains blocked.
            await asyncio.sleep(0)
            assert not replay_started.is_set(), 'Replay must not race Risk startup and call an unserved API'
            assert not entered.is_set()
            release.set()
            await entered.wait()
            await replay_started.wait()
        session_factory.assert_not_called()
    finally:
        release.set()
        leave.set()
        await task
    assert replay_stopped.is_set(), 'The lifecycle must still cancel the replay worker at shutdown'
    monitor.stop.assert_awaited_once()
    legacy.shutdown.assert_awaited_once()
