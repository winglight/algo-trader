"""Historical reporting validates retained hashes, without new entry admission."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace as N

import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.options_service.retained_preparation import retained_reporting_preparation, round_preparation_session


def fixture():
    golden=json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())
    spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    reservation=golden['reservation_at_prepare'];session=golden['protection_at_prepare']
    session['plan_hash']=content_hash('OptionExecutionSpec',spec.model_dump(mode='json'))
    body=dict(context=spec.execution_target.model_dump(mode='json'),spec=spec.model_dump(mode='json'),
        round_id=session['round_id'],command_id=reservation['command_id'])
    request=N(context=spec.execution_target,spec=spec,round_id=session['round_id'],
        command_id=reservation['command_id'],model_dump=lambda **_:body)
    # Legacy calculations remain immutable source records, never current permits.
    risk=dict(request=body,account=dict(checkpoint=reservation['account_checkpoint'],legacy_semantics='retained-v1'),
        metrics=dict(required_buying_power=reservation['held_bp_cash'],incremental_max_loss_cash=reservation['held_risk_cash']))
    risk['evidence_hash']=digest(risk)
    raw=dict(request_hash=digest(body),reservation=reservation,protection=dict(session=session,
        spec=spec.model_dump(mode='json'),reservation_id=reservation['reservation_id'],
        entry_authorization=dict(claim_hash=reservation['claim_hash'],risk_evidence=risk)))
    return request,raw


def test_retained_reporting_uses_original_hashed_scope_and_does_not_rewrite_history():
    request,raw=fixture();before=deepcopy(raw)
    session,reservation=retained_reporting_preparation(request,raw)
    assert session.round_id==request.round_id and reservation.owner_id==request.round_id
    assert raw==before


@pytest.mark.parametrize('changed',['request_hash','risk_hash','context','plan','checkpoint','risk_amount'])
def test_reporting_never_accepts_changed_scope_hash_or_financial_amounts(changed):
    request,raw=fixture();risk=raw['protection']['entry_authorization']['risk_evidence']
    if changed=='request_hash':raw['request_hash']='0'*64
    if changed=='risk_hash':risk['evidence_hash']='0'*64
    if changed=='context':raw['reservation']['execution_target']['account_id']='different'
    if changed=='plan':raw['protection']['session']['plan_hash']='0'*64
    if changed=='checkpoint':raw['reservation']['account_checkpoint']='different'
    if changed=='risk_amount':
        risk['metrics']['incremental_max_loss_cash']='1'
        risk['evidence_hash']=digest({k:v for k,v in risk.items() if k!='evidence_hash'})
    with pytest.raises((OptionDomainError,ValueError)):
        retained_reporting_preparation(request,raw)


@pytest.mark.parametrize('state', ['PREPARING','OPEN_ACCEPTED','ARMED','EXIT_WORKING','CANCELED','BLOCKED'])
def test_historical_evidence_never_becomes_an_active_preparation(state):
    request,raw=fixture()
    # This deliberately retained legacy proof is valid for history only.
    with pytest.raises((OptionDomainError,ValueError)):
        round_preparation_session(dict(state=state,preparation=raw),request)


@pytest.mark.asyncio
async def test_closed_order_query_validates_retained_scope_without_current_connection_or_execution(monkeypatch):
    from unittest.mock import AsyncMock
    from src.options_service.execution_views import round_orders_evidence
    request,raw=fixture()
    current=dict(state='CLOSED',preparation=raw,entry_request={},basket_id='owned-basket')
    monkeypatch.setattr('src.options_service.execution_views.OptionEntryRequest.model_validate',lambda value:request)
    async def snapshot(query):
        return N(protection=N(query=query))
    service=N(repository=N(round=AsyncMock(return_value=current)),guard=N(guard=AsyncMock()),
              orders=N(research_snapshot=AsyncMock(side_effect=snapshot)))
    _,_,evidence=await round_orders_evidence(service,request.round_id,'owner')
    service.repository.round.assert_awaited_once_with(request.round_id,'owner')
    assert evidence.protection.query.round_id==request.round_id
    assert evidence.protection.query.context==request.context
    service.guard.guard.assert_not_awaited()
    raw['request_hash']='0'*64
    with pytest.raises(OptionDomainError):
        await round_orders_evidence(service,request.round_id,'owner')
    assert service.orders.research_snapshot.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['lifecycle','deliveries'])
async def test_closed_archives_preserve_original_scope_and_do_not_require_current_connection(monkeypatch,kind):
    from unittest.mock import AsyncMock
    from src.options_service import reconciliation_views,delivery_views
    request,raw=fixture()
    current=dict(state='CLOSED',preparation=raw,entry_request={},basket_id='owned-basket')
    module=reconciliation_views if kind=='lifecycle' else delivery_views
    monkeypatch.setattr(module.OptionEntryRequest,'model_validate',lambda value:request)
    monkeypatch.setattr(module,'frozen_round_metadata',AsyncMock(return_value={}))
    async def read(query):
        if kind=='lifecycle':
            return N(query=query,receipts=[],affected_lots={},next_sequence=0,has_more=False)
        return N(query=query,items=[],observed_at='2026-10-18T00:00:00Z',checkpoint='0'*64,has_more=False)
    current['resource_version']=1
    service=N(repository=N(round=AsyncMock(return_value=current)),guard=N(guard=AsyncMock()),
              orders=N(lifecycle_allocations=AsyncMock(side_effect=read),delivery_lots=AsyncMock(side_effect=read)))
    fn=module.lifecycle_page if kind=='lifecycle' else module.delivery_page
    page=await fn(service,request.round_id,'owner')
    assert page['items']==[]
    service.guard.guard.assert_not_awaited()
    call=service.orders.lifecycle_allocations if kind=='lifecycle' else service.orders.delivery_lots
    assert call.await_args.args[0].context==request.context


@pytest.mark.asyncio
async def test_closed_research_sample_keeps_original_fills_fees_and_hash_without_upload(monkeypatch):
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.options.models import Fill, FeeRevision, OrderGroup
    from src.options_service.research import LocalResearchService
    request,raw=fixture()
    golden=json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())
    current=dict(state='CLOSED',preparation=raw,entry_request={},basket_id=request.spec.basket_id)
    evidence=N(fills=[Fill.model_validate(v) for v in golden['fills']],
        fee_revisions=[FeeRevision.model_validate(v) for v in golden['fees']],
        lifecycle_effects=[],delivery_exits=[],delivery_lots=[],
        protection=N(groups=[N(order_group=OrderGroup.model_validate(v)) for v in golden['order_groups']]))
    repository=N(round=AsyncMock(return_value=current),read=AsyncMock(return_value={'origin':{'selection':golden['selection']}}))
    source=N(repository=repository,subject='owner',scope='retained-only',
        audience=N(environment=request.context.environment,instance_id=golden['sample']['instance_id']),
        service=N(orders=N(research_snapshot=AsyncMock(return_value=evidence))))
    monkeypatch.setattr('src.options_service.research.OptionEntryRequest.model_validate',lambda value:request)
    before=deepcopy(raw)
    with pytest.raises(OptionDomainError,match='SAMPLE_FILL_MISMATCH'):
        await LocalResearchService.produce(source,request.round_id,N(scopes=['ROUND_FACTS','FEES'],revision=1))
    # Isolated mocked provider declarations exercise the accepted wire shape;
    # this is never a native broker certification or a transmitted sample.
    evidence.fills=[Fill.model_validate({**v,'source':'ALPACA'}) for v in golden['fills']]
    result,fingerprint=await LocalResearchService.produce(source,request.round_id,N(scopes=['ROUND_FACTS','FEES'],revision=1))
    assert result['sample']['status']=='CLOSED'
    assert len(result['details']['actual_fills'])==len(golden['fills'])
    assert result['sample']['net_pnl']==golden['sample']['net_pnl']
    assert fingerprint==digest(result) and raw==before
    query=source.service.orders.research_snapshot.await_args.args[0]
    assert query.context==request.context and query.round_id==request.round_id
