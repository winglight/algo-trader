"""Cloud wire import must preserve optional V3 Risk switches and quantity limits."""
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk
from src.risk_service.spec_runtime import build_spec_runtime_record, evaluate_order_v2
from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [None, True, False])
async def test_cloud_v3_position_limit_survives_import_and_enforces_two_contracts(enabled):
    limit = {
        "ruleId": "position.max_symbol",
        "ruleType": "max_symbol_position",
        "subjectScope": "position_group",
        "phase": "pre_trade",
        "action": "block",
        "hardConstraint": True,
        "params": {"maxSymbolPosition": 2},
    }
    if enabled is not None:
        limit["enabled"] = enabled
    payload = {
        "metadata": {"workflowId": "workflow-a", "name": "Position limit contract"},
        "specLayeringMode": "strategy_v3",
        "strategyV3Projection": {
            "riskOverlay": {"schemaVersion": "strategy-risk-overlay.v3", "rules": [limit]},
            "exitLifecycle": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": []},
        },
    }

    def handler(request):
        if request.url.path.endswith("/versions/10"):
            return httpx.Response(200, json={"workflow": payload["metadata"]})
        return httpx.Response(200, json=payload)

    service = StrategySpecService(repository=SimpleNamespace())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        imported = await service._fetch_remote_workflow_version_spec(
            client=client, cloud_base_url="http://cloud.test", workflow_id="workflow-a", version=10,
        )
    assert isinstance(imported, tuple), imported
    _, spec = imported
    overlay = spec.strategy_v3_projection["riskOverlay"]
    assert overlay["rules"][0] == limit
    compiled = compile_strategy_v3_risk(overlay)
    record = build_spec_runtime_record({
        "workflowId": "workflow-a", "strategyId": "position-limit", "specHash": "test-hash",
        "riskManagementSpec": compiled,
    })
    for side, sign in [(OrderSide.BUY, 1), (OrderSide.SELL, -1)]:
        for current in [0, 1, 2]:
            decision = evaluate_order_v2(
                record=record, symbol="MNQ", side=side, quantity=1,
                positions_by_symbol={"MNQ": sign * current}, decision_trace_id="import-limit",
            )
            assert decision.permitted is (current < 2 or enabled is False)
            if not decision.permitted:
                assert decision.events[0].metrics["proposedPosition"] == 3
                assert decision.events[0].metrics["maxSymbolPosition"] == 2
