from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.options_service.preferences import PlanPreferences, save_preferences
from tests.options.test_workspace_estimate_proof import saved


@pytest.mark.asyncio
async def test_explicit_income_application_keeps_entry_proof_and_creates_reviewed_overnight_draft():
    draft=saved();raw=draft.spec.model_dump(mode='json')
    for leg in raw['legs']:
        leg['ratio'] *= -1
        leg['contract']['expiry']='2026-11-20'
        leg['contract']['contract_id']='opt_'+content_hash('CanonicalContract',leg['contract'])
    for binding,leg in zip(raw['bindings'],raw['legs']):
        binding.update(contract_id=leg['contract']['contract_id'],metadata_hash=digest(leg['contract']))
    raw['order_policy']['entry_signed_limit']='-1.5'
    raw['exit_policy'].update(initial_stop_value='-2',take_profit_value='-1.3',trailing_enabled=False)
    refs=raw['exit_policy']['rule']['leg_prices']
    refs[0].update(stop='3.25',take_profit='2.9');refs[1].update(stop='1.25',take_profit='1.6')
    spec=OptionExecutionSpec.model_validate(raw)
    policy=dict(short_abs_delta=dict(min='0.2',max='0.35'),preferred_dte=45,min_credit_width_ratio='0.2',
        take_profit_fraction='0.5',stop_loss_credit_multiple='2',exit_dte=21,collateral_mode='DEFINED_RISK')
    current=dict(resource_version=1,plan=None,execution_target=spec.execution_target.model_dump(mode='json'),
        origin=dict(selection=dict(legs=raw['legs'],premium_income_policy=policy,content_hash='a'*64)))
    @asynccontextmanager
    async def sessions():yield None
    proposals=N(save_draft=AsyncMock(return_value={'saved':True}))
    repo=N(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=None),read=AsyncMock(return_value=current),
        now=AsyncMock(return_value=utc_datetime('2026-10-05T14:00:00Z')))
    service=N(repository=repo,proposals=proposals)
    request=PlanPreferences(exit_profile="T09",expected_version=1,groups=spec.groups,entry_policy=spec.entry_policy,order_policy=spec.order_policy,
        exit_policy=spec.exit_policy,risk_policy=spec.risk_policy,price_inputs=draft.price_inputs,
        adverse_buffer=draft.adverse_buffer,total_fee_bound_cash=draft.total_fee_bound_cash,
        valuation_scenario=spec.valuation_scenario,workspace_estimate_id='estimate',workspace_estimate_hash='a'*64,apply_premium_income=True)
    with patch('src.options_service.analysis_context.current_analysis_target',AsyncMock(return_value=spec.execution_target)), \
         patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,None))):
        assert await save_preferences(service,spec.basket_id,request,'owner','apply-income')=={'saved':True}
    sent=proposals.save_draft.call_args.args[0]
    assert sent.spec.order_policy==spec.order_policy
    assert sent.spec.exit_policy.rule.mode=='net' and sent.spec.plan_profile=='T09'
    assert sent.spec.template_pins[0].template_id=='local-release:T09'
    assert sent.spec.exit_policy.initial_stop_value=='-4.5' and sent.spec.exit_policy.take_profit_value=='-0.75'
    assert sent.spec.exit_policy.due_at=='2026-10-30T04:00:00Z'
    assert sent.spec.exit_policy.overnight=='REVIEW_DAILY' and sent.spec.entry_policy.mode=='MANUAL_START'
    assert sent.workspace_estimate_id=='estimate'
