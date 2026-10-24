"""ENTRY A/B suggestions cannot launder stale/unsynchronized market evidence."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec, Quote
from src.options_service.repository import LocalOptionsRepository
from src.options_service.workspace_estimates import WorkspaceEstimate, estimate_workspace


def setup():
    fixture=json.loads((Path(__file__).resolve().parents[1]/'orders/fixtures/options-journal.json').read_text())
    spec=OptionExecutionSpec.model_validate(fixture['spec']);target=spec.execution_target
    clock=[datetime(2026,10,5,14,tzinfo=timezone.utc)];active=[0]
    @asynccontextmanager
    async def sessions():
        active[0]+=1
        try:yield None
        finally:active[0]-=1
    current=dict(resource_version=1,origin=dict(selection=dict(legs=fixture['spec']['legs'])))
    repo=N(sessions=sessions,basket=AsyncMock(return_value={'resource_version':1}),previous=AsyncMock(return_value=None),
        read=AsyncMock(return_value=current),now=AsyncMock(side_effect=lambda session:clock[0]),
        version=LocalOptionsRepository.version,receipt=AsyncMock(),operation_id=lambda *args:'estimate')
    quotes=[Quote(contract_id=leg.contract.contract_id,bid='1',ask='1.1',bid_size=10,ask_size=10,
        as_of=utc_string(clock[0]),received_at=utc_string(clock[0]),provider=target.broker,
        feed='OPRA',quality='EXECUTABLE',delta=None,gamma=None,vega_per_vol_point=None,theta_per_day=None,
        iv_decimal=None,greeks_source=None,greeks_as_of=None,oi=None,oi_date=None) for leg in spec.legs]
    snapshot=N(quotes=quotes,feed='OPRA',executable=True,quality_reasons=[],observed_at=utc_string(clock[0]),expires_at=utc_string(clock[0]+timedelta(seconds=3)),model_dump=lambda **kwargs:{'retained':True})
    async def read_snapshot(query):
        assert active[0]==0,'No SQL transaction spans remote market wait'
        return snapshot
    market=N(snapshot=AsyncMock(side_effect=read_snapshot))
    guard=N(guard=AsyncMock(),current=AsyncMock(return_value=target))
    service=N(repository=repo,guard=guard,proposals=N(market=market,feed='OPRA'))
    request=WorkspaceEstimate(expected_version=1,scenario=dict(algorithm='quote',opinion_enabled=False,path='none',entry_spot='0',stop_spot='0',target_spot='0',iv_shift_points='0',target_profit_cash='0',target_at=None,entry_at=None),groups=1,adverse_buffer='0',total_fee_bound_cash='0',risk_budget_cash='100')
    caps=N(observed_at=utc_string(clock[0]),expires_at=utc_string(clock[0]+timedelta(seconds=30)))
    return service,request,snapshot,clock,spec,caps


@pytest.mark.asyncio
@pytest.mark.parametrize('failure,expected', [('stale','QUOTE_STALE'),('skew','QUOTE_LEG_SKEW'),('nonexecutable','QUOTE_NOT_EXECUTABLE'),('source','DATA_ENTITLEMENT_DENIED'),('future','QUOTE_FUTURE')])
async def test_invalid_snapshot_rejected_before_calculation_or_receipt(failure,expected):
    service,request,snapshot,clock,spec,caps=setup()
    if failure=='stale':
        snapshot.quotes=[q.model_copy(update={'as_of':utc_string(clock[0]-timedelta(seconds=4))}) for q in snapshot.quotes]
    elif failure=='skew':snapshot.quotes[0]=snapshot.quotes[0].model_copy(update={'as_of':utc_string(clock[0]-timedelta(milliseconds=1500))})
    elif failure=='nonexecutable':snapshot.executable=False
    elif failure=='future':snapshot.quotes[0]=snapshot.quotes[0].model_copy(update={'as_of':utc_string(clock[0]+timedelta(seconds=1)),'received_at':utc_string(clock[0]+timedelta(seconds=1))})
    else:snapshot.quotes[0]=snapshot.quotes[0].model_copy(update={'provider':'IBKR'})
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))),patch('src.options_service.workspace_estimates.workspace_prices',return_value=[]) as calculate:
        with pytest.raises(OptionDomainError) as error:await estimate_workspace(service,spec.basket_id,request,'owner','command')
        assert error.value.code==expected
        assert snapshot.observed_at in error.value.message
        calculate.assert_not_called()
    service.repository.receipt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure,expected',[('expired','QUOTE_STALE'),('expiry_only','QUOTE_STALE'),('generation','EXECUTION_TARGET_CHANGED'),('version','RESOURCE_VERSION_CONFLICT')])
async def test_recheck_after_slow_calculation_before_committing(failure,expected):
    service,request,snapshot,clock,spec,caps=setup()
    if failure=='expiry_only':snapshot.expires_at=utc_string(clock[0]+timedelta(milliseconds=500))
    def compute(*args,**kwargs):
        if failure=='expired':clock[0]+=timedelta(seconds=4)
        elif failure=='expiry_only':clock[0]+=timedelta(seconds=1)
        elif failure=='generation':service.guard.current.return_value=spec.execution_target.model_copy(update={'expected_generation':8})
        else:service.repository.basket.return_value={'resource_version':2}
        return []
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))),patch('src.options_service.workspace_estimates.workspace_prices',side_effect=compute):
        with pytest.raises(OptionDomainError) as error:await estimate_workspace(service,spec.basket_id,request,'owner','command')
        assert error.value.code==expected
    service.repository.receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_key_concurrent_result_replays_after_remote_wait():
    service,request,snapshot,clock,spec,caps=setup();retained={'estimate_id':'same-key-retained'}
    service.repository.previous.side_effect=[None,retained]
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))),patch('src.options_service.workspace_estimates.workspace_prices',return_value=[]):
        assert await estimate_workspace(service,spec.basket_id,request,'owner','command')==retained
    service.repository.receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_fresh_coherent_snapshot_retains_timestamp_without_authority():
    service,request,snapshot,clock,spec,caps=setup()
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))):
        result=await estimate_workspace(service,spec.basket_id,request,'owner','command')
    assert result['execution_authority'] is False
    assert result['estimated_at']==snapshot.observed_at
    assert len(result['price_layers'])==len(spec.legs)
    service.repository.receipt.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['draft', 'plan'])
async def test_estimate_uses_saved_quote_limits_without_changing_source_clocks(source):
    service,request,snapshot,clock,spec,caps=setup()
    saved=spec.model_dump(mode='json')
    saved['entry_policy'].update(max_quote_age_ms=5000,max_leg_skew_ms=5000)
    service.repository.read.return_value[source]={'spec':saved}
    snapshot.quotes[0]=snapshot.quotes[0].model_copy(update={'as_of':utc_string(clock[0]-timedelta(seconds=4))})
    original=[q.as_of for q in snapshot.quotes]
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))):
        result=await estimate_workspace(service,spec.basket_id,request,'owner','saved-limits')
    query=service.proposals.market.snapshot.call_args.args[0]
    assert (query.max_age_ms,query.max_leg_skew_ms)==(5000,5000)
    assert [layer['a']['as_of'] for layer in result['price_layers']]==original
    assert [q.as_of for q in snapshot.quotes]==original
    assert result['execution_authority'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('failure,expected', [('stale','QUOTE_STALE'),('skew','QUOTE_LEG_SKEW'),('expiry','QUOTE_STALE')])
async def test_saved_limits_still_reject_stale_skewed_or_expired_evidence(failure,expected):
    service,request,snapshot,clock,spec,caps=setup()
    saved=spec.model_dump(mode='json')
    saved['entry_policy'].update(max_quote_age_ms=5000,max_leg_skew_ms=2000)
    service.repository.read.return_value['draft']={'spec':saved}
    age=6 if failure=='stale' else 3
    snapshot.quotes[0]=snapshot.quotes[0].model_copy(update={'as_of':utc_string(clock[0]-timedelta(seconds=age))})
    if failure=='expiry':snapshot.expires_at=utc_string(clock[0])
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))),patch('src.options_service.workspace_estimates.workspace_prices') as calculate:
        with pytest.raises(OptionDomainError) as error:
            await estimate_workspace(service,spec.basket_id,request,'owner','saved-limits')
    assert error.value.code==expected
    calculate.assert_not_called()
    service.repository.receipt.assert_not_awaited()


def test_workspace_limits_prefer_saved_draft_and_preserve_defaults_for_new_basket():
    from src.options_service.workspace_estimates import workspace_quote_limits
    assert workspace_quote_limits({})==dict(max_age_ms=3000,max_leg_skew_ms=1000)
    current=dict(draft=dict(spec=dict(entry_policy=dict(max_quote_age_ms=2000,max_leg_skew_ms=500))),
        plan=dict(spec=dict(entry_policy=dict(max_quote_age_ms=5000,max_leg_skew_ms=5000))))
    assert workspace_quote_limits(current)==dict(max_age_ms=2000,max_leg_skew_ms=500)


@pytest.mark.asyncio
async def test_research_estimate_keeps_last_option_clock_and_stale_warning_without_entry_authority():
    service,request,snapshot,clock,spec,caps=setup()
    request=request.model_copy(update={'purpose':'RESEARCH'})
    yesterday=utc_string(clock[0]-timedelta(hours=18))
    snapshot.quotes=[q.model_copy(update={'as_of':yesterday,'quality':'STALE'}) for q in snapshot.quotes]
    snapshot.executable=False;snapshot.expires_at=yesterday
    snapshot.quality_reasons=['QUOTE_STALE','QUOTE_NOT_EXECUTABLE']
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))):
        result=await estimate_workspace(service,spec.basket_id,request,'owner','research')
    assert service.proposals.market.snapshot.call_args.args[0].purpose=='RESEARCH'
    assert result['execution_authority'] is False
    assert result['quote_basis']=='LAST_KNOWN_RESEARCH_OBSERVATION'
    assert 'QUOTE_STALE' in result['quote_warnings']
    assert all(layer['a']['as_of']==yesterday for layer in result['price_layers'])
    # The same retained source still fails the actual opening freshness gate.
    from src.options_service.workspace_estimates import estimate_quote_check
    query=service.proposals.market.snapshot.call_args.args[0].model_copy(update={'purpose':'ENTRY'})
    with pytest.raises(OptionDomainError,match='QUOTE_STALE'):
        estimate_quote_check(snapshot,query,clock[0])


@pytest.mark.asyncio
@pytest.mark.parametrize('failure,code',[('crossed','QUOTE_CROSSED'),('missing','QUOTE_MISSING'),('future','QUOTE_FUTURE'),('source','DATA_ENTITLEMENT_DENIED')])
async def test_research_cannot_hide_corrupt_missing_future_or_foreign_quotes(failure,code):
    service,request,snapshot,clock,spec,caps=setup()
    request=request.model_copy(update={'purpose':'RESEARCH'})
    changes={'crossed':{'bid':'2'},'missing':{'ask':None},'future':{'as_of':utc_string(clock[0]+timedelta(seconds=1))},'source':{'provider':'IBKR'}}[failure]
    snapshot.quotes[0]=snapshot.quotes[0].model_copy(update=changes)
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))):
        with pytest.raises(OptionDomainError) as error:
            await estimate_workspace(service,spec.basket_id,request,'owner','research')
    assert error.value.code==code
    service.repository.receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_indicative_reference_stays_research_only_and_keeps_source_time():
    service,request,snapshot,clock,spec,caps=setup()
    snapshot.feed='INDICATIVE';snapshot.executable=False
    snapshot.quotes=[q.model_copy(update={'feed':'INDICATIVE','quality':'RESEARCH_ONLY','reference_pricing_allowed':True}) for q in snapshot.quotes]
    snapshot.quality_reasons=['QUOTE_NOT_EXECUTABLE:'+leg.leg_id for leg in spec.legs]
    service.proposals.feed='INDICATIVE'
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))):
        result=await estimate_workspace(service,spec.basket_id,request,'owner','command')
    assert result['execution_authority'] is False and snapshot.executable is False
    assert result['quote_basis']=='AUTHORIZED_REFERENCE'
    assert len(result['quote_warnings'])==len(spec.legs)
    assert [layer['a']['as_of'] for layer in result['price_layers']]==[q.as_of for q in snapshot.quotes]
    assert all(layer['a']['quality']=='RESEARCH_ONLY' for layer in result['price_layers'])


@pytest.mark.asyncio
async def test_indicative_without_explicit_reference_permission_is_rejected():
    service,request,snapshot,clock,spec,caps=setup()
    snapshot.feed='INDICATIVE';snapshot.executable=False
    snapshot.quotes=[q.model_copy(update={'feed':'INDICATIVE','quality':'RESEARCH_ONLY','reference_pricing_allowed':False}) for q in snapshot.quotes]
    with patch('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,caps))):
        with pytest.raises(OptionDomainError) as error:await estimate_workspace(service,spec.basket_id,request,'owner','command')
    assert error.value.code=='QUOTE_NOT_EXECUTABLE'
    service.repository.receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_error_http_envelope_keeps_code_and_original_timing():
    from src.options_service.workspace_estimates import estimate_quote_check
    from ati_shared_sdk.common.options.market import OptionMarketQuery
    from ati_shared_sdk.common.options.http_errors import option_error_response
    service,request,snapshot,clock,spec,caps=setup()
    snapshot.expires_at=utc_string(clock[0]-timedelta(milliseconds=1))
    query=OptionMarketQuery(context=spec.execution_target,legs=spec.legs,bindings=spec.bindings,purpose='ENTRY',feed='OPRA',max_age_ms=3000,max_leg_skew_ms=1000)
    with pytest.raises(OptionDomainError) as error:estimate_quote_check(snapshot,query,clock[0])
    response=await option_error_response(N(state=N(request_id='isolated-regression')),error.value)
    body=json.loads(response.body)
    assert response.status_code==409 and body['error']['code']=='QUOTE_STALE'
    assert snapshot.observed_at in body['error']['message'] and snapshot.expires_at in body['error']['message']
