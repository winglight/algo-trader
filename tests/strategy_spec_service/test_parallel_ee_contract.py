"""Offline cross-boundary contract tests; never starts a deployment or an order."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from ati_shared_sdk.common.spec_layering import validate_strategy_v3_specs
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
from src.strategy_spec_service.schemas import StrategySpecRiskEESpecPayload
from src.strategy_spec_service.service import (
    StrategySpecService, _resolve_exit_primary_timeframe, _resolve_spec_primary_timeframe,
)


def lifecycle(enabled=True):
    return {'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [
        {'ruleId': 'stop', 'layer': 'risk', 'semantic': 'hard_stop.fixed_points',
         'triggerParams': {'mode': 'fixed_points', 'value': 5}},
        {'ruleId': 'profit', 'layer': 'profit', 'semantic': 'take_profit.fixed_points',
         'triggerParams': {'mode': 'fixed_points', 'value': 10}},
        {'ruleId': 'reverse', 'layer': 'state', 'semantic': 'reverse_signal.reduce_then_close',
         'enabled': enabled, 'triggerParams': {'policy': 'close_only', 'ownershipScope': 'entry_route_only',
                                               'triggerMode': 'bar_close_confirmed', 'monitorTimeframe': '5m'}},
    ]}


def spec(*, primary='5m', marked=False, enabled=True):
    projection = validate_strategy_v3_specs(
        risk_spec={'schemaVersion': 'strategy-risk-overlay.v3', 'rules': []}, ee_spec=lifecycle(enabled)
    ).model_dump(by_alias=True, mode='json')
    return SimpleNamespace(
        spec_layering_mode='strategy_v3', strategy_v3_projection=projection,
        primary_timeframe=primary, metadata=SimpleNamespace(workflow_id='wf-parallel'),
        data_subscription_spec=SimpleNamespace(subscriptions=[
            SimpleNamespace(stream='bars', timeframe='1h', metadata={}),
            SimpleNamespace(stream='bars', timeframe='5m', metadata={'role': 'decision_clock'} if marked else {}),
        ]),
    )


@pytest.mark.parametrize('reverse_order', [False, True])
def test_compilation_uses_explicit_clock_not_subscription_order(reverse_order):
    source = spec()
    if reverse_order:
        source.data_subscription_spec.subscriptions.reverse()
    result = StrategySpecService._runtime_rule_payload_from_spec(source)
    assert result.exit_engine_spec['strategyEESpec']['runtime']['timeframe'] == '5m'


def test_manifest_and_marker_and_single_clock_resolution():
    source = spec(primary=None)
    bundle = SimpleNamespace(normalized_spec=source, manifest=SimpleNamespace(universe_spec={'primaryTimeframe': '5m'}))
    assert _resolve_spec_primary_timeframe(bundle) == '5m'
    result = StrategySpecService._runtime_rule_payload_from_spec(source, universe=bundle.manifest.universe_spec)
    assert result.exit_engine_spec['strategyEESpec']['runtime']['timeframe'] == '5m'
    assert _resolve_exit_primary_timeframe(spec(primary=None, marked=True)) == '5m'
    source.data_subscription_spec.subscriptions = source.data_subscription_spec.subscriptions[:1]
    assert _resolve_exit_primary_timeframe(source) == '1h'


@pytest.mark.parametrize('primary,match', [(None, 'Multi-timeframe'), ('1m', 'available bar subscription')])
def test_ambiguous_or_missing_explicit_clock_rejected(primary, match):
    with pytest.raises(ValueError, match=match):
        StrategySpecService._runtime_rule_payload_from_spec(spec(primary=primary))


def test_legacy_executable_ee_does_not_require_a_v3_clock():
    compiled = compile_strategy_v3_exit(lifecycle(), timeframe='5m')
    legacy = SimpleNamespace(spec_layering_mode=None, exit_engine_spec=compiled,
                             risk_management_spec=SimpleNamespace(model_dump=lambda **kw: {'schemaVersion': 'risk.v2', 'enabled': True}))
    result = StrategySpecService._runtime_rule_payload_from_spec(legacy)
    assert result.exit_engine_spec == compiled.model_dump(by_alias=True, exclude_none=True, mode='json')


@pytest.mark.parametrize('disable', [False, True])
def test_price_overlay_inherits_signal_exit_unless_explicitly_disabled(disable):
    base = StrategySpecService._runtime_rule_payload_from_spec(spec())
    changed = deepcopy(base.exit_engine_spec)
    layers = changed['strategyEESpec']['layers']
    reverse = deepcopy(layers['state'][0])
    reverse['enabled'] = False
    layers['state'] = [reverse] if disable else []
    overlay = StrategySpecRiskEESpecPayload(exitEngineSpec=changed)
    effective = StrategySpecService._merge_runtime_rule_payload(base, overlay)
    result = effective.exit_engine_spec['strategyEESpec']['layers']['state']
    assert len(result) == 1 and result[0]['enabled'] is (not disable)
    assert base.exit_engine_spec['strategyEESpec']['layers']['state'][0]['enabled'] is True


@pytest.mark.parametrize('enabled', [False, True])
def test_projection_serialization_and_recompile_preserve_all_rules(enabled):
    source = spec(enabled=enabled)
    original = deepcopy(source.strategy_v3_projection)
    imported = deepcopy(source)
    # Export/import transport serializes the projection, not a template identity.
    import json
    imported.strategy_v3_projection = json.loads(json.dumps(original))
    live = ExitEngineSpec.model_validate(StrategySpecService._runtime_rule_payload_from_spec(imported).exit_engine_spec)
    studio = compile_strategy_v3_exit(original['exitLifecycle'], timeframe='5m')
    assert live.strategy_ee_spec.layers == studio.strategy_ee_spec.layers
    assert live.strategy_ee_spec.layers.state[0].enabled is enabled
    assert source.strategy_v3_projection == original
    assert live.strategy_ee_spec.layers.risk[0].params['value'] == 5
    assert live.strategy_ee_spec.layers.profit[0].params['value'] == 10


def test_overlay_is_intentional_whole_spec_and_does_not_mutate_base():
    base = StrategySpecService._runtime_rule_payload_from_spec(spec())
    original = deepcopy(base.exit_engine_spec)
    disabled = StrategySpecService._runtime_rule_payload_from_spec(spec(enabled=False))
    overlay = StrategySpecRiskEESpecPayload(exitEngineSpec=disabled.exit_engine_spec)
    effective = StrategySpecService._merge_runtime_rule_payload(base, overlay)
    assert effective.exit_engine_spec['strategyEESpec']['layers']['state'][0]['enabled'] is False
    assert effective.exit_engine_spec['strategyEESpec']['layers']['risk'] == original['strategyEESpec']['layers']['risk']
    assert base.exit_engine_spec == original


@pytest.mark.parametrize('side,opposite,price', [('long','short',94),('short','long',106)])
def test_compiled_studio_and_imported_live_arbitrate_same_simultaneous_exit(side,opposite,price):
    source = spec()
    direct = compile_strategy_v3_exit(lifecycle(),timeframe='5m')
    imported = ExitEngineSpec.model_validate(StrategySpecService._runtime_rule_payload_from_spec(source).exit_engine_spec)
    results=[]
    for ee in (direct,imported):
        ctx=EEContext(position=EEPosition(symbol='TEST',side=side,quantity=3,entryPrice=100,ownerRouteKey='owner'))
        market=EEMarketSnapshot(price=price,isBarClose=True,timeframe='5m',confirmedTimeframes=['5m'],
                               signalSide=opposite,signalRouteKey='owner')
        result=evaluate_ee(ee,ctx,market)
        results.append((result.action.model_dump(),result.source.model_dump()))
    assert results[0] == results[1]
    assert results[0][0]['type'] == 'EXIT_POSITION'
    assert results[0][1]['rule_id'] == 'stop'
