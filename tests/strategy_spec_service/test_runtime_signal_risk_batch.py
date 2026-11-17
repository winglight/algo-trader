"""Offline runtime transport tests: no broker, network or order service is started."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.schemas import StrategySpecDocument, compute_strategy_spec_hash
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
from src.strategy_spec_service import service as service_module
from src.strategy_spec_service.service import StrategySpecService


STAMP = "2026-10-17T02:50:00+00:00"
TRIGGER = {"timestamp": STAMP, "timeframe": "5m", "isClosed": True,
           "barTimestamp": "2026-10-17T02:45:00+00:00",
           "barStart": "2026-10-17T02:45:00+00:00", "barEnd": STAMP}
DEPLOYMENT = {"package_id": 1, "version_id": 2, "deployment_id": 3,
              "run_id": "run", "package_key": "test-strategy"}


def spec(reverse=True):
    result = StrategySpecDocument.model_validate({
        "metadata": {"workflowId": "test-workflow", "name": "Test workflow"},
        "primaryTimeframe": "5m",
        "dataSubscriptionSpec": {"subscriptions": [{
            "subscriptionId": "MNQ|bar_5m", "symbol": "MNQ", "stream": "bars",
            "timeframe": "5m", "historyLookback": "300 bars",
        }]},
        "stageGraphSpec": {"nodes": [{"nodeId": "source", "title": "Source",
                                      "type": "source.market_bars"}]},
    })
    result.exit_engine_spec = compile_strategy_v3_exit({
        "schemaVersion": "strategy-exit-lifecycle.v3", "rules": [{
            "ruleId": "not-a-semantic-name", "layer": "state",
            "semantic": "reverse_signal.reduce_then_close", "enabled": True,
            "triggerParams": {"policy": "close_only", "ownershipScope": "entry_route_only",
                              "triggerMode": "bar_close_confirmed", "monitorTimeframe": "5m"},
        }],
    }, timeframe="5m")
    result.exit_engine_spec.strategy_ee_spec.layers.state[0].enabled = reverse
    result.spec_hash = "deliberately-stale"
    return result


def signal(action="SELL", **updates):
    return {"symbol": "MNQ", "action": action, "timestamp": STAMP,
            "contractId": 123, "localSymbol": "MNQZ6", "routeKey": "route-a",
            "routeEpisodeId": "episode-a", "producerNodeId": "producer", **updates}


def response(request, disposition="consumed"):
    return {"results": [{"signalId": row["signalId"], "disposition": disposition,
                         "reason": "fixture"} for row in request["signals"]], "events": []}


def service(client=None):
    result = object.__new__(StrategySpecService)
    result._risk_client = client
    result._market_data_client = None
    result._event_publisher = None
    result._repository = SimpleNamespace(record_event=AsyncMock(), runtime_event_exists=AsyncMock(return_value=False))
    return result


async def route(instance, rows, **kwargs):
    return await instance._route_runtime_signals_to_risk(
        signals=rows, deployment=kwargs.pop("deployment", DEPLOYMENT),
        effective_spec=kwargs.pop("effective_spec", spec()),
        ml_runtime_spec=kwargs.pop("ml_runtime_spec", None), runtime_symbol="MNQ",
        signal_node_id="fallback-node", trigger=kwargs.pop("trigger", TRIGGER),
        workflow_summary=kwargs.pop("workflow_summary", None), workflow_trace=None, **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", ["reverse", "ee", "missing", "ml", "ml_override", "ml_type"])
async def test_disabled_reverse_and_all_ml_authorities_bypass_unchanged(disabled):
    evaluate = AsyncMock(side_effect=AssertionError("must not call Risk signal route"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    effective = spec(reverse=disabled != "reverse")
    deployment = dict(DEPLOYMENT)
    if disabled == "ee":
        effective.exit_engine_spec.enabled = False
    if disabled == "missing":
        effective.exit_engine_spec = None
    if disabled == "ml_override":
        deployment["runtime_override"] = {"mlRuntime": {}}
    if disabled == "ml_type":
        deployment["package_type"] = "ML_STRATEGY_PACKAGE"
    rows = [signal()]
    assert await route(instance, rows, effective_spec=effective, deployment=deployment,
                       ml_runtime_spec=object() if disabled == "ml" else None) is rows
    evaluate.assert_not_called()
    instance.repository.record_event.assert_not_called()


@pytest.mark.asyncio
async def test_batch_contract_scope_hash_and_deterministic_deduplication():
    evaluate = AsyncMock(side_effect=lambda request: response(request, "allow_entry"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    rows = [signal("BUY"), signal("SELL"), signal("BUY")]
    original = deepcopy(rows)
    effective = spec()
    assert await route(instance, rows, effective_spec=effective) == rows[:2]
    evaluate.assert_awaited_once()
    request = evaluate.await_args.args[0]
    assert len(request["signals"]) == 2
    assert request["workflowId"] == "test-workflow"
    assert request["strategyId"] == "test-strategy"
    assert request["specHash"] == compute_strategy_spec_hash(effective) != effective.spec_hash
    assert request["contractId"] == 123 and request["localSymbol"] == "MNQZ6"
    assert request["marketTimestamp"] == STAMP and request["marketTimeframe"] == "5m"
    assert request["marketBarTimestamp"] == TRIGGER["barTimestamp"]
    assert request["marketBarStart"] == TRIGGER["barStart"]
    assert request["marketBarEnd"] == TRIGGER["barEnd"]
    assert request["isBarClose"] is True
    assert all(row["routeKey"] == "route-a" and row["routeEpisodeId"] == "episode-a"
               and row["producerNodeId"] == "producer" for row in request["signals"])
    await route(instance, list(reversed(rows)), effective_spec=effective)
    assert evaluate.await_args.args[0] == request
    assert rows == original


@pytest.mark.asyncio
async def test_batches_are_per_contract_and_contract_resolver_uses_summary():
    evaluate = AsyncMock(side_effect=lambda request: response(request, "consumed"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    assert await route(instance, [signal(), signal(contractId=456, localSymbol="MNQH7")]) == []
    assert evaluate.await_count == 2
    assert {call.args[0]["contractId"] for call in evaluate.await_args_list} == {123, 456}
    evaluate.reset_mock()
    row = signal()
    del row["contractId"], row["localSymbol"]
    assert await route(instance, [row], workflow_summary={"contractId": 123, "localSymbol": "MNQZ6"}) == []
    assert evaluate.await_args.args[0]["contractId"] == 123


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition", ["consumed", "rejected"])
async def test_reverse_consumed_or_rejected_never_reaches_entry(disposition):
    evaluate = AsyncMock(side_effect=lambda request: response(request, disposition))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    assert await route(instance, [signal("SELL"), signal("EXIT_LONG")]) == []
    events = [call.kwargs for call in instance.repository.record_event.await_args_list]
    assert [event["event_name"] for event in events] == ["risk.exit_evaluated", "signal.ignored", "signal.ignored"]
    assert all(event["payload"]["orderSubmitted"] is False for event in events[1:])
    assert all(event["payload"]["disposition"] == disposition for event in events[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["null", "non_mapping", "missing", "missing_row", "unknown_id",
                                   "duplicate_row", "bad_disposition", "unhashable_disposition", "bad_events", "throws", "old_client", "no_client"])
async def test_unavailable_or_malformed_receipt_fails_entire_batch_closed(kind):
    def reply(request):
        result = response(request, "allow_entry")
        if kind == "null":
            return None
        if kind == "non_mapping":
            return []
        if kind == "missing":
            return {}
        if kind == "missing_row":
            result["results"].pop()
        if kind == "unknown_id":
            result["results"][0]["signalId"] = "unknown"
        if kind == "duplicate_row":
            result["results"].append(dict(result["results"][0]))
        if kind == "bad_disposition":
            result["results"][0]["disposition"] = "approved"
        if kind == "unhashable_disposition":
            result["results"][0]["disposition"] = {}
        if kind == "bad_events":
            result["events"] = {}
        if kind == "throws":
            raise OSError("Risk offline")
        return result
    client = SimpleNamespace(evaluate_strategy_signals=AsyncMock(side_effect=reply))
    if kind == "no_client":
        client = None
    if kind == "old_client":
        client = SimpleNamespace()
    instance = service(client)
    assert await route(instance, [signal("BUY"), signal("SELL")]) == []
    events = [call.kwargs for call in instance.repository.record_event.await_args_list]
    assert events[0]["severity"] == "error"
    assert all(event["payload"]["disposition"] == "rejected" for event in events[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [signal("EXIT_LONG"), signal("BUY", intentType="EXIT"),
                                  signal("SELL", positionEffect="CLOSE")])
async def test_even_incorrect_allow_entry_cannot_authorize_exit_order(row):
    evaluate = AsyncMock(side_effect=lambda request: response(request, "allow_entry"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    assert await route(instance, [row]) == []
    assert instance.repository.record_event.await_args.kwargs["payload"]["reason"] == "strategy_signal_not_allowed_as_entry"


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", [None, {"timestamp": STAMP, "timeframe": "5m"},
                                     {"timestamp": STAMP, "timeframe": "5m", "isClosed": False}])
async def test_missing_bar_close_evidence_is_never_invented(trigger):
    evaluate = AsyncMock(side_effect=lambda request: response(request, "rejected"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    assert await route(instance, [signal()], trigger=trigger) == []
    assert evaluate.await_args.args[0]["isBarClose"] is False


@pytest.mark.parametrize("deployment,expected", [(DEPLOYMENT, "non_ml"),
    ({**DEPLOYMENT, "package_type": "ML_STRATEGY_PACKAGE"}, "ml"),
    ({**DEPLOYMENT, "runtime_override": {"mlRuntime": {}}}, "ml")])
def test_registration_metadata_names_runtime_authority(deployment, expected):
    instance = service()
    payload = instance._risk_runtime_registration_payload(deployment=deployment, spec=spec(), status="running")
    assert payload["metadata"]["runtimeKind"] == expected


def wire_production_flow(monkeypatch, instance, rows):
    effective = spec()
    workflow = bar_workflow()
    workflow.workflow_id = "test-workflow"
    bundle = SimpleNamespace(normalized_spec=effective, manifest=SimpleNamespace(package_type="STRATEGY_PACKAGE"))
    run = SimpleNamespace(status="completed", output={"runtimeSignals": rows}, error=None)
    engine = SimpleNamespace(run=AsyncMock(return_value=run))
    monkeypatch.setattr(service_module, "StrategyStudioWorkflowEngine", lambda **kwargs: engine)
    instance._effective_spec_for_deployment = lambda *_: effective
    instance._build_workflow_definition = lambda *_: workflow
    instance._build_runtime_signal_state = AsyncMock(return_value={})
    instance._resolve_strategy_runtime_contract_identity = AsyncMock(return_value={"symbol": "MNQ", "contract_id": 123, "local_symbol": "MNQZ6"})
    instance._build_workflow_runtime_inputs = AsyncMock(return_value={"market": [bar()]})
    instance._workflow_market_input_issues = lambda **kwargs: []
    instance._record_workflow_runtime_events = AsyncMock()
    instance._clear_runtime_blocking_error = AsyncMock(return_value=DEPLOYMENT)
    instance._record_processed_bar_trigger = AsyncMock(return_value=DEPLOYMENT)
    instance._record_processed_workflow_bars = AsyncMock(return_value=DEPLOYMENT)
    instance._resolve_workflow_risk_atr = lambda *_: None
    instance._resolve_signal_node_id = lambda *_: "signal-node"
    instance._record_paper_runtime_parity_cycle = AsyncMock()
    instance._ensure_position_group = AsyncMock(side_effect=AssertionError("entry path reached"))
    return bundle


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition", ["consumed", "rejected", "unavailable"])
async def test_production_flow_routes_complete_batch_before_position_or_order_work(monkeypatch, disposition):
    evaluate = AsyncMock(side_effect=(OSError("Risk offline") if disposition == "unavailable"
                                     else lambda request: response(request, disposition)))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    bundle = wire_production_flow(monkeypatch, instance, [signal("BUY"), signal("SELL")])
    assert await instance._emit_runtime_signal_flow(deployment=dict(DEPLOYMENT), bundle=bundle, trigger=TRIGGER) == DEPLOYMENT
    evaluate.assert_awaited_once()
    assert len(evaluate.await_args.args[0]["signals"]) == 2
    assert evaluate.await_args.args[0]["marketBar"]["close"] == 99
    instance._ensure_position_group.assert_not_called()
    instance._record_paper_runtime_parity_cycle.assert_awaited_once()


@pytest.mark.asyncio
async def test_production_flow_only_explicit_allow_entry_rejoins_existing_entry_path(monkeypatch):
    evaluate = AsyncMock(side_effect=lambda request: response(request, "allow_entry"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    bundle = wire_production_flow(monkeypatch, instance, [signal("BUY")])
    with pytest.raises(AssertionError, match="entry path reached"):
        await instance._emit_runtime_signal_flow(deployment=dict(DEPLOYMENT), bundle=bundle, trigger=TRIGGER)
    evaluate.assert_awaited_once()
    instance._ensure_position_group.assert_awaited_once()


def bar_workflow():
    return SimpleNamespace(execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
                           nodes=[SimpleNamespace(node_id="market", type="source.market_bars", enabled=True, config={}),
                                  SimpleNamespace(node_id="higher", type="source.market_bars", enabled=True, config={"timeframe": "1h"}),
                                  SimpleNamespace(node_id="other", type="source.market_bars", enabled=True, config={"symbol": "MES"}),
                                  SimpleNamespace(node_id="decision", type="decision.signal_rule_engine", enabled=True, config={})])


def bar(**updates):
    return {"symbol": "MNQ", "timestamp": TRIGGER["barTimestamp"], "end": STAMP,
            "is_closed": True, "open": 100, "high": 105, "low": 95, "close": 99, "volume": 10, **updates}


@pytest.mark.asyncio
async def test_actual_closed_bar_is_selected_by_symbol_timeframe_and_exact_end():
    evaluate = AsyncMock(side_effect=lambda request: response(request, "consumed"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    rows = [bar(end="2026-10-17T02:45:00+00:00"), bar()]
    inputs = {"market": rows, "higher": [bar(close=101)], "other": [bar(close=102)], "decision": [bar(close=103)]}
    before = deepcopy(inputs)
    assert await route(instance, [signal()], workflow=bar_workflow(), workflow_inputs=inputs) == []
    market_bar = evaluate.await_args.args[0]["marketBar"]
    assert market_bar == {"symbol": "MNQ", "timeframe": "5m", "start": TRIGGER["barTimestamp"],
                          "end": STAMP, "is_closed": True, "open": 100, "high": 105, "low": 95,
                          "close": 99, "volume": 10}
    assert inputs == before


@pytest.mark.parametrize("rows", [[], [bar(end="2026-10-17T02:45:00+00:00")],
    [bar(is_closed=False)], [bar(symbol="MES")], [bar(timeframe="1h")],
    [bar(), bar(close=98)], [bar(timestamp=None)]])
def test_missing_mismatched_or_conflicting_bars_never_synthesize_price(rows):
    assert StrategySpecService._runtime_signal_market_bar(
        symbol="MNQ", trigger=TRIGGER, workflow=bar_workflow(), workflow_inputs={"market": rows},
    ) is None


def test_identical_duplicate_source_rows_do_not_make_bar_ambiguous():
    result = StrategySpecService._runtime_signal_market_bar(
        symbol="MNQ", trigger=TRIGGER, workflow=bar_workflow(), workflow_inputs={"market": [bar(), bar()]},
    )
    assert result["close"] == 99


@pytest.mark.asyncio
async def test_dispositions_are_mapped_by_id_not_response_order():
    def reply(request):
        return {"results": [{"signalId": row["signalId"],
                              "disposition": "allow_entry" if row["action"] == "BUY" else "consumed"}
                             for row in reversed(request["signals"])], "events": []}
    evaluate = AsyncMock(side_effect=reply)
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    rows = [signal("SELL"), signal("BUY")]
    assert await route(instance, rows) == [rows[1]]


def test_rule_id_and_template_name_cannot_enable_reverse_semantic():
    effective = spec()
    rule = effective.exit_engine_spec.strategy_ee_spec.layers.state[0]
    rule.rule_id = "reverse_signal.reduce_then_close"
    rule.type = "sessionClose"
    effective.exit_engine_spec.strategy_ee_spec.template_id = "reverse_signal.reduce_then_close"
    assert StrategySpecService._runtime_reverse_signal_enabled(effective) is False


def test_ml_extension_marker_uses_ml_authority_even_without_deployment_marker():
    assert StrategySpecService._runtime_uses_ml_authority({}, SimpleNamespace(extensions={"mlRuntime": {}})) is True


@pytest.mark.asyncio
async def test_simultaneous_source_timeframes_carry_actual_close_evidence():
    trigger = {"timestamp": "2026-10-17T03:00:00+00:00", "timeframe": "5m", "isClosed": True}
    lower = bar(start="2026-10-17T02:55:00+00:00", end=trigger["timestamp"], close=99)
    higher = bar(start="2026-10-17T02:00:00+00:00", end=trigger["timestamp"], close=99)
    inputs = {"market": [lower], "higher": [higher]}
    evaluate = AsyncMock(side_effect=lambda request: response(request, "consumed"))
    instance = service(SimpleNamespace(evaluate_strategy_signals=evaluate))
    assert await route(instance, [signal(timestamp=trigger["timestamp"])], trigger=trigger,
                       workflow=bar_workflow(), workflow_inputs=inputs) == []
    request = evaluate.await_args.args[0]
    confirmed = {row["timeframe"]: row for row in request["confirmedBars"]}
    assert set(confirmed) == {"5m", "1h"}
    assert confirmed["1h"]["start"] == higher["start"]
    assert confirmed["5m"]["start"] == lower["start"]
    assert confirmed["5m"] == request["marketBar"]
    assert request["marketTimeframe"] == "5m"
    assert "account" not in request


@pytest.mark.parametrize("higher", [
    bar(start="2026-10-17T02:00:00+00:00", end="2026-10-17T03:00:00+00:00"),
    bar(start="2026-10-17T03:00:00+00:00", end="2026-10-17T04:00:00+00:00", is_closed=False),
    bar(start="2026-10-17T03:00:00+00:00", end="2026-10-17T03:05:00+00:00", is_closed=False),
    bar(start="2026-10-17T02:05:00+00:00", end="2026-10-17T03:05:00+00:00", symbol="MES"),
])
def test_stale_open_or_other_symbol_higher_timeframe_never_claims_confirmation(higher):
    trigger = {"timestamp": "2026-10-17T03:05:00+00:00", "timeframe": "5m", "isClosed": True}
    lower = bar(start="2026-10-17T03:00:00+00:00", end=trigger["timestamp"])
    result = StrategySpecService._runtime_signal_confirmed_bars(
        symbol="MNQ", trigger=trigger, workflow=bar_workflow(),
        workflow_inputs={"market": [lower], "higher": [higher]},
    )
    assert [row["timeframe"] for row in result] == ["5m"]
    assert result[0]["start"] == lower["start"]


def test_missing_bar_start_is_not_derived_from_timeframe_or_trigger():
    trigger = {"timestamp": "2026-10-17T03:00:00+00:00", "timeframe": "5m", "isClosed": True}
    result = StrategySpecService._runtime_signal_confirmed_bars(
        symbol="MNQ", trigger=trigger, workflow=bar_workflow(),
        workflow_inputs={"higher": [bar(timestamp=None, end=trigger["timestamp"])]},
    )
    assert result == []
