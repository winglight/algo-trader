from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.model_entry import MODEL_ENTRY_VERSION, OptionModelEntryPolicy
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.options_service.preferences import PlanPreferences, save_preferences
from tests.options.test_workspace_estimate_proof import saved


def model_draft():
    draft=saved().model_dump(mode='json')
    raw=draft['spec']
    raw['template_pins']=[dict(template_id='test-model-T05',version=1,kind='PRICING',content_hash='a'*64)]
    raw['algorithm_versions']['entry']=MODEL_ENTRY_VERSION
    raw['order_policy']['max_adverse_slippage']='0'
    spec=OptionExecutionSpec.model_validate(raw)
    policy=OptionModelEntryPolicy(spec_hash=content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),
        template_pin=spec.template_pins[0],kind='T05',target_at='2026-10-05T19:00:00Z',adverse_buffer=draft['adverse_buffer'],
        profit_cap=dict(target_prices=['603'],iv_shift_decimal='0',minimum_profit_cash='10',
            round_trip_fee_bound_cash='4',exit_spread_bound_cash='2',cash_basis='TOTAL_GROUPS'))
    draft.update(spec=spec.model_dump(mode='json'),model_policy=policy.model_dump(mode='json'))
    return draft


def setup(draft,confirmed=False):
    spec=OptionExecutionSpec.model_validate(draft['spec'])
    @asynccontextmanager
    async def sessions():yield None
    current=dict(resource_version=1,execution_target=spec.execution_target.model_dump(mode='json'),
        draft=None if confirmed else draft,plan=dict(version=spec.plan_version,spec=draft['spec']) if confirmed else None,
        plan_reference_snapshot=dict(model_policy=draft['model_policy']) if confirmed else None,
        origin=dict(selection=dict(content_hash=spec.selection_hash,legs=[x.model_dump(mode='json') for x in spec.legs])))
    repo=N(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=None),read=AsyncMock(return_value=current),
        now=AsyncMock(return_value=datetime(2026,10,5,13,tzinfo=timezone.utc)))
    service=N(repository=repo,proposals=N(save_draft=AsyncMock(return_value={'saved':True})))
    body=dict(expected_version=1,exit_profile=None,groups=spec.groups,entry_policy=spec.entry_policy.model_dump(mode='json'),
        order_policy=spec.order_policy.model_dump(mode='json'),risk_policy=spec.risk_policy.model_dump(mode='json'),
        exit_policy=spec.exit_policy.model_dump(mode='json'),valuation_scenario=spec.valuation_scenario,
        price_inputs=[dict(leg_id=r.leg_id,selected_source='MANUAL',manual_price=r.entry,override_reason='Explicit edited plan reference.') for r in spec.exit_policy.rule.leg_prices],
        adverse_buffer=draft['adverse_buffer'],total_fee_bound_cash=draft['total_fee_bound_cash'])
    return service,body,spec


async def save(service,body,spec):
    with patch('src.options_service.analysis_context.current_analysis_target',AsyncMock(return_value=spec.execution_target)), \
         patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,N()))):
        return await save_preferences(service,spec.basket_id,PlanPreferences(**body),'owner','command')


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed',[False,True])
async def test_price_and_parameter_edits_retain_adopted_model_terms_and_rebind_next_draft(confirmed):
    draft=model_draft();service,body,spec=setup(draft,confirmed)
    body['order_policy']['entry_signed_limit']='1.4'
    body['exit_policy']['rule']['leg_prices'][0]['entry']='2.9'
    body['price_inputs'][0]['manual_price']='2.9'
    body['order_policy']['cancel_timeout_ms']=12000
    assert await save(service,body,spec)=={'saved':True}
    sent=service.proposals.save_draft.await_args.args[0]
    assert sent.spec.template_pins==spec.template_pins
    assert sent.spec.algorithm_versions.entry==MODEL_ENTRY_VERSION
    assert sent.spec.order_policy.entry_signed_limit=='1.4'
    assert sent.spec.order_policy.cancel_timeout_ms==12000
    assert sent.model_policy.profit_cap.model_dump(mode='json')==draft['model_policy']['profit_cap']
    assert sent.model_policy.spec_hash!=draft['model_policy']['spec_hash']
    sent.model_policy.check_spec(sent.spec)
    assert sent.spec.plan_version==(spec.plan_version+1 if confirmed else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['buffer','opinion','trigger'])
async def test_changed_model_terms_require_explicit_recalculation(change):
    service,body,spec=setup(model_draft())
    if change=='buffer':body['adverse_buffer']='0.04'
    elif change=='opinion':body['valuation_scenario']=spec.valuation_scenario.model_copy(update=dict(algorithm='current'))
    else:body['entry_policy']['underlying_trigger']=dict(direction='AT_OR_ABOVE',level='601')
    with pytest.raises(OptionDomainError,match='MODEL_TERMS_RECALCULATION_REQUIRED'):
        await save(service,body,spec)
    service.proposals.save_draft.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_exit_profile_switch_removes_old_model_execution_companion():
    service,body,spec=setup(model_draft());body['exit_profile']='T09'
    assert await save(service,body,spec)=={'saved':True}
    sent=service.proposals.save_draft.await_args.args[0]
    assert sent.model_policy is None and sent.spec.plan_profile=='T09'
    assert sent.spec.algorithm_versions.entry=='option-entry-1.0.0'
    assert [p.template_id for p in sent.spec.template_pins]==['local-release:T09']
    assert sent.spec.exit_policy.rule==spec.exit_policy.rule


@pytest.mark.asyncio
async def test_null_choice_cannot_invent_an_algorithm_for_new_unselected_plan():
    draft=model_draft();draft['spec']['template_pins']=[]
    service,body,spec=setup(draft)
    with pytest.raises(OptionDomainError,match='ALGORITHM_SELECTION_REQUIRED'):
        await save(service,body,spec)
    service.proposals.save_draft.assert_not_awaited()
