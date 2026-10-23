from contextlib import asynccontextmanager
from datetime import datetime,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,patch
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.plan_profiles import configure_exit_profile,profile_pin
from src.options_service.preferences import PlanPreferences,save_preferences
from tests.options.test_workspace_estimate_proof import saved


@pytest.mark.asyncio
@pytest.mark.parametrize('profile,mode',[('T09','net'),('T09','any'),('T07','trailNet'),('T07','trailLeg'),('T07','trailSpot'),('T08',None)])
async def test_premarket_exit_choice_configures_real_native_rules_without_fake_live_prices(profile,mode):
    draft=saved();spec=draft.spec
    @asynccontextmanager
    async def sessions():yield None
    current=dict(resource_version=1,execution_target=spec.execution_target.model_dump(mode='json'),plan=None,
        origin=dict(selection=dict(content_hash=spec.selection_hash,legs=[x.model_dump(mode='json') for x in spec.legs])))
    repo=N(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=None),read=AsyncMock(return_value=current),
        now=AsyncMock(return_value=datetime(2026,10,5,13,tzinfo=timezone.utc)))
    proposals=N(save_draft=AsyncMock(return_value={'saved':True}),market=N(snapshot=AsyncMock(side_effect=AssertionError('A historical reference is not live pricing.'))))
    service=N(repository=repo,proposals=proposals)
    exit_policy=spec.exit_policy.model_dump(mode='json')
    if mode:
        exit_policy['rule'].update(mode=mode,underlying_direction='UP' if mode=='trailSpot' else None,
            underlying_stop='595' if mode=='trailSpot' else None)
        exit_policy.update(trailing_enabled=profile=='T07',trailing_activation_profit='0.2' if profile=='T07' else None,
            trailing_distance='0.1' if profile=='T07' else None)
    else:
        exit_policy.update(rule=None,profit_gate=dict(activation_profit_cash_per_group='20',retained_profit_cash_per_group='5',
            closing_fee_bound_cash_per_group='2',exit_slippage_bound_cash_per_group='3'))
    body=dict(expected_version=1,groups=spec.groups,exit_profile=profile,entry_policy=spec.entry_policy,
        order_policy=spec.order_policy.model_copy(update=dict(max_adverse_slippage='0')),risk_policy=spec.risk_policy,exit_policy=exit_policy,
        price_inputs=[x.model_copy(update=dict(selected_source='MANUAL',manual_price=spec.exit_policy.rule.leg_prices[i].entry,override_reason='Explicit historical premarket reference.')) for i,x in enumerate(draft.price_inputs)],
        adverse_buffer=draft.adverse_buffer,total_fee_bound_cash=draft.total_fee_bound_cash)
    request=PlanPreferences(**body)
    with patch('src.options_service.analysis_context.current_analysis_target',AsyncMock(return_value=spec.execution_target)),patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,N()))):
        assert await save_preferences(service,spec.basket_id,request,'owner','command')=={'saved':True}
    chosen=proposals.save_draft.await_args.args[0].spec
    assert chosen.plan_profile==profile
    assert [p.model_dump() for p in chosen.template_pins]==[profile_pin(profile)]
    assert not any(p.template_id=='T01' for p in chosen.template_pins), 'Do not claim a quote-pricing calculation was performed.'
    if mode:
        assert chosen.exit_policy.rule.model_dump(mode='json')==exit_policy['rule']
    else:
        assert chosen.exit_policy.rule is None
        assert chosen.exit_policy.profit_gate.activation_profit_cash_per_group=='20'
    assert chosen.exit_policy.trailing_enabled==(profile=='T07')
    assert chosen.confirmation.manual_override_reason=='Explicit historical premarket reference.; Explicit historical premarket reference.'
    proposals.market.snapshot.assert_not_awaited()
    assert not hasattr(service,'start')


def test_trailing_profile_cannot_be_selected_without_its_explicit_terms():
    with pytest.raises(OptionDomainError,match='TRAILING_TERMS_REQUIRED'):
        configure_exit_profile(dict(trailing_distance=None,trailing_activation_profit=None),'T07')


def test_time_profile_is_the_same_configuration_as_native_quote_alternative():
    policy=dict(rule={'mode':'any','leg_prices':[{'leg_id':'first','stop':'2'}]},profit_gate=None,trailing_enabled=False,trailing_distance=None,trailing_activation_profit=None,due_at='2026-10-23T19:45:00Z')
    copy=configure_exit_profile(policy,'T09')
    assert copy==policy and copy is not policy and copy['rule'] is not policy['rule']


@pytest.mark.parametrize('profile,policy',[
    ('T09',dict(trailing_enabled=True,rule={'mode':'trailLeg'})),
    ('T09',dict(trailing_enabled=False,profit_gate={'activation_profit_cash_per_group':'20'})),
    ('T07',dict(trailing_enabled=False,rule={'mode':'any'},trailing_distance='1',trailing_activation_profit='0')),
    ('T08',dict(trailing_enabled=False,rule={'mode':'net'},profit_gate={'activation_profit_cash_per_group':'20'})),
])
def test_conflicting_exit_choice_is_refused_without_discarding_user_terms(profile,policy):
    with pytest.raises(OptionDomainError,match='EXIT_PROFILE_RULE_CONFLICT'):
        configure_exit_profile(policy,profile)
