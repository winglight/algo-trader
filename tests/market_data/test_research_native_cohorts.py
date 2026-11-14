"""Real DTO projection and native-union boundaries; synthetic, no network."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import (BrokerOptionBinding,QualificationRequest,OptionContract,OptionContractKey,
    QualificationBatch,QualificationResult,OptionMarketSnapshot,OptionQuote)
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market_reads import market_scope
from src.market_data.option_read_cache import NativeReadCohorts
from src.market_data.options_service import OptionMarketService
from tests.broker_runner.test_options_certification import native
from tests.market_data.test_model_catalog_concurrency import model_query


PAIRS=[(0,1),(0,2),(0,3),(0,4),(5,6),(6,7),(7,8),(8,9),(9,10),(11,12)]


def qualification_requests(queries):
    return [QualificationRequest(**dataclass_to_payload(market_scope(q.context)),contracts=tuple(
        OptionContract(leg.contract.contract_id,OptionContractKey(
            **leg.contract.model_dump(exclude={'contract_id'})),None,None,None,'UNKNOWN') for leg in q.legs)) for q in queries]


def environment(monkeypatch, *, missing=None, unqualified=None):
    pool=[leg for i in range(7) for leg in model_query(i).legs][:13]
    base=model_query(0)
    queries=[]
    for i,pair in enumerate(PAIRS):
        legs=[pool[n].model_copy(update=dict(leg_id=f'R{i}L{k}',ratio=1 if k==0 else -1)) for k,n in enumerate(pair)]
        bindings=[base.bindings[k].model_copy(update=dict(leg_id=leg.leg_id,contract_id=leg.contract.contract_id,
            provider_contract_id=str(100000+n),local_symbol='SYNTHETIC'+str(n),exchange='SMART'))
            for k,(n,leg) in enumerate(zip(pair,legs))]
        queries.append(base.model_copy(update=dict(legs=legs,bindings=bindings)).market_query())
    original=utc_string(datetime.now(timezone.utc)-timedelta(hours=2))
    received=utc_string(datetime.now(timezone.utc))
    qualified_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=2))
    frozen={b.contract_id:b for q in queries for b in q.bindings}
    locks=[]
    @asynccontextmanager
    async def catalog(*scope,wait_seconds):
        locks.append((scope,wait_seconds))
        yield
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock',catalog)
    async def qualify(request):
        await asyncio.sleep(0)
        rows=[]
        for contract in request.contracts:
            prior=frozen[contract.canonical_id]
            binding=BrokerOptionBinding('ibkr_paper','fixture-version',request.environment,request.account,
                contract.canonical_id,prior.provider_contract_id,prior.local_symbol,prior.exchange,qualified_at,'synthetic')
            rows.append(QualificationResult(contract.canonical_id,
                'NOT_FOUND' if contract.canonical_id==unqualified else 'EXACT',
                None if contract.canonical_id==unqualified else binding,contract,()))
        return QualificationBatch(tuple(rows),received)
    async def snapshot(request):
        await asyncio.sleep(0)
        quotes=tuple(OptionQuote(b.canonical_id,'1','1.1',10,10,original,received,'IBKR',request.feed,
            'RESEARCH_ONLY',request.account,None,None,None,None,None,None,None,None,None,
            reference_pricing_allowed=True) for b in request.bindings if b.canonical_id!=missing)
        absent=tuple(b.canonical_id for b in request.bindings if b.canonical_id==missing)
        return OptionMarketSnapshot('synthetic-native-cohort',quotes,absent,not absent,0,received)
    async def capability(scope):
        return replace(native(scope,broker='IBKR'),feeds=('IBKR_LIVE','ALT'),default_feed='IBKR_LIVE')
    runner=N(guard_option_context=AsyncMock(),qualify_option_contracts=AsyncMock(side_effect=qualify),
        option_capabilities=AsyncMock(side_effect=capability),option_recovery_context=AsyncMock(return_value=None),
        option_snapshot=AsyncMock(side_effect=snapshot))
    return OptionMarketService(runner),queries,runner,original,received,qualified_at,locks


@pytest.mark.asyncio
async def test_ten_groups_union_thirteen_contracts_once_and_project_exact_old_clocks(monkeypatch):
    service,queries,runner,original,received,qualified_at,locks=environment(monkeypatch)
    # Exercise the real pre-model qualification endpoint, then research quotes.
    requests=qualification_requests(queries)
    qualified=await asyncio.gather(*(service.native_read(r,'qualify_option_contracts') for r in requests))
    results=await asyncio.gather(*(service.snapshot(q) for q in queries))
    assert runner.qualify_option_contracts.await_count==1 and runner.option_snapshot.await_count==1
    assert len(runner.qualify_option_contracts.await_args.args[0].contracts)==13
    assert len(runner.option_snapshot.await_args.args[0].bindings)==13
    for query,answer,bindings in zip(queries,results,qualified):
        wanted={leg.contract.contract_id for leg in query.legs}
        assert {row.canonical_id for row in bindings.results}==wanted
        assert all(row.binding.qualified_at==qualified_at for row in bindings.results)
        assert bindings.observed_at==received
        assert answer.query==query and {quote.contract_id for quote in answer.quotes}==wanted
        assert all(quote.as_of==original and quote.received_at==received for quote in answer.quotes)
        assert answer.executable is False and answer.quality_reasons
    assert len(locks)==2 and all(wait==30 for _,wait in locks)
    assert not service.qualifications.workers and not service.research_quotes.workers
    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_kind',['quote','qualification'])
async def test_one_missing_contract_only_changes_its_own_queries(monkeypatch,missing_kind):
    service,queries,runner,*_=environment(monkeypatch)
    missing=queries[-1].legs[-1].contract.contract_id
    service,queries,runner,*_=environment(
        monkeypatch,missing=missing if missing_kind=='quote' else None,unqualified=missing if missing_kind=='qualification' else None)
    results=await asyncio.gather(*(service.snapshot(q) for q in queries),return_exceptions=True)
    assert runner.option_snapshot.await_count==1
    assert all(not isinstance(result,Exception) and not result.missing_contract_ids for result in results[:-1])
    if missing_kind=='quote':
        assert results[-1].missing_contract_ids==[missing] and results[-1].executable is False
    else:
        assert isinstance(results[-1],OptionDomainError) and results[-1].code=='CONTRACT_QUALIFICATION_REQUIRED'
    await service.aclose()


@pytest.mark.asyncio
async def test_context_generation_feed_and_quality_bounds_never_mix(monkeypatch):
    service,queries,runner,*_=environment(monkeypatch)
    base=queries[0]
    changed=base.context.model_copy(update=dict(expected_generation=base.context.expected_generation+1))
    cases=[base,base.model_copy(update=dict(feed='ALT')),base.model_copy(update=dict(max_age_ms=4000)),
        base.model_copy(update=dict(max_leg_skew_ms=1000)),base.model_copy(update=dict(context=changed,
            bindings=[b.model_copy(update=dict(generation=changed.expected_generation)) for b in base.bindings]))]
    for change in [dict(account_id='different-synthetic-account'),dict(profile_id='different-profile'),dict(environment='LIVE')]:
        context=base.context.model_copy(update=change)
        cases.append(base.model_copy(update=dict(context=context,bindings=[b.model_copy(update=dict(
            profile_id=context.profile_id,environment=context.environment)) for b in base.bindings])))
    results=await asyncio.gather(*(service.snapshot(q) for q in cases))
    assert runner.option_snapshot.await_count==len(cases)
    assert all(result.query==query and result.executable is False for result,query in zip(results,cases))
    service._snapshot=AsyncMock(return_value='independent execution read')
    assert await service.snapshot(base.model_copy(update=dict(purpose='ENTRY')))=='independent execution read'
    assert await service.snapshot(base.model_copy(update=dict(purpose='PROTECTION')))=='independent execution read'
    assert runner.option_snapshot.await_count==len(cases)
    await service.aclose()


@pytest.mark.asyncio
async def test_capacity_union_bound_failure_retry_and_cancel_cleanup():
    started,release=asyncio.Event(),asyncio.Event()
    batches=[]
    async def load(items):
        batches.append(items);started.set();await release.wait()
        return items
    reader=NativeReadCohorts(load,lambda value:value,limit=4,batch_limit=3)
    first=asyncio.create_task(reader.read('scope',(1,2)))
    other=asyncio.create_task(reader.read('scope',(2,3)))
    await started.wait();first.cancel()
    with pytest.raises(asyncio.CancelledError):await first
    assert not other.done()
    release.set();assert await other==(2,3)
    assert len(batches)==1 and not reader.workers and reader.count==0
    batches.clear()
    answers=await asyncio.gather(reader.read('scope',(1,2)),reader.read('scope',(3,4)))
    assert answers==[(1,2),(3,4)] and len(batches)==2
    await reader.aclose()
    with pytest.raises(OptionDomainError):await reader.read('scope',(1,))
    reader=NativeReadCohorts(load,lambda value:value)
    answers=await asyncio.gather(reader.read('scope',tuple(range(100))),reader.read('scope',(100,)))
    assert [len(answer) for answer in answers]==[100,1]
    assert all(len({cid for item in batch for cid in item})<=100 for batch in batches)
    await reader.aclose()


@pytest.mark.asyncio
async def test_timeout_does_not_cancel_another_group_and_shutdown_cleans_pending():
    release,started=asyncio.Event(),asyncio.Event()
    async def load(items):started.set();await release.wait();return items
    reader=NativeReadCohorts(load,lambda value:value,limit=2,timeout=.2)
    first=asyncio.create_task(reader.read('same',(1,)))
    second=asyncio.create_task(reader.read('same',(2,)))
    await started.wait()
    with pytest.raises(OptionDomainError,match='bounded capacity'):await reader.read('different',(3,))
    first.cancel()
    await asyncio.gather(first,return_exceptions=True)
    await reader.aclose()
    with pytest.raises(asyncio.CancelledError):await second
    assert not reader.pending and not reader.workers and reader.count==0

    reader=NativeReadCohorts(load,lambda value:value,timeout=.03)
    with pytest.raises(OptionDomainError,match='bounded collection budget'):await reader.read('scope',(1,))
    await reader.aclose()
    assert reader.count==0
    reader=NativeReadCohorts(load,lambda value:value)
    queued=asyncio.create_task(reader.read('scope',(1,)))
    await asyncio.sleep(0)
    await reader.aclose()
    with pytest.raises(asyncio.CancelledError):await queued
    assert not reader.pending and not reader.workers and reader.count==0


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['qualification','research'])
async def test_canceled_cohort_waiter_cannot_release_actual_native_owner_lock(monkeypatch,kind):
    service,queries,runner,*_=environment(monkeypatch)
    lock=asyncio.Lock()
    @asynccontextmanager
    async def catalog(*args,**kwargs):
        async with lock:yield
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock',catalog)
    started,release,completed=asyncio.Event(),asyncio.Event(),asyncio.Event()
    original=runner.qualify_option_contracts.side_effect
    async def stalled(request):
        started.set()
        await release.wait()
        result=await original(request)
        completed.set()
        return result
    runner.qualify_option_contracts.side_effect=stalled
    cohort=service.qualifications if kind=='qualification' else service.research_quotes
    cohort.timeout=.03
    first=asyncio.create_task(service.native_read(qualification_requests(queries[:1])[0],'qualify_option_contracts')
        if kind=='qualification' else service.snapshot(queries[0]))
    await started.wait()
    with pytest.raises(OptionDomainError,match='bounded collection budget'):await first
    assert lock.locked() and service.read_cache.pending
    entry=asyncio.create_task(service.snapshot(queries[0].model_copy(update=dict(purpose='ENTRY'))))
    await asyncio.sleep(.01)
    assert not entry.done() and runner.qualify_option_contracts.await_count==1
    release.set()
    result=await asyncio.wait_for(entry,1)
    assert completed.is_set() and result.query.purpose=='ENTRY' and result.executable is False
    await service.aclose()
    assert not lock.locked() and not service.read_cache.pending
    with pytest.raises(OptionDomainError,match='shutting down'):
        await service.read_cache.read('closed',lambda:None,ttl=1,valid=lambda _:True)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['qualification','research'])
async def test_shutdown_awaits_native_cleanup_before_releasing_catalog(monkeypatch,kind):
    service,queries,runner,*_=environment(monkeypatch)
    lock=asyncio.Lock()
    @asynccontextmanager
    async def catalog(*args,**kwargs):
        async with lock:yield
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock',catalog)
    started,cleanup,finish=asyncio.Event(),asyncio.Event(),asyncio.Event()
    async def stalled(request):
        started.set()
        try:await asyncio.Event().wait()
        finally:
            cleanup.set()
            await finish.wait()
    runner.qualify_option_contracts.side_effect=stalled
    waiting=asyncio.create_task(service.native_read(qualification_requests(queries[:1])[0],'qualify_option_contracts')
        if kind=='qualification' else service.snapshot(queries[0]))
    await started.wait()
    closing=asyncio.create_task(service.aclose())
    await cleanup.wait()
    assert lock.locked() and not closing.done()
    finish.set()
    await asyncio.wait_for(closing,1)
    with pytest.raises(asyncio.CancelledError):await waiting
    assert not lock.locked() and not service.read_cache.pending
