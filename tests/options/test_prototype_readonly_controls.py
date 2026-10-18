"""Read-only prototype control support; no broker streams or order commands."""
import sys
import json
from copy import deepcopy
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionBar, OptionHistoryPage
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.import_chart_views import ImportChartQuery, import_history_page
from src.options_service.public_studio import public_studio_origin
from src.options_service.runtime_components import runtime_components
from src.options_service.performance import PerformanceQuery, ordered_performance


def setup():
    fixture=json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())
    selection=fixture['selection']; target=ExecutionTarget.model_validate(fixture['plan']['spec']['execution_target'])
    binding=dict(adapter_id='alpaca',adapter_version='1',environment='paper',account_scope=target.account_id,
        canonical_id=selection['legs'][0]['contract']['contract_id'],broker_contract_id='native',local_symbol='native',
        exchange=None,qualified_at='2026-10-13T13:00:00Z',metadata_version='1')
    bindings=[{**binding,'canonical_id':leg['contract']['contract_id'],'broker_contract_id':'native' if index==0 else 'native-'+str(index),'local_symbol':'native' if index==0 else 'native-'+str(index)} for index,leg in enumerate(selection['legs'])]
    review=dict(context=target.model_dump(mode='json'),review_version=2,items=[dict(selection_id=selection['selection_id'],
        selection_hash=selection['content_hash'],status='REVIEWED',bindings=deepcopy(bindings))])
    review['review_hash']=digest(review)
    payload=dict(import_id='owned',context=target.model_dump(mode='json'),review=review,bundle=dict(selections=[selection]))
    market=N(capabilities=AsyncMock(return_value=dict(history_feeds=['opra'],default_history_feed='opra')),history=AsyncMock(return_value=OptionHistoryPage(
        data_kind='BAR',bars=(OptionBar(canonical_id=binding['canonical_id'],time='2026-10-13T13:31:00Z',open='1',high='1.2',low='0.9',close='1.1',volume=2),),
        quotes=(),trades=(),next_cursor='native-next',complete=False,coverage='PARTIAL',source='NATIVE',observed_at='2026-10-13T14:00:00Z')))
    async def qualify(selection,target):
        return N(results=[N(canonical_id=value['canonical_id'],status='EXACT',binding=BrokerOptionBinding(**{**value,'qualified_at':utc_string(datetime.now(timezone.utc))})) for value in bindings])
    importer=N(get=AsyncMock(return_value=payload),market=market,feed=None,qualify=AsyncMock(side_effect=qualify))
    service=N(guard=N(guard=AsyncMock(),current=AsyncMock(return_value=target)))
    query=ImportChartQuery(selection_id=selection['selection_id'],contract_id=binding['canonical_id'],history_date=date(2026,10,13))
    return service,importer,payload,query


def rehash(payload):
    review=payload['review'];review['review_hash']=digest({k:v for k,v in review.items() if k!='review_hash'})


@pytest.mark.asyncio
async def test_owned_import_uses_retained_native_binding_and_scoped_cursor_only():
    service,importer,payload,query=setup();before=deepcopy(payload)
    result=await import_history_page(service,importer,'owned','owner',query)
    importer.get.assert_awaited_once_with('owned','owner')
    request=importer.market.history.await_args.args[1]
    assert request.bindings[0].broker_contract_id=='native' and request.purpose=='RESEARCH'
    assert result['display_only'] and result['bars'][0]['close']=='1.1' and payload==before
    await import_history_page(service,importer,'owned','owner',query.model_copy(update={'cursor':result['next_cursor']}))
    assert importer.market.history.await_args.args[1].cursor=='native-next'
    with pytest.raises(OptionDomainError,match='Cursor belongs'):
        await import_history_page(service,importer,'owned','another',query.model_copy(update={'cursor':result['next_cursor']}))


@pytest.mark.asyncio
@pytest.mark.parametrize('fault',['unreviewed','review_hash','selection','economic_tamper','binding','current','owner','returned_contract'])
async def test_wrong_or_unreviewed_history_never_returns_native_facts(fault):
    service,importer,payload,query=setup()
    if fault=='unreviewed':payload['review']=None
    elif fault=='review_hash':payload['review']['review_version']=999
    elif fault=='selection':query=query.model_copy(update={'selection_id':'another'})
    elif fault=='economic_tamper':payload['bundle']['selections'][0]['legs'][0]['ratio']=7
    elif fault=='binding':payload['review']['items'][0]['bindings'][0]['account_scope']='wrong';rehash(payload)
    elif fault=='current':service.guard.current.return_value=service.guard.current.return_value.model_copy(update={'expected_generation':99})
    elif fault=='owner':importer.get.side_effect=OptionDomainError('IMPORT_NOT_FOUND','Import was not found.',status=404)
    else:
        page=importer.market.history.return_value
        importer.market.history.return_value=OptionHistoryPage(data_kind='BAR',bars=(OptionBar(canonical_id='opt_'+'a'*64,time='2026-10-13T13:31:00Z',open='1',high='1',low='1',close='1',volume=1),),quotes=(),trades=(),next_cursor=None,complete=True,coverage='COMPLETE',source=page.source,observed_at=page.observed_at)
    with pytest.raises(OptionDomainError):await import_history_page(service,importer,'owned','owner',query)
    if fault!='returned_contract':importer.market.history.assert_not_awaited()


@pytest.mark.parametrize('value',['ftp://studio.test','https://u:p@studio.test','https://studio.test/private','https://studio.test?token=secret','http://studio.test/#bad','http://studio.test:bad','http://studio .test'])
def test_public_origin_rejects_private_paths_and_credentials(value):
    with pytest.raises(OptionDomainError):public_studio_origin(value)


def test_public_origin_and_loaded_metadata_keep_unknowns_explicit(monkeypatch):
    assert public_studio_origin(None) is None
    assert public_studio_origin('http://localhost:5274/')=='http://localhost:5274'
    module='ati_shared_sdk.common.options.valuation'
    monkeypatch.setitem(sys.modules,module,N(MODEL_VERSION='actual-loaded-version'))
    components=runtime_components();valuation=next(x for x in components if x['component']=='VALUATION')
    assert valuation['algorithm_version']=='actual-loaded-version' and valuation['loaded']
    lifecycle=next(x for x in components if x['component']=='LIFECYCLE')
    assert lifecycle['algorithm_version'] is None and 'ALGORITHM_VERSION_UNDECLARED' in lifecycle['reason_codes']


def test_win_rate_sort_accepts_exact_percent_and_keeps_unknown_last():
    query=PerformanceQuery(sort='win_rate',direction='desc')
    values=[dict(win_rate='50'),dict(win_rate=None),dict(win_rate='100'),dict(win_rate='0')]
    assert [x['win_rate'] for x in ordered_performance(values,query)]==['100','50','0',None]
    assert [x['win_rate'] for x in ordered_performance(values,query.model_copy(update={'direction':'asc'}))]==['0','50','100',None]


@pytest.mark.asyncio
async def test_today_pagination_freezes_first_window_as_wall_clock_advances(monkeypatch):
    import src.options_service.import_chart_views as views
    class Clock(datetime):
        minute=0
        @classmethod
        def now(cls,tz=None):return cls(2026,10,13,11,cls.minute,tzinfo=tz)
    monkeypatch.setattr(views,'datetime',Clock)
    service,importer,payload,query=setup()
    first=await import_history_page(service,importer,'owned','owner',query)
    Clock.minute=5
    second=await import_history_page(service,importer,'owned','owner',query.model_copy(update={'cursor':first['next_cursor']}))
    assert second['time_to']==first['time_to']
    assert importer.market.history.await_args.args[1].time_to==first['time_to']
    with pytest.raises(OptionDomainError,match='Cursor belongs'):
        await import_history_page(service,importer,'owned','owner',query.model_copy(update={'timeframe':'5Min','cursor':first['next_cursor']}))


@pytest.mark.asyncio
async def test_win_rate_aggregate_sort_paginates_and_rejects_changed_scope():
    from tests.options.test_performance_sorting import repository, projection
    from src.options_service.performance import performance_page
    repo=repository([projection('losing','-1'),projection('winning','1'),projection('unknown',None,'MISSING')])
    query=PerformanceQuery(sort='win_rate',direction='desc',limit=1)
    first=await performance_page(repo,'owner',query)
    assert first['items'][0]['template_id']=='winning' and first['items'][0]['win_rate']=='100'
    second=await performance_page(repo,'owner',query.model_copy(update={'cursor':first['next_cursor']}))
    assert second['items'][0]['template_id']=='losing'
    third=await performance_page(repo,'owner',query.model_copy(update={'cursor':second['next_cursor']}))
    assert third['items'][0]['template_id']=='unknown' and third['items'][0]['win_rate'] is None
    assert third['summary']==first['summary']
    with pytest.raises(OptionDomainError,match='QUERY_CURSOR_INVALID'):
        await performance_page(repo,'owner',query.model_copy(update={'sort':'net_pnl','cursor':first['next_cursor']}))


@pytest.mark.asyncio
@pytest.mark.parametrize('changed',['canonical_id','broker_contract_id','local_symbol','exchange','account_scope','environment','adapter_id','adapter_version','metadata_version','not_exact','missing','duplicate','generation'])
async def test_explicit_history_requalification_rejects_every_changed_native_identity(changed):
    from dataclasses import replace
    service,importer,payload,query=setup();original=importer.qualify.side_effect
    async def qualify(selection,target):
        result=await original(selection,target)
        if changed=='not_exact':result.results[0].status='AMBIGUOUS'
        elif changed=='missing':result.results.pop()
        elif changed=='duplicate':result.results[-1]=result.results[0]
        elif changed=='generation':service.guard.current.return_value=target.model_copy(update={'expected_generation':99})
        else:
            value='opt_'+'c'*64 if changed=='canonical_id' else 'live' if changed=='environment' else 'changed'
            result.results[0].binding=replace(result.results[0].binding,**{changed:value})
        return result
    importer.qualify.side_effect=qualify
    with pytest.raises(OptionDomainError):await import_history_page(service,importer,'owned','owner',query)
    importer.market.history.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_requalifies_readonly_after_30_seconds_without_rewriting_review(monkeypatch):
    import src.options_service.import_chart_views as views
    from ati_shared_sdk.common.options.canonical import utc_datetime
    class Clock(datetime):
        instant=datetime(2026,10,13,15,0,tzinfo=timezone.utc)
        @classmethod
        def now(cls,tz=None):return cls.instant.astimezone(tz)
    monkeypatch.setattr(views,'datetime',Clock)
    service,importer,payload,query=setup();before=deepcopy(payload)
    async def qualify(selection,target):
        return N(results=[N(canonical_id=value['canonical_id'],status='EXACT',binding=BrokerOptionBinding(**{**value,'qualified_at':utc_string(Clock.instant)})) for value in payload['review']['items'][0]['bindings']])
    importer.qualify.side_effect=qualify
    page=importer.market.history.return_value
    async def history(target,request):
        assert timedelta(0)<=Clock.instant-utc_datetime(request.bindings[0].qualified_at)<timedelta(seconds=30)
        return page
    importer.market.history.side_effect=history
    first=await import_history_page(service,importer,'owned','owner',query)
    Clock.instant+=timedelta(seconds=31)
    second=await import_history_page(service,importer,'owned','owner',query.model_copy(update={'cursor':first['next_cursor']}))
    assert first['time_to']==second['time_to']
    assert importer.qualify.await_count==2 and importer.market.history.await_count==2
    assert importer.market.history.await_args.args[1].bindings[0].qualified_at==utc_string(Clock.instant)
    assert payload==before, 'Readonly qualification must not update review hash, version, receipt or accepted state'
