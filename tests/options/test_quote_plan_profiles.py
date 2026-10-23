from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace as N

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.exit_evaluator import ExitState,evaluate_exit
from ati_shared_sdk.common.options.plan_profiles import PLAN_PROFILES,profile_pin,is_release_pin
from src.options_service.quote_plan_profiles import alternatives
from tests.options.test_workspace_estimate_proof import saved


def fixture():
    draft=saved().model_dump(mode='json');spec=draft['spec']
    now=datetime(2026,10,5,14,tzinfo=timezone.utc)
    quotes=[N(contract_id=leg['contract']['contract_id'],bid=price,ask=ask) for leg,price,ask in zip(spec['legs'],['2.9','1.5'],['3','1.6'])]
    layers=[dict(leg_id=leg['leg_id'],a=dict(bid=q.bid,ask=q.ask),b=dict(model_price=None),effective_reference_price=ref['entry'],reference=deepcopy(ref)) for leg,q,ref in zip(spec['legs'],quotes,spec['exit_policy']['rule']['leg_prices'])]
    base=dict(variant_id='T01',entry_signed_limit='1.5',spec=spec,available=True,reason_codes=[],
        research_only=False,requires_model=False,price_layers=layers,expiry_risk_cash={})
    market=N(quotes=quotes,execution_shape=dict(net_tick='0.01'))
    return draft,base,market,now


def test_passive_midpoint_has_a_fixed_tick_limit_and_retains_source_and_wait_deadline():
    draft,base,market,now=fixture();original=deepcopy(base)
    variants={v['variant_id']:v for v in alternatives(base,draft,market,now=now)}
    t02=variants['T02']
    assert t02['available'],t02
    assert t02['entry_signed_limit']=='1.43' and t02['midpoint_reference']=='1.4'
    assert t02['waiting_deadline']==draft['spec']['entry_policy']['entry_deadline']
    assert t02['spec']['plan_profile']=='T02' and profile_pin('T02') in t02['spec']['template_pins']
    assert base==original
    assert not variants['T07']['available'] and variants['T07']['reason_codes']==['EXIT_PROFILE_RULE_CONFLICT']
    assert not variants['T10']['available'] and variants['T10']['reason_codes']==['PREMARKET_DUAL_INPUT_REQUIRED']
    assert variants['T09']['available']


def test_t07_activation_uses_actual_premium_and_protection_never_moves_backwards():
    from decimal import Decimal
    draft,base,market,now=fixture()
    base['spec']['exit_policy'].update(rule=None,trailing_distance='0.2',trailing_activation_profit='0.3')
    variant=next(v for v in alternatives(base,draft,market,now=now) if v['variant_id']=='T07')
    assert variant['available'],variant
    policy=OptionExecutionSpec.model_validate(variant['spec']).exit_policy
    state=ExitState(Decimal(policy.initial_stop_value))
    held=evaluate_exit(policy,state,now=now,liquidation_value='1.7',actual_entry_signed_premium='1.5')
    assert not held.state.trailing_active
    raised=evaluate_exit(policy,held.state,now=now,liquidation_value='2',actual_entry_signed_premium='1.5')
    assert raised.state.trailing_active and raised.state.effective_stop>=Decimal('1.8')
    stopped=evaluate_exit(policy,raised.state,now=now,liquidation_value='1.79',actual_entry_signed_premium='1.5')
    assert stopped.action=='CLOSE' and stopped.state.effective_stop==raised.state.effective_stop


def test_t10_keeps_a_b_reference_evidence_and_its_mandatory_gate_pin():
    draft,base,market,now=fixture()
    draft['price_layers']=[dict(leg_id=leg['leg_id'],b=dict(model_price='1'),model_valuations={'fixture':{'input_hash':'a'*64}}) for leg in draft['spec']['legs']]
    variant=next(v for v in alternatives(base,draft,market,now=now) if v['variant_id']=='T10')
    assert variant['available'] and variant['session_recheck_required']
    assert variant['premarket_comparison']==draft['price_layers']
    changed=deepcopy(variant['spec']);changed.pop('plan_profile')
    with pytest.raises(ValueError,match='PLAN_PROFILE_PIN_REQUIRED'):OptionExecutionSpec.model_validate(changed)
    pin=profile_pin('T10');assert is_release_pin(pin)
    assert not is_release_pin(dict(pin,content_hash='a'*64))


def test_a_missing_market_never_manufactures_an_alternative_price():
    draft,base,market,now=fixture();base.update(available=False,spec=None,reason_codes=['QUOTE_NOT_EXECUTABLE'])
    variants=alternatives(base,draft,market,now=now)
    assert len(variants)==len(PLAN_PROFILES) and all(not v['available'] and v['spec'] is None for v in variants)


def test_t08_keeps_passive_entry_and_exact_optional_stage_terms():
    draft,base,market,now=fixture()
    base['spec']['exit_policy'].update(rule=None,trailing_enabled=False,trailing_distance=None,
        trailing_activation_profit=None,profit_gate=dict(activation_profit_cash_per_group='20',
            retained_profit_cash_per_group='0',closing_fee_bound_cash_per_group='2',
            exit_slippage_bound_cash_per_group='1',stage_close_groups=1,stage_profit_cash_per_group='50'))
    base['spec']['groups']=2
    draft['spec']=deepcopy(base['spec'])
    variant=next(v for v in alternatives(base,draft,market,now=now) if v['variant_id']=='T08')
    assert variant['available'],variant
    spec=OptionExecutionSpec.model_validate(variant['spec'])
    assert spec.plan_profile=='T08' and profile_pin('T08') in variant['spec']['template_pins']
    assert spec.order_policy.max_adverse_slippage=='0' and spec.order_policy.entry_signed_limit=='1.43'
    assert spec.exit_policy.profit_gate.stage_close_groups==1 and spec.exit_policy.profit_gate.stage_profit_cash_per_group=='50'
    assert variant['waiting_deadline']==draft['spec']['entry_policy']['entry_deadline']
