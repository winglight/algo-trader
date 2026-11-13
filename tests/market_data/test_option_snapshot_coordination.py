"""Independent quote requests queue without weakening native catalog protection."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketQuery
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from src.market_data.options_service import OptionMarketService


def query():
    spec = OptionExecutionSpec.model_validate(json.loads(
        (Path(__file__).parents[1] / 'orders/fixtures/options-journal.json').read_text())['spec'])
    # The shared ledger fixture covers Alpaca; this regression exercises IBKR's
    # shared catalog protection, whose native mutation constraint differs.
    target = spec.execution_target.model_copy(update=dict(broker='IBKR'))
    bindings = [binding.model_copy(update=dict(broker='IBKR')) for binding in spec.bindings]
    return OptionMarketQuery(context=target, legs=spec.legs, bindings=bindings,
        purpose='RESEARCH', max_age_ms=5000, max_leg_skew_ms=2000)


def test_ten_quote_reads_wait_before_collecting_and_preserve_their_original_evidence(monkeypatch):
    async def scenario():
        release = asyncio.Event()
        all_queued = asyncio.Event()
        lock = asyncio.Lock()
        waits, active, maximum, calls = [], 0, 0, []
        observation = dict(quote_at='2026-11-13T14:46:47.116803Z', bid='7.68', ask='7.75')

        @asynccontextmanager
        async def catalog(target, profile_id, generation, *, wait_seconds=5):
            waits.append(wait_seconds)
            # Reproduce a normal account capture which outlasts the former
            # five-second acquisition budget without slowing the unit test.
            if wait_seconds <= 5:
                raise OptionDomainError('OPTION_CATALOG_BUSY', 'Account capture still owns catalog.', status=503)
            if len(waits) == 10:
                all_queued.set()
            await release.wait()
            async with lock:
                yield

        monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock', catalog)
        service = OptionMarketService(None)

        async def snapshot(request):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            calls.append(request)
            await asyncio.sleep(0)
            active -= 1
            return observation

        service._snapshot = snapshot
        request = query()
        tasks = [asyncio.create_task(service.snapshot(request)) for _ in range(10)]
        try:
            await asyncio.wait_for(all_queued.wait(), 1)
            assert not calls
            assert waits == [30] * 10
            release.set()
            replies = await asyncio.wait_for(asyncio.gather(*tasks), 1)
            assert len(calls) == 10 and maximum == 1
            assert all(reply is observation for reply in replies)
            assert observation['quote_at'] == '2026-11-13T14:46:47.116803Z'
            assert all(call.max_age_ms == 5000 and call.purpose == 'RESEARCH' for call in calls)
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_catalog_timeout_is_preserved_and_does_not_start_a_native_snapshot(monkeypatch):
    async def scenario():
        @asynccontextmanager
        async def busy(*args, **kwargs):
            assert kwargs['wait_seconds'] == 30
            raise OptionDomainError('OPTION_CATALOG_BUSY', 'Native capture did not finish within budget.', status=503)
            yield

        monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock', busy)
        service = OptionMarketService(None)

        async def forbidden(request):
            raise AssertionError('No native snapshot may start without the catalog lock')

        service._snapshot = forbidden
        with pytest.raises(OptionDomainError, match='within budget') as error:
            await service.snapshot(query())
        assert error.value.code == 'OPTION_CATALOG_BUSY' and error.value.status == 503

    asyncio.run(scenario())
