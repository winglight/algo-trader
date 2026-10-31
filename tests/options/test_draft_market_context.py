"""Market analysis follows the Runner without rewriting historical execution plans."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionExecutionSpec
from src.options_service.market_views import ChartHistoryQuery, frozen_market, AnalysisMarketContext, quote_frame


def setup_market(*, confirmed=False, status='DRAFT'):
    spec=json.loads((Path(__file__).resolve().parents[2]/'tests/orders/fixtures/options-journal.json').read_text())['spec']
    old=ExecutionTarget.model_validate(spec['execution_target'])
    fresh=ExecutionTarget(broker='ALPACA' if old.broker=='IBKR' else 'IBKR',environment='PAPER',account_id='different-account',profile_id='different-profile',expected_generation=1)
    basket=dict(resource_version=7,status=status,execution_target=old.model_dump(mode='json'),draft=None,
        plan=dict(plan_id='plan',spec=spec) if confirmed else None,
        origin=dict(selection=dict(legs=spec['legs']),bindings=[dict(canonical_id=b['contract_id'],broker_contract_id=b['provider_contract_id'],local_symbol=b['local_symbol'],exchange=b['exchange']) for b in spec['bindings']]))
    async def resolve(target,request):
        assert target==fresh
        return N(results=[N(canonical_id=contract.canonical_id,status='EXACT',contract=contract,
            binding=N(canonical_id=contract.canonical_id,broker_contract_id='new-native-'+str(i),local_symbol='new-symbol-'+str(i),exchange='new-exchange')) for i,contract in enumerate(request.contracts)])
    market=N(resolve=AsyncMock(side_effect=resolve))
    service=N(repository=N(read=AsyncMock(return_value=basket)),guard=N(guard=AsyncMock(),current=AsyncMock(return_value=fresh)),proposals=N(market=market))
    return service,basket,spec,old,fresh


@pytest.mark.asyncio
async def test_accepted_economic_legs_follow_current_adapter_without_execution_preferences():
    service,basket,spec,old,fresh=setup_market();original=deepcopy(basket)
    context,market=await frozen_market(service,'accepted','owner',None,7)
    assert isinstance(context,AnalysisMarketContext) and context.execution_target==fresh
    assert not hasattr(context,'order_policy') and not hasattr(context,'confirmation')
    assert context.plan_version==0 and [leg.model_dump(mode='json') for leg in context.legs]==spec['legs']
    assert [binding.provider_contract_id for binding in context.bindings]==['new-native-0','new-native-1']
    assert basket==original and basket['execution_target']==old.model_dump(mode='json')
    assert quote_frame(context,'provider_native',{},datetime.now(timezone.utc))['display_only']
    with pytest.raises(OptionDomainError,match='Refresh the saved analysis draft'):
        await frozen_market(service,'accepted','owner',None,6)
    with pytest.raises(OptionDomainError,match='Refresh the confirmed workspace plan'):
        await frozen_market(service,'accepted','owner','invented')
    with pytest.raises(ValueError,match='CHART_CONTEXT_REQUIRED'):
        ChartHistoryQuery(plan_id='plan',draft_version=7)


@pytest.mark.asyncio
async def test_confirmed_plan_history_is_not_rebound_when_market_adapter_changes():
    service,basket,spec,old,fresh=setup_market(confirmed=True,status='READY');original=deepcopy(basket)
    display,_=await frozen_market(service,'basket','owner','plan')
    assert display.execution_target==fresh and basket==original
    assert OptionExecutionSpec.model_validate(basket['plan']['spec']).execution_target==old
    assert display.plan_version==spec['plan_version']


@pytest.mark.asyncio
async def test_active_round_keeps_its_frozen_account_and_never_resolves_another_adapter():
    service,basket,spec,old,fresh=setup_market(confirmed=True,status='RUNNING')
    from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
    entry=OptionEntryRequest(context=old,spec=OptionExecutionSpec.model_validate(spec),command_id='open',
        round_id='round',order_group_id='group',intent_id='intent')
    service.repository.workspace_round=AsyncMock(return_value=dict(state='OPEN',entry_request=entry.model_dump(mode='json')))
    display,_=await frozen_market(service,'basket','owner','plan')
    assert display.execution_target==old
    service.guard.current.assert_not_awaited();service.proposals.market.resolve.assert_not_awaited()
    service.guard.guard.assert_awaited_once_with(old)


@pytest.mark.asyncio
async def test_an_ambiguous_current_contract_cannot_inherit_old_native_ids():
    service,*_=setup_market()
    service.proposals.market.resolve.side_effect=None
    service.proposals.market.resolve.return_value=N(results=[])
    with pytest.raises(OptionDomainError,match='resolve every economic leg'):
        await frozen_market(service,'basket','owner',None,7)


@pytest.mark.asyncio
async def test_stock_history_context_does_not_depend_on_option_qualification():
    service,basket,spec,old,fresh=setup_market()
    service.proposals.market.resolve.side_effect=OptionDomainError('OPTION_RESOURCE_DENIED','No option history')
    context,_=await frozen_market(service,'basket','owner',None,7,qualify=False)
    assert context.execution_target==fresh and context.bindings==[]
    assert [leg.model_dump(mode='json') for leg in context.legs]==spec['legs']
    service.proposals.market.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_execution_bindings_delegate_native_mapping_to_runner(monkeypatch):
    from src.options_service.analysis_context import execution_bindings
    from src.broker_runner.option_plan_binding import resolve_bindings
    from tests.broker_runner.test_option_economic_binding import fixture
    runtime,plan,fresh,_=fixture(monkeypatch)
    app=N()
    _,bindings,caps=await resolve_bindings(app,runtime,plan.legs)
    from algo_trader_broker_sdk import dataclass_to_payload
    service=N(guard=N(bind_contracts=AsyncMock(return_value={
        'bindings':[b.model_dump(mode='json') for b in bindings], 'capabilities':dataclass_to_payload(caps)})))
    result,_=await execution_bindings(service,plan.legs)
    assert result==bindings
    service.guard.bind_contracts.assert_awaited_once_with(plan.legs)
