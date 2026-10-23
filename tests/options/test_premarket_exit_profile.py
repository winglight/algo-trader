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
@pytest.mark.parametrize('profile',['T07','T09'])
async def test_premarket_exit_choice_configures_real_native_rules_without_fake_live_prices(profile):
    draft=saved();spec=draft.spec
    @asynccontextmanager
    async def sessions():yield None
    current=dict(resource_version=1,execution_target=spec.execution_target.model_dump(mode='json'),plan=None,
        origin=dict(selection=dict(content_hash=spec.selection_hash,legs=[x.model_dump(mode='json') for x in spec.legs])))
    repo=N(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=None),read=AsyncMock(return_value=current),
        now=AsyncMock(return_value=datetime(2026,10,5,13,tzinfo=timezone.utc)))
    proposals=N(save_draft=AsyncMock(return_value={'saved':True}),market=N(snapshot=AsyncMock(side_effect=AssertionError('A historical reference is not live pricing.'))))
    service=N(repository=repo,proposals=proposals)
    body=dict(expected_version=1,groups=spec.groups,exit_profile=profile,entry_policy=spec.entry_policy,
        order_policy=spec.order_policy,risk_policy=spec.risk_policy,exit_policy=spec.exit_policy.model_copy(update=dict(trailing_activation_profit='0.2',trailing_distance='0.1')),
        price_inputs=[x.model_copy(update=dict(selected_source='MANUAL',manual_price=spec.exit_policy.rule.leg_prices[i].entry,override_reason='Explicit historical premarket reference.')) for i,x in enumerate(draft.price_inputs)],
        adverse_buffer=draft.adverse_buffer,total_fee_bound_cash=draft.total_fee_bound_cash)
    request=PlanPreferences(**body)
    with patch('src.options_service.analysis_context.current_analysis_target',AsyncMock(return_value=spec.execution_target)),patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,N()))):
        assert await save_preferences(service,spec.basket_id,request,'owner','command')=={'saved':True}
    chosen=proposals.save_draft.await_args.args[0].spec
    assert chosen.plan_profile==profile
    assert [p.model_dump() for p in chosen.template_pins]==[profile_pin(profile)]
    assert not any(p.template_id=='T01' for p in chosen.template_pins), 'Do not claim a quote-pricing calculation was performed.'
    assert chosen.exit_policy.rule is None
    assert chosen.exit_policy.trailing_enabled==(profile=='T07')
    assert chosen.confirmation.manual_override_reason=='Explicit historical premarket reference.; Explicit historical premarket reference.'
    proposals.market.snapshot.assert_not_awaited()
    assert not hasattr(service,'start')


def test_trailing_profile_cannot_be_selected_without_its_explicit_terms():
    with pytest.raises(OptionDomainError,match='TRAILING_TERMS_REQUIRED'):
        configure_exit_profile(dict(trailing_distance=None,trailing_activation_profit=None),'T07')


def test_time_profile_is_the_same_configuration_as_native_quote_alternative():
    policy=dict(rule={'mode':'net'},profit_gate={'old':True},trailing_enabled=True,trailing_distance='1',trailing_activation_profit='2',due_at='2026-10-23T19:45:00Z')
    copy=configure_exit_profile(policy,'T09')
    assert copy['rule'] is None and copy['profit_gate'] is None and not copy['trailing_enabled']
    assert copy['due_at']==policy['due_at'] and policy['trailing_enabled'] is True
