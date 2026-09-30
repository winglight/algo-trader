from types import SimpleNamespace

import pytest

from src.strategy_spec_service.runtime_rule_thresholds import threshold_catalog, apply_thresholds


def payload(mode="atr_multiple", value=1.8):
    return {"riskManagementSpec": {"rules": {}}, "exitEngineSpec": {"strategyEESpec": {
        "runtime": {"timeframe": "5m"}, "layers": {"risk": [{"ruleId": "initial", "params": {
            "mode": mode, "unit": "atr", "value": value, "atrPeriod": 14, "timeframe": "5m"}}],
        "profit": [{"ruleId": "target", "params": {"mode": "atr_multiple", "value": 3, "atrPeriod": 14}}]}}}}


@pytest.mark.parametrize("mode,value,unit", [("atr_multiple", 1.8, "ATR"), ("fixed_points", 2, "points"),
                                            ("percent", .02, "比例：0.01 = 1%")])
def test_catalog_edits_existing_stop_and_atr_target_only(mode, value, unit):
    base = payload(mode, value)
    rows = threshold_catalog(base["riskManagementSpec"], base["exitEngineSpec"])
    assert len(rows) == 2
    assert rows[0]["unit"] == unit
    assert rows[1]["unit"] == "ATR"
    result = apply_thresholds(base, [SimpleNamespace(key=rows[0]["key"], value=value * 2),
                                     SimpleNamespace(key=rows[1]["key"], value=4)])
    assert result["exitEngineSpec"]["strategyEESpec"]["layers"]["risk"][0]["params"]["value"] == value * 2
    assert base["exitEngineSpec"]["strategyEESpec"]["layers"]["risk"][0]["params"]["value"] == value
    assert result["exitEngineSpec"]["strategyEESpec"]["runtime"]["timeframe"] == "5m"


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_nonpositive_and_nonfinite_stop_rejected(bad):
    base = payload()
    key = threshold_catalog(base["riskManagementSpec"], base["exitEngineSpec"])[0]["key"]
    with pytest.raises(ValueError, match="Invalid threshold"):
        apply_thresholds(base, [SimpleNamespace(key=key, value=bad)])


def test_period_and_rule_structure_cannot_be_edited():
    base = payload()
    with pytest.raises(ValueError, match="Unknown"):
        apply_thresholds(base, [SimpleNamespace(key="exitEngineSpec/strategyEESpec/layers/risk/0/params/atrPeriod", value=30)])


def test_signed_protection_offset_keeps_its_semantics():
    base = payload()
    base["exitEngineSpec"]["strategyEESpec"]["layers"]["profit"].append(
        {"ruleId": "break_even", "params": {"offsetR": -.1}})
    item = threshold_catalog(base["riskManagementSpec"], base["exitEngineSpec"])[-1]
    assert item["minimum"] is None
    result = apply_thresholds(base, [SimpleNamespace(key=item["key"], value=-.2)])
    assert result["exitEngineSpec"]["strategyEESpec"]["layers"]["profit"][-1]["params"]["offsetR"] == -.2


def test_deployment_atr_target_override_reaches_executable_engine():
    from ati_shared_sdk.common.ee_engine import EEContext, EEPosition, initialize_ee_entry_protection
    from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    compiled = compile_strategy_v3_exit({'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [
        {'ruleId': 'initial', 'layer': 'risk', 'semantic': 'hard_stop.fixed_points', 'triggerParams': {'mode': 'fixed_points', 'value': 2}},
        {'ruleId': 'target', 'layer': 'profit', 'semantic': 'take_profit.atr_multiple', 'triggerParams': {'mode': 'atr_multiple', 'value': 3}},
    ]}, timeframe='5m')
    base = {'riskManagementSpec': {'rules': {}}, 'exitEngineSpec': compiled.model_dump(by_alias=True)}
    target = next(field for field in threshold_catalog(base['riskManagementSpec'], base['exitEngineSpec']) if field['rule'] == 'target')
    assert target['unit'] == 'ATR'
    edited = apply_thresholds(base, [SimpleNamespace(key=target['key'], value=4)])
    result = initialize_ee_entry_protection(ExitEngineSpec.model_validate(edited['exitEngineSpec']),
        EEContext(position=EEPosition(symbol='TEST', side='long', entryPrice=100, quantity=10)), atr=2, timeframe='5m')
    assert result['takeProfit'] == 108
    assert compiled.strategy_ee_spec.layers.profit[0].params['value'] == 3


@pytest.mark.parametrize("semantic,params,label", [
    ("take_profit.rr", {"mode": "rr", "rr": 3}, "3 R"),
    ("take_profit.fixed_points", {"mode": "fixed_points", "value": 4}, "4 points"),
    ("take_profit.atr_multiple", {"mode": "atr_multiple", "value": 2.5}, "2.5 ATR"),
    ("take_profit.percent", {"mode": "percent", "value": .02}, "2%"),
])
def test_local_summary_uses_actual_target_unit_and_omits_disabled_target(semantic, params, label):
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    from src.strategy_spec_service.service import StrategySpecService

    compiled = compile_strategy_v3_exit({'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [
        {'ruleId': 'initial', 'layer': 'risk', 'semantic': 'hard_stop.percent', 'triggerParams': {'mode': 'percent', 'value': .01}},
        {'ruleId': 'target', 'layer': 'profit', 'semantic': semantic, 'triggerParams': params},
    ]}, timeframe='5m')
    summary = StrategySpecService._summarize_ee_spec(compiled.model_dump(by_alias=True))
    assert any(f'take profit {label}' in line for line in summary)
    assert any('hard stop 1%' in line for line in summary)
    compiled.strategy_ee_spec.layers.profit[0].enabled = False
    assert 'no fixed take profit target' in StrategySpecService._summarize_ee_spec(compiled.model_dump(by_alias=True))


def test_persisted_numeric_strings_are_editable_and_resolve_to_numeric_thresholds():
    base = payload(value="2")
    profit = base["exitEngineSpec"]["strategyEESpec"]["layers"]["profit"]
    profit[0]["params"] = {"mode": "risk_reward", "rr": "2"}
    profit.append({"ruleId": "trailing_stop.atr", "params": {"atrMultiple": "1.5"}})
    rows = threshold_catalog(base["riskManagementSpec"], base["exitEngineSpec"])
    assert [row["value"] for row in rows] == [2.0, 2.0, 1.5]
    edited = apply_thresholds(base, [SimpleNamespace(key=row["key"], value=row["value"] + 1) for row in rows])
    layers = edited["exitEngineSpec"]["strategyEESpec"]["layers"]
    assert layers["risk"][0]["params"]["value"] == 3
    assert layers["profit"][0]["params"]["rr"] == 3
    assert layers["profit"][1]["params"]["atrMultiple"] == 2.5
    assert base["exitEngineSpec"]["strategyEESpec"]["layers"]["risk"][0]["params"]["value"] == "2"


@pytest.mark.parametrize("value", [True, "nan", "inf", "not-a-number", None])
def test_catalog_ignores_non_numeric_threshold_values(value):
    base = payload(value=value)
    rows = threshold_catalog(base["riskManagementSpec"], base["exitEngineSpec"])
    assert len(rows) == 1


def test_numeric_string_deployment_thresholds_round_trip_through_editable_api():
    from src.strategy_spec_service.schemas import StrategySpecRiskEESpecPayload
    from src.strategy_spec_service.service import StrategySpecService

    base = payload(value="2")
    effective = StrategySpecRiskEESpecPayload.model_validate(base)
    editable = StrategySpecService._runtime_rule_editable(effective)
    stop = next(item for item in editable.thresholds if item.parameter == 'value' and item.section == 'ee')
    stop.value = 2.5
    updated = StrategySpecService._apply_editable_runtime_rules(effective, editable)
    assert updated.exit_engine_spec['strategyEESpec']['layers']['risk'][0]['params']['value'] == 2.5
    assert effective.exit_engine_spec['strategyEESpec']['layers']['risk'][0]['params']['value'] == '2'
