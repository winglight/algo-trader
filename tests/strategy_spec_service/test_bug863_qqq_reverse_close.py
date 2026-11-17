"""QQQ reverse signals cross the real Strategy/Risk/Orders native boundary."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.schemas import compute_strategy_spec_hash
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
from src.orders.routes.orders import OrderSubmissionPayload
from src.risk_service.spec_runtime import SpecRiskRuntimeRegistry
from tests.orders.test_bug863_close_intent import native_service
from tests.risk_service.test_strategy_signal_bridge import _fixture
from tests.strategy_spec_service.test_runtime_signal_risk_batch import service, spec


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [-40, 40])
@pytest.mark.parametrize("overlay", [False, True])
async def test_inherited_qqq_ee_closes_opposite_signal_before_entry(monkeypatch, held, overlay):
    source = spec()
    source.exit_engine_spec = compile_strategy_v3_exit({
        "schemaVersion": "strategy-exit-lifecycle.v3", "rules": [
            {"ruleId": "hard_stop.fixed_points", "layer": "risk", "enabled": True,
             "semantic": "hard_stop.fixed_points", "triggerParams": {
                 "mode": "fixed_points", "unit": "points", "value": 2,
                 "orderType": "stop_market", "triggerMode": "realtime_price"}},
            {"ruleId": "reverse_signal.reduce_then_close", "layer": "state", "enabled": True,
             "semantic": "reverse_signal.reduce_then_close", "triggerParams": {
                 "policy": "close_only", "ownershipScope": "any_route",
                 "triggerMode": "bar_close_confirmed", "monitorTimeframe": "5m"}},
        ]}, timeframe="5m")
    runtime = service()
    deployment = {"package_id": 10, "version_id": 29, "deployment_id": 43,
        "package_key": "qqq-regression", "symbol_override": "QQQ", "runtime_override": {}}
    if overlay:
        # A price/quantity editor's empty state array must retain inherited exits.
        exit_overlay = source.exit_engine_spec.model_dump(by_alias=True, mode="json")
        exit_overlay["strategyEESpec"]["layers"]["state"] = []
        deployment["runtime_override"]["riskEeOverlay"] = {"exitEngineSpec": exit_overlay}
    original = source.model_dump(mode="json")
    effective = runtime._effective_spec_for_deployment(
        SimpleNamespace(normalized_spec=source, manifest=SimpleNamespace(universe_spec=None)), deployment)
    assert source.model_dump(mode="json") == original
    rule = effective.exit_engine_spec.strategy_ee_spec.layers.state[0]
    assert rule.enabled and rule.params["policy"] == "close_only"

    f = await _fixture(monkeypatch, quantity=held)
    record = f.record
    record.workflow_id = effective.metadata.workflow_id
    record.strategy_id = deployment["package_key"]
    record.spec_hash = compute_strategy_spec_hash(effective)
    record.exit_engine_spec = effective.exit_engine_spec
    record.metadata.update(deploymentId=43, symbolOverride="QQQ")
    registry = SpecRiskRuntimeRegistry()
    registry.register(record)
    f.service._spec_runtime_registry = registry
    for position in f.account.positions:
        position.update(symbol="QQQ", sec_type="STK", exchange="SMART", account="DU_TEST",
                        contract_id=320227571, local_symbol="QQQ")
    await f.state.update_positions({"positions": deepcopy(f.account.positions)})
    for order in f.orders.items:
        order.update(symbol="QQQ", sec_type="STK", account="DU_TEST", contract_id=320227571,
                     local_symbol="QQQ", strategy=record.strategy_id, deployment_id=43)
    orders, _, sent = native_service(held)
    retain = f.orders.submit_order

    async def submit(request):
        submission = OrderSubmissionPayload.model_validate(request.as_payload()).to_submission()
        assert submission.position_effect.value == "CLOSE"
        assert await orders._submit_to_ib(submission=submission, sec_type="STK",
            exchange="SMART", currency="USD", tif="DAY") == "native-ack"
        result = await retain(request)
        result.update(contract_id=320227571, local_symbol="QQQ")
        return result

    f.orders.submit_order = submit
    runtime._risk_client = SimpleNamespace(evaluate_strategy_signals=f.service.evaluate_strategy_signals)
    bar = dict(f.payload["marketBar"], symbol="QQQ")
    trigger = {"symbol": "QQQ", "timeframe": "5m", "isClosed": True,
               "timestamp": bar["end"], "barTimestamp": bar["start"],
               "barStart": bar["start"], "barEnd": bar["end"]}
    signal = {"symbol": "QQQ", "action": "BUY" if held < 0 else "SELL",
              "timestamp": bar["start"], "contractId": 320227571, "localSymbol": "QQQ"}
    workflow = SimpleNamespace(execution_profile=SimpleNamespace(symbol="QQQ", timeframe="5m"),
        nodes=[SimpleNamespace(type="source.market_bars", node_id="bars", config={})])
    for _ in range(2):
        remaining = await runtime._route_runtime_signals_to_risk(signals=[signal],
            deployment=deployment, effective_spec=effective, ml_runtime_spec=None,
            runtime_symbol="QQQ", signal_node_id="decision", trigger=trigger,
            workflow_summary=None, workflow_trace=None, workflow=workflow,
            workflow_inputs={"bars": [{**bar, "timestamp": bar["start"]}]})
        assert remaining == []  # A close-only signal never re-enters the opening path.
    assert len(sent) == 1
    assert sent[0].quantity == 40 and sent[0].position_effect == "CLOSE"
    assert sent[0].side == signal["action"]
    assert f.orders.submissions[0].ee_rule_id == "reverse_signal.reduce_then_close"
