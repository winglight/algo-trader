import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.account.options_service import OptionAccountEvidenceService
from tests.orders.test_options_journal_push import until


def service():
    target = ExecutionTarget(broker='opaque-provider', environment='LIVE', account_id='account', profile_id='profile', expected_generation=1)
    repo = N(record=AsyncMock(return_value={"checkpoint":"original"}), latest=AsyncMock(return_value={'checkpoint':'original', 'as_of':'original-source-time'}))
    broker = N(guard_target=AsyncMock(), current_target=AsyncMock(return_value=target),
        option_account_observation=AsyncMock(return_value=N(execution_target=target)),
        option_account_capabilities=AsyncMock(return_value=N(execution_target=target)))
    return OptionAccountEvidenceService(repo, broker=broker,
        orders=N(option_ownership=AsyncMock(return_value=N(execution_target=target)))), target


@pytest.mark.asyncio
async def test_parallel_refresh_shares_one_capture_but_each_caller_keeps_its_own_freshness_check():
    actor, target = service()
    release = asyncio.Event()
    async def capture(value):
        await release.wait()
        return N(execution_target=value, as_of='unchanged-native-time')
    actor.broker.option_account_observation.side_effect = capture
    def latest(value, *, max_age_ms, checkpoint=None, exact_context=False):
        if max_age_ms < 100:
            raise OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'Immutable source is older than this caller allows.')
        return {'as_of':'unchanged-native-time'}
    actor.repository.latest.side_effect = latest
    tasks = [asyncio.create_task(actor.snapshot(target, refresh=True, max_age_ms=age)) for age in (1, 100, 1000, 5000)]
    try:
        await until(lambda: actor.broker.option_account_observation.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert actor.broker.option_account_observation.await_count == 1
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert isinstance(results[0], OptionDomainError) and results[0].code == 'ACCOUNT_SNAPSHOT_STALE'
        assert results[1:] == [{'as_of':'unchanged-native-time'}]*3
        actor.repository.record.assert_awaited_once()
        assert actor.repository.record.await_args.args[0].as_of == 'unchanged-native-time'
        assert sorted(call.kwargs['max_age_ms'] for call in actor.repository.latest.await_args_list) == [1, 100, 1000, 5000]
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_cached_read_never_waits_for_native_collection_and_cancelled_waiter_does_not_cancel_shared_read():
    actor, target = service()
    release = asyncio.Event()
    async def capture(value):
        await release.wait()
        return N(execution_target=value)
    actor.broker.option_account_observation.side_effect = capture
    first = asyncio.create_task(actor.snapshot(target, refresh=True))
    second = asyncio.create_task(actor.snapshot(target, refresh=True))
    try:
        await until(lambda: actor.broker.option_account_observation.await_count == 1)
        cached = await asyncio.wait_for(actor.snapshot(target, refresh=False), .2)
        assert cached['as_of'] == 'original-source-time'
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert not second.done() and len(actor._collections) == 1
        release.set()
        assert await second == cached
        actor.broker.option_account_observation.assert_awaited_once_with(target)
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_source_change_during_older_capture_requires_a_new_capture_after_it():
    actor, target = service()
    releases = [asyncio.Event(), asyncio.Event()]
    async def capture(value):
        index = actor.broker.option_account_observation.await_count-1
        await releases[index].wait()
        return N(execution_target=value)
    actor.broker.option_account_observation.side_effect = capture
    foreground = asyncio.create_task(actor.snapshot(target, refresh=True))
    await until(lambda: actor.broker.option_account_observation.await_count == 1)
    source = asyncio.create_task(actor.collect_source({account_key(target)}))
    try:
        for _ in range(20):
            await asyncio.sleep(0)
        assert not source.done() and actor.broker.option_account_observation.await_count == 1
        releases[0].set()
        await foreground
        await until(lambda: actor.broker.option_account_observation.await_count == 2)
        assert not source.done()
        releases[1].set()
        await source
        assert actor.repository.record.await_count == 2
    finally:
        await actor.close()
        await asyncio.gather(source, foreground, return_exceptions=True)


@pytest.mark.asyncio
async def test_full_profile_generation_scope_isolation_and_shutdown_owns_read_tasks():
    actor, target = service()
    second = target.model_copy(update={'profile_id':'other', 'expected_generation':2})
    async def capture(value):
        await asyncio.Event().wait()
    actor.broker.option_account_observation.side_effect = capture
    first = asyncio.create_task(actor.snapshot(target, refresh=True))
    other = asyncio.create_task(actor.snapshot(second, refresh=True))
    await until(lambda: len(actor._collections) == 2)
    await actor.close()
    results = await asyncio.gather(first, other, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert not actor._collections
    actor.repository.record.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_returns_its_exact_capture_when_another_generation_publishes():
    actor, target = service()
    captured = {'checkpoint':'captured-original-scope'}
    actor.repository.record.return_value = captured
    async def latest(value, *, max_age_ms, checkpoint=None, exact_context=False):
        # A concurrent current-generation publication now owns the global head.
        if checkpoint is None:
            return {'checkpoint':'different-generation-head'}
        assert checkpoint == captured['checkpoint'] and value == target
        if max_age_ms < 100:
            raise OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'The captured source remains subject to its original age.')
        return {'checkpoint':checkpoint, 'as_of':'unchanged-native-time'}
    actor.repository.latest.side_effect = latest
    try:
        answer = await actor.snapshot(target, refresh=True, max_age_ms=3000)
        assert answer == {'checkpoint':captured['checkpoint'],'as_of':'unchanged-native-time'}
        with pytest.raises(OptionDomainError, match='original age'):
            await actor.snapshot(target, refresh=True, max_age_ms=1)
        assert await actor.snapshot(target, refresh=False) == {'checkpoint':'different-generation-head'}
    finally:
        await actor.close()
