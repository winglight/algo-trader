"""Model preparation shares the native quote coordination, with independent failures."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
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
