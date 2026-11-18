"""An ETH registration arriving after positions must restore quote ownership."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.risk_service.routes.evaluation import register_spec_runtime, unregister_spec_runtime
from src.risk_service.service import RiskService
from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry
from src.risk_service.state import RiskStateStore
from tests.risk_service.test_multi_deployment_position_owner import runtime


@pytest.mark.asyncio
async def test_late_eth_replay_restores_market_without_waiting_for_a_new_position():
    registry, store = SpecRiskRuntimeRegistry(), RiskStateStore()
    service = RiskService(state_store=store, spec_runtime_registry=registry)
    service.configure_market_data_helper(object(), owner_id="risk-service")
    await store.update_positions({"positions": [{"symbol": "QQQ", "position": -40,
        "avg_cost": 655.45, "account": "synthetic", "sec_type": "STK", "contract_id": 1}]})
    observed = []
    after_hours = datetime(2026, 11, 18, 0, 40, tzinfo=timezone.utc)

    async def recover(**kwargs):
        observed.append(service._market_data_subscription_open("QQQ", after_hours)[0])
        return True

    service.recover_market_data_subscriptions = AsyncMock(side_effect=recover)
    service.request_session_review = lambda: None
    service.request_market_data_refresh_for_positions(await store.list_positions())
    await service._subscription_refresh_task
    assert observed == [False]

    record = runtime(43)
    payload = dict(workflowId=record.workflow_id, strategyId=record.strategy_id,
        specHash=record.spec_hash, exitEngineSpec=record.exit_engine_spec.model_dump(mode="json", by_alias=True),
        metadata={**record.metadata, "symbols": ["QQQ"], "exitMarketSessions": {"QQQ": "ETH"}})
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        spec_runtime_registry=registry, risk_service=service)))
    result = await register_spec_runtime(payload, request)
    assert result["registered"] is True
    task = service._subscription_refresh_task
    assert task is not None
    await task
    assert observed == [False, True]
    # No timer or new position event is needed to observe the new policy.
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(observed) == 2


@pytest.mark.asyncio
async def test_unregister_notifies_market_only_for_an_actual_removed_registration():
    registry = SpecRiskRuntimeRegistry()
    record = runtime(43)
    registry.register(record)
    notifications = []
    service = SimpleNamespace(request_session_review=lambda: None,
        request_market_data_refresh=lambda: notifications.append("changed"))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        spec_runtime_registry=registry, risk_service=service)))
    payload = dict(workflowId=record.workflow_id, strategyId=record.strategy_id, deploymentId=43)
    assert (await unregister_spec_runtime(payload, request))["unregistered"] is True
    assert (await unregister_spec_runtime(payload, request))["unregistered"] is False
    assert notifications == ["changed"]
