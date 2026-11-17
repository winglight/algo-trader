"""Qualification owns the catalog; quote waits cannot block fresh account evidence."""
import asyncio
from contextlib import asynccontextmanager
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from tests.market_data.test_research_native_cohorts import environment

@pytest.mark.asyncio
async def test_native_quote_waits_release_catalog_and_bound_concurrency(monkeypatch):
    service, queries, runner, original, received, _, _ = environment(monkeypatch)
    queries = [q.model_copy(update=dict(purpose='PROTECTION', max_age_ms=3000)) for q in queries]
    lock, all_slots, release = asyncio.Lock(), asyncio.Event(), asyncio.Event()
    waits, active, maximum = [], 0, 0
    @asynccontextmanager
    async def catalog(*scope, wait_seconds):
        waits.append(wait_seconds)
        async with lock:
            yield
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock', catalog)
    qualify, snapshot = runner.qualify_option_contracts.side_effect, runner.option_snapshot.side_effect
    async def qualified(request):
        assert lock.locked()
        return await qualify(request)
    async def quoted(request):
        nonlocal active, maximum
        assert not lock.locked()
        active += 1
        maximum = max(maximum, active)
        if active == 8:
            all_slots.set()
        try:
            await release.wait()
            return await snapshot(request)
        finally:
            active -= 1
    runner.qualify_option_contracts.side_effect = qualified
    runner.option_snapshot.side_effect = quoted
    tasks = [asyncio.create_task(service.snapshot(q)) for q in queries]
    try:
        await asyncio.wait_for(all_slots.wait(), 1)
        # Account must acquire this same lock while native BBO reads wait.
        async with asyncio.timeout(1):
            async with catalog('account', wait_seconds=30):
                assert active == 8
        assert runner.qualify_option_contracts.await_count == 1
        assert len(runner.qualify_option_contracts.await_args.args[0].contracts) == 13
        release.set()
        answers = await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert maximum == 8 and runner.option_snapshot.await_count == 10
        assert all(wait == 30 for wait in waits)
        for query, answer in zip(queries, answers):
            assert answer.query == query and answer.executable is False
            assert answer.quality_reasons
            assert all(q.as_of == original and q.received_at == received for q in answer.quotes)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.aclose()

@pytest.mark.asyncio
async def test_catalog_timeout_preserves_error_without_native_quote(monkeypatch):
    service, queries, runner, *_ = environment(monkeypatch)
    @asynccontextmanager
    async def busy(*args, **kwargs):
        assert kwargs['wait_seconds'] == 30
        raise OptionDomainError('OPTION_CATALOG_BUSY', 'Native capture did not finish within budget.', status=503)
        yield
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock', busy)
    try:
        with pytest.raises(OptionDomainError, match='within budget') as error:
            await service.snapshot(queries[0].model_copy(update=dict(purpose='ENTRY')))
        assert error.value.code == 'OPTION_CATALOG_BUSY' and error.value.status == 503
        runner.option_snapshot.assert_not_awaited()
    finally:
        await service.aclose()

@pytest.mark.asyncio
async def test_canceled_quote_waiter_cannot_release_native_read_slot(monkeypatch):
    service, queries, runner, *_ = environment(monkeypatch)
    service.snapshot_slots = asyncio.Semaphore(1)
    started, release = asyncio.Event(), asyncio.Event()
    snapshot = runner.option_snapshot.side_effect
    async def stalled(request):
        started.set()
        await release.wait()
        return await snapshot(request)
    runner.option_snapshot.side_effect = stalled
    first = asyncio.create_task(service.snapshot(queries[0].model_copy(update=dict(purpose='ENTRY'))))
    try:
        await asyncio.wait_for(started.wait(), 1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert service.snapshot_slots.locked()
        other = asyncio.create_task(service.snapshot(queries[1].model_copy(update=dict(purpose='ENTRY'))))
        await asyncio.sleep(.01)
        assert runner.option_snapshot.await_count == 1 and not other.done()
        release.set()
        assert (await asyncio.wait_for(other, 1)).executable is False
    finally:
        release.set()
        await service.aclose()
