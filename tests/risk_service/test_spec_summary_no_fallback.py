"""BUG-350: spec summaries never present suggested or retired policy as effective."""

import json
from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.risk_service.config import RiskServiceSettings
from src.risk_service.global_state import GlobalRiskCache, GlobalRiskRuntime, GlobalRiskSettings
from src.risk_service.routes.spec import router
from tests.risk_service.test_account_identity_scope import Manager


POLICY = GlobalRiskSettings(.07, 4, 3, 2)


async def summary(manager=None, runtime=None):
    app = FastAPI()
    app.state.risk_service = SimpleNamespace(list_rules=AsyncMock(return_value=[]))
    if manager is not None:
        app.state.redis_manager = manager
    if runtime is not None:
        app.state.global_runtime = runtime
    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://risk"
    ) as client:
        response = await client.get("/risk/spec-summary")
    assert response.status_code == 200
    return response.json()


def assert_not_evaluated(payload):
    assert payload["globalSettings"] == {}
    diagnostics = payload["haltDiagnostics"]
    assert diagnostics["settings_status"] == "ACCOUNT_RISK_SETTINGS_REQUIRED"
    assert diagnostics["evaluation_status"] == "NOT_EVALUATED"
    assert diagnostics["thresholds"]
    assert all(value is None for value in diagnostics["thresholds"].values())
    assert diagnostics["triggers"] == {
        "drawdown": None,
        "loss_streak_trades": None,
        "daily_max_loss": None,
        "loss_streak_days": None,
    }


@pytest.mark.asyncio
async def test_spec_summary_without_redis_has_no_default_policy():
    payload = await summary()
    assert_not_evaluated(payload)
    assert payload["globalStatus"] == {}
    assert payload["haltDiagnostics"]["settings_problem"]["reason"] == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record,reason",
    [
        (None, "missing"),
        ({"max_drawdown_ratio": .07}, "invalid"),
        ({**asdict(POLICY), "max_drawdown_ratio": "invalid"}, "invalid"),
    ],
)
async def test_spec_summary_missing_or_invalid_policy_ignores_retired_values(record, reason):
    manager = Manager()
    cache = GlobalRiskCache(manager)
    await cache.bind_scope(adapter_id="ibkr_paper", account="SYNTHETIC", broker_account_id="logical")
    manager.client.values["risk:global:settings"] = json.dumps(asdict(POLICY))
    manager.client.values["risk:account:settings:ibkr_paper"] = json.dumps(asdict(POLICY))
    if record is not None:
        manager.client.values["risk:broker_account:settings:logical"] = json.dumps(record)
    before = dict(manager.client.values)

    payload = await summary(manager)

    assert_not_evaluated(payload)
    assert payload["haltDiagnostics"]["settings_problem"]["reason"] == reason
    assert not payload["globalStatus"]["daily_halt"]
    assert payload["globalStatus"]["halt_until"] is None
    assert manager.client.values == before


@pytest.mark.asyncio
async def test_spec_summary_preserves_explicit_account_policy():
    manager = Manager()
    cache = GlobalRiskCache(manager)
    await cache.bind_scope(adapter_id="ibkr_paper", account="SYNTHETIC", broker_account_id="logical")
    await cache.save_settings(POLICY, broker_account_id="logical")
    before = dict(manager.client.values)

    payload = await summary(manager)

    assert payload["globalSettings"] == asdict(POLICY)
    assert payload["haltDiagnostics"]["settings_status"] == "CONFIGURED"
    assert payload["haltDiagnostics"]["evaluation_status"] == "EVALUATED"
    assert payload["haltDiagnostics"]["settings_problem"] is None
    assert payload["haltDiagnostics"]["thresholds"]["max_drawdown_ratio"] == .07
    assert manager.client.values == before


@pytest.mark.asyncio
@pytest.mark.parametrize("with_runtime", [False, True])
async def test_spec_summary_missing_policy_preserves_historical_halt(with_runtime):
    manager = Manager()
    runtime = GlobalRiskRuntime(
        RiskServiceSettings(), manager, SimpleNamespace(publish=AsyncMock()), None
    )
    cache = runtime._cache
    await cache.bind_scope(adapter_id="ibkr_paper", account="SYNTHETIC", broker_account_id="logical")
    until = datetime(2099, 1, 1, tzinfo=timezone.utc)
    await cache.set_daily_halt(True)
    await cache.set_halt_until(until)
    historical = {
        "thresholds": {"max_drawdown_ratio": .03},
        "triggers": {"drawdown": True},
        "active_reasons": ["historical drawdown"],
        "halt_reason_summary": "historical drawdown",
    }
    await cache.save_halt_snapshot(historical)
    before = dict(manager.client.values)

    payload = await summary(manager, runtime if with_runtime else None)

    assert_not_evaluated(payload)
    for status in (payload["globalStatus"], payload["haltDiagnostics"]):
        assert status["daily_halt"] is True
        assert datetime.fromisoformat(status["halt_until"]) == until
    if with_runtime:
        diagnostics = payload["haltDiagnostics"]
        assert diagnostics["halt_active"] is True
        assert diagnostics["trigger_snapshot"]["thresholds"] == historical["thresholds"]
        assert diagnostics["trigger_snapshot"]["triggers"] == historical["triggers"]
    assert await cache.load_halt_snapshot() == historical
    assert manager.client.values == before


@pytest.mark.asyncio
async def test_spec_summary_keeps_policy_and_status_on_one_account_during_switch(monkeypatch):
    manager = Manager()
    writer = GlobalRiskCache(manager)
    await writer.bind_scope(adapter_id="ibkr_paper", account="B", broker_account_id="b")
    await writer.save_settings(POLICY, broker_account_id="b")
    await writer.set_daily_halt(True)
    await writer.bind_scope(adapter_id="ibkr_paper", account="A", broker_account_id="a")
    original = GlobalRiskCache.load_settings

    async def load_then_switch(self, *args, **kwargs):
        settings = await original(self, *args, **kwargs)
        await writer.bind_scope(adapter_id="ibkr_paper", account="B", broker_account_id="b")
        return settings

    monkeypatch.setattr(GlobalRiskCache, "load_settings", load_then_switch)
    payload = await summary(manager)

    assert_not_evaluated(payload)
    assert not payload["globalStatus"]["daily_halt"]
    assert not payload["haltDiagnostics"]["daily_halt"]
