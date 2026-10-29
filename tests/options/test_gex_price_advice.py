from copy import deepcopy
from dataclasses import dataclass
from contextlib import asynccontextmanager
from datetime import datetime,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,patch

import pytest
from ati_shared_sdk.common.options.algorithm_providers import analyze_chain, RULE_HASH
from ati_shared_sdk.common.options.gex_pricing import PRICING_HASH
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service import algorithm_pricing as module
from tests.options.test_workspace_estimate_proof import saved

NOW=datetime(2026,10,5,14,tzinfo=timezone.utc)


@dataclass
class CatalogQuery:
    cursor: str | None = None


@pytest.mark.asyncio
async def test_native_catalog_keeps_pagination_after_an_empty_intermediate_page():
    contract=N(canonical_id='native-contract')
    market=N(contracts=AsyncMock(side_effect=[N(contracts=[],next_cursor='next',complete=False),
        N(contracts=[contract],next_cursor=None,complete=True)]))
    assert await module.native_contracts(market,'target',CatalogQuery())==(contract,)
    assert [call.args[1].cursor for call in market.contracts.await_args_list]==[None,'next']


@pytest.mark.asyncio
async def test_native_catalog_rejects_duplicate_contracts_and_incomplete_final_pages():
    contract=N(canonical_id='native-contract')
    for pages in ([N(contracts=[contract],next_cursor='next',complete=False),
                   N(contracts=[contract],next_cursor=None,complete=True)],
                  [N(contracts=[contract],next_cursor=None,complete=False)]):
        with pytest.raises(OptionDomainError,match='CHAIN_SNAPSHOT_INCOMPLETE'):
            await module.native_contracts(N(contracts=AsyncMock(side_effect=pages)),'target',CatalogQuery())


def request_for(draft):
    return module.GexPriceAdvice(expected_version=draft.expected_version,scenario=draft.spec.valuation_scenario,
        groups=draft.spec.groups,adverse_buffer=draft.adverse_buffer,total_fee_bound_cash=draft.total_fee_bound_cash,
        risk_budget_cash=draft.spec.risk_policy.max_loss_cash,purpose='RESEARCH',include_model=True)


def service():
    draft=saved()
    @asynccontextmanager
    async def sessions():yield N(execute=AsyncMock())
    repo=N(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=None),read=AsyncMock(return_value=dict(
        resource_version=draft.expected_version,draft=draft.model_dump(mode='json'),plan=None,origin=dict(selection=dict(legs=[l.model_dump(mode='json') for l in draft.spec.legs])))),
        now=AsyncMock(return_value=NOW),version=lambda *_:None,receipt=AsyncMock(),operation_id=lambda *_:'frozen-price-result')
    return N(repository=repo,proposals=N(),guard=N(current=AsyncMock(return_value=draft.spec.execution_target),guard=AsyncMock())),draft


def test_gex_contract_rejects_view_regime_and_execution_mode_and_preserves_legacy_wire():
    s,draft=service();body=request_for(draft).model_dump(mode='json')
    for field in ('independent_view','user_regime','selected_template_id','start'):
        with pytest.raises(ValueError):module.GexPriceAdvice.model_validate({**body,field:True})
    body['purpose']='ENTRY'
    with pytest.raises(ValueError,match='ALGORITHM_INPUT_CONFLICT'):module.GexPriceAdvice.model_validate(body)
    assert 'price_algorithm_adoption' not in draft.model_dump(mode='json')
    assert 'model_policy' not in draft.model_dump(mode='json')


@pytest.mark.asyncio
async def test_missing_chain_returns_retained_honest_result_without_plan_ai_or_model_calls():
    s,draft=service();request=request_for(draft)
    chain=analyze_chain(dict(snapshot_id='empty',source_hash='a'*64,underlying='SPY',as_of='2026-10-05T14:00:00Z',
        spot=None,spot_at=None,source='TEST_ONLY',complete=False,legs=[]),[])
    with patch.object(module,'native_chain',AsyncMock(return_value=chain)),patch.object(module,'estimate_workspace',AsyncMock()) as estimate:
        result=await module.create(s,draft.spec.basket_id,request,'owner','key')
    assert result['availability']=='UNAVAILABLE' and result['advice'] is None
    assert result['chain_result']['derived_features']['gross_gamma_proxy'] is None
    assert not result['execution_authority']
    estimate.assert_not_awaited();s.repository.receipt.assert_awaited_once()
    assert not hasattr(s,'start') and not hasattr(s,'save_plan') and not hasattr(s,'algorithm_advisor')


@pytest.mark.asyncio
async def test_idempotent_recovery_returns_original_result_without_rereading_market():
    s,draft=service();prior=dict(result_id='old',expires_at='2026-10-05T14:00:00Z')
    s.repository.previous.return_value=prior
    with patch.object(module,'native_chain',AsyncMock()) as market:
        assert await module.create(s,draft.spec.basket_id,request_for(draft),'owner','same-key')==prior
    market.assert_not_awaited();s.repository.read.assert_not_awaited()


def price_result(draft):
    refs=draft.spec.exit_policy.rule.leg_prices
    return dict(result_id='price-id',snapshot_hash='e'*64,provider_content_hash=module.PRICE_PROVIDER_HASH,provider_version='2.3.0',
        resource_version=draft.expected_version,expires_at='2026-10-05T14:02:00Z',
        execution_target=draft.spec.execution_target.model_dump(mode='json'),fixed_legs=[l.model_dump(mode='json') for l in draft.spec.legs],
        request=dict(risk_budget_cash=draft.spec.risk_policy.max_loss_cash,groups=draft.spec.groups,adverse_buffer=draft.adverse_buffer,total_fee_bound_cash=draft.total_fee_bound_cash,quote_source='B'),
        advice=dict(pricing_content_hash=PRICING_HASH,field_groups=[dict(group_id='sl_prices',available=True,signed_net_value=draft.spec.exit_policy.initial_stop_value,
            leg_prices=[dict(leg_id=ref.leg_id,price=ref.stop) for ref in refs])]))


@pytest.mark.asyncio
async def test_draft_adoption_checks_exact_evidence_all_fixed_legs_and_selected_complete_groups():
    s,draft=service();result=price_result(draft)
    adoption=module.PriceAlgorithmAdoption(result_id='price-id',snapshot_hash=result['snapshot_hash'],selected_group_ids=['sl_prices'],manual_conflicts_confirmed=True)
    with patch.object(module,'read',AsyncMock(return_value=result)):
        evidence=await module.validate_adoption(s.repository,None,draft.spec.basket_id,'owner',adoption,draft)
        assert evidence['source']=='gex_rules' and not evidence['execution_authority']
        for changes,code in [({'expected_version':2},'ALGORITHM_INPUT_CHANGED'),({'adverse_buffer':'0.04'},'ALGORITHM_INPUT_CHANGED')]:
            with pytest.raises(OptionDomainError,match=code):
                await module.validate_adoption(s.repository,None,draft.spec.basket_id,'owner',adoption,draft.model_copy(update=changes))
        with pytest.raises(OptionDomainError,match='MANUAL_OVERRIDE_CONFLICT'):
            await module.validate_adoption(s.repository,None,draft.spec.basket_id,'owner',adoption.model_copy(update={'manual_conflicts_confirmed':False}),draft)
        with pytest.raises(OptionDomainError,match='ALGORITHM_GROUP_INVALID'):
            await module.validate_adoption(s.repository,None,draft.spec.basket_id,'owner',adoption.model_copy(update={'selected_group_ids':['tp_prices']}),draft)
        result['expires_at']='2026-10-05T14:00:00Z'
        with pytest.raises(OptionDomainError,match='RESULT_EXPIRED'):
            await module.validate_adoption(s.repository,None,draft.spec.basket_id,'owner',adoption,draft)


@pytest.mark.asyncio
async def test_plan_adoption_uses_economic_terms_without_pinning_quote_source_account():
    from src.options_service.plan_binding import plan_spec
    s,draft=service();result=price_result(draft)
    neutral=draft.model_copy(update={'spec':plan_spec(draft.spec)})
    adoption=module.PriceAlgorithmAdoption(result_id='price-id',snapshot_hash=result['snapshot_hash'],
        selected_group_ids=['sl_prices'],manual_conflicts_confirmed=True)
    with patch.object(module,'read',AsyncMock(return_value=result)):
        evidence=await module.validate_adoption(s.repository,None,draft.spec.basket_id,'owner',adoption,neutral)
        assert evidence['source']=='gex_rules' and not hasattr(neutral.spec,'execution_target')
        different=neutral.model_copy(update={'spec':neutral.spec.model_copy(update={'groups':neutral.spec.groups+1})})
        with pytest.raises(OptionDomainError,match='ALGORITHM_INPUT_CHANGED'):
            await module.validate_adoption(s.repository,None,draft.spec.basket_id,'owner',adoption,different)


def test_runtime_preview_tracks_positions_orders_and_versions_but_not_market_ticks():
    value=dict(round_id='r1',resource_version=3,control_context=dict(protection_version=4),protection=dict(
        market_evidence=dict(observed_at='earlier'),orders_evidence=dict(lots=[dict(lot_id='lot',leg_id='leg',signed_remaining_contracts=2,reserved_close_contracts=0)],
            groups=[dict(resource_version=7,order_group=dict(order_group_id='group',filled_groups=1,remaining_groups=1,status='PARTIALLY_FILLED'))])))
    frozen=module.runtime_ref(value);copy=deepcopy(value);copy['protection']['market_evidence']['observed_at']='later'
    assert module.runtime_ref(copy)==frozen
    copy['protection']['orders_evidence']['lots'][0]['signed_remaining_contracts']=1
    assert module.runtime_ref(copy)!=frozen
    copy=deepcopy(value);copy['protection']['orders_evidence']['groups'][0]['resource_version']=8
    assert module.runtime_ref(copy)!=frozen


@pytest.mark.asyncio
async def test_runtime_adoption_rejects_unselected_changes_and_intervening_fills():
    from src.options_service.controls import RevisePricesRound
    s,draft=service();result=price_result(draft)
    live=draft.spec.exit_policy.model_dump(mode='json')
    fresh=dict(round_id='r1',resource_version=3,control_context=dict(protection_version=4,exit_policy=live),protection={})
    result['runtime_ref']=module.runtime_ref(fresh)
    body=RevisePricesRound(context=draft.spec.execution_target,expected_version=3,expected_protection_version=4,
        new_stop_value=live['initial_stop_value'],exit_policy=draft.spec.exit_policy,reason='explicit confirmed GEX change',
        price_algorithm_adoption=dict(result_id='price-id',snapshot_hash=result['snapshot_hash'],selected_group_ids=['sl_prices'],manual_conflicts_confirmed=True))
    entry=N(context=draft.spec.execution_target,spec=draft.spec)
    with patch.object(module,'read',AsyncMock(return_value=result)),patch('src.options_service.round_views.read_round',AsyncMock(return_value=fresh)):
        await module.validate_runtime_adoption(s,dict(round_id='r1',basket_id=draft.spec.basket_id),entry,body,'owner')
        changed=body.model_copy(update={'exit_policy':body.exit_policy.model_copy(update={'due_at':'2026-10-06T20:00:00Z'})})
        with pytest.raises(OptionDomainError,match='PLAN_CONSTRAINT_CONFLICT'):
            await module.validate_runtime_adoption(s,dict(round_id='r1',basket_id=draft.spec.basket_id),entry,changed,'owner')
        fresh['protection']['orders_evidence']=dict(lots=[dict(lot_id='new-fill',leg_id='long600',signed_remaining_contracts=1)])
        with pytest.raises(OptionDomainError,match='POSITION_CHANGED'):
            await module.validate_runtime_adoption(s,dict(round_id='r1',basket_id=draft.spec.basket_id),entry,body,'owner')
