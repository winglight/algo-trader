"""Model preparation shares the native quote coordination, with independent failures."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot
from src.market_data.model_inputs import read_aligned_quotes
from src.market_data.options_service import OptionMarketService


@pytest.mark.asyncio
async def test_chain_model_reuses_only_the_same_native_observation_and_keeps_source_time(monkeypatch):
    from algo_trader_broker_sdk import dataclass_to_payload
    from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionMarketSnapshot, OptionQuote, SnapshotRequest
    from ati_shared_sdk.common.options.market_reads import market_scope

    original = model_query(0).market_query()
    query = original.model_copy(update={'legs': original.legs[:1], 'bindings': original.bindings[:1]})
    guard = market_scope(query.context)
    now = datetime.now(timezone.utc)
    receipt, observed = utc_string(now), utc_string(now - timedelta(hours=20))
    binding = BrokerOptionBinding('ibkr-paper','1','paper',guard.account,query.legs[0].contract.contract_id,
        '123','NATIVE','SMART',receipt,'metadata')
    quote = OptionQuote(binding.canonical_id,'1','1.1',1,1,observed,receipt,'IBKR','IBKR_LIVE','RESEARCH_ONLY',
        guard.account,None,None,None,None,None,None,None,None,None,reference_pricing_allowed=True)
    raw = OptionMarketSnapshot('native-snapshot',(quote,),(),True,0,receipt)
    service = OptionMarketService(N(guard_option_context=AsyncMock()))
    service._native_cached = AsyncMock(return_value=raw)
    service.snapshot = AsyncMock(return_value='native fallback')
    cap = N(quotes=N(status='IMPLEMENTED'))
    service._qualified = AsyncMock(return_value=(guard,cap,(binding,)))
    service._snapshot_evidence = lambda query, cap, native, recovery, feed: native
    monkeypatch.setattr('ati_shared_sdk.common.options.market_reads.select_option_feed',lambda *args:'IBKR_LIVE')

    request = SnapshotRequest(**dataclass_to_payload(guard), bindings=(binding,), feed='IBKR_LIVE',
        purpose='RESEARCH', max_age_ms=30000, max_leg_skew_ms=2000)
    await service.native_read(request,'option_snapshot')
    result = await service.chain_model_snapshot(query)
    assert result.quotes == (quote,) and result.observed_at == receipt and result.quotes[0].quote_at == observed
    service.snapshot.assert_not_awaited()
    with pytest.raises(OptionDomainError,match='research-only'):
        await service.chain_model_snapshot(query.model_copy(update={'purpose':'ENTRY'}))

    from dataclasses import replace
    service._qualified.return_value = (guard,cap,(replace(binding,metadata_version='changed'),))
    result = await service.chain_model_snapshot(query)
    assert result.quotes == (quote,)
    assert service._native_cached.await_args.args[1].prefer_closed_reference


@pytest.mark.asyncio
async def test_chain_model_uses_frozen_broker_iv_without_frozen_book(monkeypatch):
    from hashlib import sha256
    from algo_trader_broker_sdk import dataclass_to_payload
    from algo_trader_broker_sdk.options import BrokerOptionBinding, NativeGreekObservation, OptionMarketSnapshot, OptionQuote, SnapshotRequest
    from ati_shared_sdk.common.options.market_reads import market_scope

    original = model_query(0).market_query()
    query = original.model_copy(update={'legs': original.legs[:1], 'bindings': original.bindings[:1]})
    guard = market_scope(query.context)
    at = utc_string(datetime.now(timezone.utc))
    cid = query.legs[0].contract.contract_id
    binding = BrokerOptionBinding('ibkr-paper', '1', 'paper', guard.account, cid, '123', 'NATIVE', 'SMART', at, 'metadata')
    raw = '{"fixture":"broker greeks"}'
    native = NativeGreekObservation(cid, 'IBKR', 'PROVIDER_MODEL', None, None, 'PER_SHARE_PER_VOL_POINT_PER_DAY',
        at, raw, sha256(raw.encode()).hexdigest(), ('GREEKS_LIVE_DATA_UNVERIFIED',))
    quote = OptionQuote(cid, '1', '1.1', 1, 1, at, at, 'IBKR', 'IBKR_FROZEN', 'RESEARCH_ONLY', guard.account,
        '0.5', '0.02', '0.1', '-0.03', '0.25', 'PROVIDER_MODEL', at, None, None, native, reference_pricing_allowed=False)
    service = OptionMarketService(N(guard_option_context=AsyncMock()))
    cap = N(quotes=N(status='IMPLEMENTED'), revision='fixture', observed_at=at,
        expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=10)), shapes=[],
        adapter_id=binding.adapter_id, adapter_version=binding.adapter_version)
    service._native_cached = AsyncMock(side_effect=[
        OptionMarketSnapshot('frozen', (quote,), (), True, 0, at), cap])
    service._qualified = AsyncMock(return_value=(guard, cap, (binding,)))
    monkeypatch.setattr('ati_shared_sdk.common.options.market_reads.select_option_feed', lambda *args: 'IBKR_LIVE')

    request = SnapshotRequest(**dataclass_to_payload(guard), bindings=(binding,), feed='IBKR_FROZEN',
        purpose='RESEARCH', max_age_ms=30000, max_leg_skew_ms=2000)
    await service.native_read(request, 'option_snapshot')
    result = await service.chain_model_snapshot(query)
    observed, = result.quotes
    assert result.feed == 'IBKR_FROZEN' and not result.executable
    assert observed.bid is observed.ask is None
    assert (observed.iv_decimal, observed.greeks_as_of) == ('0.25', at)
    assert service._native_cached.await_count == 1
    key = service._chain_observation_key(guard, 'IBKR_LIVE', binding)
    assert service.chain_observations.cached(key, valid=lambda _: True) is None
    explicit = query.model_copy(update={'feed':'IBKR_FROZEN', 'bindings': [
        query.bindings[0].model_copy(update=dict(provider_contract_id=binding.broker_contract_id,
            local_symbol=binding.local_symbol, exchange=binding.exchange, qualified_at=at))]})
    assert service._qualified.await_count == 1
    assert (await service.chain_model_snapshot(explicit)).quotes == result.quotes
    assert service._qualified.await_count == 1
    assert service._native_cached.await_args.args == ('option_capabilities', guard)
    service.chain_observations.values.clear()
    from ati_shared_sdk.common.options.errors import OptionDomainError
    with pytest.raises(OptionDomainError, match='no qualified provider IV'):
        await service.chain_model_snapshot(explicit)
    assert service._native_cached.await_count == 2
    await service.aclose()


def model_query(index):
    spec = OptionExecutionSpec.model_validate(json.loads(
        (Path(__file__).parents[1] / 'orders/fixtures/options-journal.json').read_text())['spec'])
    legs = []
    for n, leg in enumerate(spec.legs):
        contract = leg.contract.model_dump(mode='json')
        contract['strike'] = str(600 + index * 5 + n)
        contract['contract_id'] = 'opt_' + content_hash('CanonicalContract', contract)
        legs.append(leg.model_copy(update=dict(leg_id=f'group{index}leg{n}', contract=leg.contract.model_validate(contract))))
    bindings = [binding.model_copy(update=dict(broker='IBKR', contract_id=leg.contract.contract_id,
        leg_id=leg.leg_id)) for binding, leg in zip(spec.bindings, legs)]
    return OptionModelInputQuery(context=spec.execution_target.model_copy(update=dict(broker='IBKR')),
        legs=legs, bindings=bindings, purpose='RESEARCH', max_age_ms=5000,
        max_leg_skew_ms=2000, groups=1, risk_budget_cash='1')


@pytest.mark.asyncio
async def test_ibkr_chain_models_share_stock_read_and_preserve_clock():
    at = utc_string(datetime.now(timezone.utc))
    service = OptionMarketService(N(guard_option_context=AsyncMock()))

    async def stock(scope):
        return UnderlyingSnapshot(context=scope.context, underlying=scope.underlying,
            bid='599.99', ask='600.01', last='600', as_of=at, observed_at=at,
            source='IBKR:native_stock_market', feed='IBKR_LIVE', price_quality='CURRENT',
            quote_time_basis='PROVIDER_QUOTE', bid_size='10', ask_size='10')

    async def snapshot(query):
        return N(quotes=[N(contract_id=leg.contract.contract_id, as_of=at) for leg in query.legs])

    service.underlying_snapshot = AsyncMock(side_effect=stock)
    service.chain_model_snapshot = AsyncMock(side_effect=snapshot)
    try:
        results = await asyncio.gather(*(read_aligned_quotes(service, model_query(i), chain_display=True)
                                         for i in range(5)))
        assert service.underlying_snapshot.await_count == 1
        assert service.chain_model_snapshot.await_count == 5
        assert all(stock.as_of == at for _, stock in results)
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('failed_group', [None, 3])
async def test_ten_distinct_model_quote_reads_keep_source_clocks_and_isolate_failure(monkeypatch, failed_group):
    release, queued = asyncio.Event(), asyncio.Event()
    native_lock = asyncio.Lock()
    waits, active, maximum = [], 0, 0
    original = utc_string(datetime.now(timezone.utc))
    queries = [model_query(i) for i in range(10)]
    observations = {}

    @asynccontextmanager
    async def catalog(*args, wait_seconds=5):
        waits.append(wait_seconds)
        # Model collection used to hit the default 5s through snapshot().
        # Simulate a normal account capture beyond 5s, without a slow test.
        if wait_seconds <= 5:
            raise OptionDomainError('OPTION_CATALOG_BUSY', 'Native account capture owns catalog.', status=503)
        if len(waits) == 1:
            queued.set()
        await release.wait()
        async with native_lock:
            yield

    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock', catalog)
    service = OptionMarketService(None)

    async def native_snapshot(query):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        try:
            await asyncio.sleep(0)
            assert query.purpose == 'RESEARCH' and query.max_age_ms == 5000
            assert query.max_leg_skew_ms == 2000
            if failed_group is not None and query.legs[0].leg_id == f'group{failed_group}leg0':
                raise OptionDomainError('QUOTE_MISSING', 'One group has no native observation.')
            value = N(quotes=[N(contract_id=leg.contract.contract_id, as_of=original,
                greeks_as_of=original, iv_decimal='0.25') for leg in query.legs])
            observations[query.legs[0].leg_id] = value
            return value
        finally:
            active -= 1

    async def underlying(scope):
        return UnderlyingSnapshot(context=scope.context, underlying=scope.underlying,
            bid='599.99', ask='600.01', last='600', as_of=original, observed_at=original,
            source='IBKR:native_stock_market', feed='IBKR_LIVE', price_quality='CURRENT',
            quote_time_basis='PROVIDER_QUOTE', bid_size='10', ask_size='10')

    service._snapshot = native_snapshot
    async def cohort(batch):
        async with catalog(wait_seconds=30):
            results=[]
            for query in batch:
                try:results.append(await native_snapshot(query))
                except OptionDomainError as error:results.append(error)
            return results
    service.research_quotes.load = cohort
    service.underlying_snapshot = underlying
    tasks = [asyncio.create_task(read_aligned_quotes(service, q)) for q in queries]
    try:
        await asyncio.wait_for(queued.wait(), 1)
        assert not observations and waits == [30]
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)
        assert maximum == 1 and len(results) == 10
        for index, result in enumerate(results):
            if index == failed_group:
                assert isinstance(result, OptionDomainError) and result.code == 'QUOTE_MISSING'
            else:
                market, stock = result
                assert market is observations[f'group{index}leg0']
                assert stock.as_of == original and stock.observed_at == original
                assert all(q.as_of == q.greeks_as_of == original for q in market.quotes)
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_model_catalog_timeout_does_not_start_native_quote_collection(monkeypatch):
    @asynccontextmanager
    async def busy(*args, **kwargs):
        assert kwargs['wait_seconds'] == 30
        raise OptionDomainError('OPTION_CATALOG_BUSY', 'Native read exceeded bounded catalog wait.', status=503)
        yield

    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock', busy)
    service = OptionMarketService(None)
    service._snapshot = AsyncMock(side_effect=AssertionError('No native read may start without the lock'))
    service.underlying_snapshot = AsyncMock(return_value=N())
    with pytest.raises(OptionDomainError, match='bounded catalog wait'):
        await read_aligned_quotes(service, model_query(0))
    service._snapshot.assert_not_awaited()
