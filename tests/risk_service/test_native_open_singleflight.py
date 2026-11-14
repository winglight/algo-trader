"""Synthetic broker reads: distinct groups never share a blocking producer."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from tests.risk_service.test_paper_entry_provider import fixture


def distinct(request, index):
    return request.model_copy(update={
        'command_id': f'synthetic-{index}', 'round_id': f'round-{index}',
        'order_group_id': f'group-{index}', 'intent_id': f'intent-{index}'})


@pytest.mark.asyncio
async def test_ten_exact_keys_progress_independently_of_one_hung_and_one_failed_source():
    request, provider, guardian, _ = fixture(assessment_phase='ENTRY', maximum=None, estimate=None)
    requests = [distinct(request, i) for i in range(10)]
    original = guardian.admission_activation.runner.preview_option_order.side_effect
    reached = [asyncio.Event() for _ in requests]
    release = asyncio.Event()
    # Native command IDs bind the independently generated exact request.
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.options.contract import content_hash
    plan_hash = content_hash('OptionExecutionSpec', request.spec.model_dump(mode='json'))
    indices = {'cost-' + digest([r.command_id, plan_hash, 'OPEN']): i for i, r in enumerate(requests)}
    async def source(native):
        index = indices[native.command_id]
        assert all(leg.position_effect == 'OPEN' for leg in native.legs)
        reached[index].set()
        if index == 0:
            await release.wait()
        if index == 1:
            raise OptionDomainError('SYNTHETIC_SOURCE_FAILED', 'Only this group fails.')
        return await original(native)
    runner = guardian.admission_activation.runner
    runner.preview_option_order.side_effect = source
    tasks = [asyncio.create_task(provider.policy(r)) for r in requests]
    try:
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in reached)), 2)
        results = await asyncio.wait_for(asyncio.gather(*tasks[1:], return_exceptions=True), 2)
        assert not tasks[0].done()
        assert isinstance(results[0], OptionDomainError) and results[0].code == 'SYNTHETIC_SOURCE_FAILED'
        assert all(p.opening_fee_cash is None and p.closing_fee_cash is None for p in results[1:])
        release.set()
        assert (await tasks[0]).opening_fee_cash is None
        assert runner.preview_option_order.await_count == 10 and not provider._pending
    finally:
        await provider.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_same_key_shares_one_open_and_cancelling_one_waiter_keeps_other_alive():
    request, provider, guardian, _ = fixture(assessment_phase='ENTRY')
    reached, release = asyncio.Event(), asyncio.Event()
    runner = guardian.admission_activation.runner
    original = runner.preview_option_order.side_effect
    async def source(native):
        reached.set()
        await release.wait()
        return await original(native)
    runner.preview_option_order.side_effect = source
    first = asyncio.create_task(provider.policy(request))
    await reached.wait()
    second = asyncio.create_task(provider.policy(request))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    result = await asyncio.wait_for(second, 2)
    assert result.native_open_model is not None
    assert runner.preview_option_order.await_count == 1 and not provider._pending
    assert await provider.policy(request) == result
    assert runner.preview_option_order.await_count == 1
    await provider.aclose()


@pytest.mark.asyncio
async def test_failed_producer_can_retry_and_shutdown_cleans_hung_work():
    request, provider, guardian, _ = fixture(assessment_phase='ENTRY')
    runner = guardian.admission_activation.runner
    original = runner.preview_option_order.side_effect
    runner.preview_option_order.side_effect = OptionDomainError('SYNTHETIC_FAILURE', 'Retryable synthetic read.')
    with pytest.raises(OptionDomainError, match='SYNTHETIC_FAILURE'):
        await provider.policy(request)
    assert not provider._pending and not provider._cache
    runner.preview_option_order.side_effect = original
    await provider.policy(request)
    assert runner.preview_option_order.await_count == 2
    reached = asyncio.Event()
    async def hanging(native):
        reached.set()
        await asyncio.Event().wait()
    runner.preview_option_order.side_effect = hanging
    waiter = asyncio.create_task(provider.policy(distinct(request, 'shutdown')))
    await reached.wait()
    await provider.aclose()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not provider._pending
    with pytest.raises(OptionDomainError, match='RISK_SERVICE_STOPPING'):
        await provider.policy(request)


@pytest.mark.asyncio
async def test_runtime_ignores_backtest_fee_sources_even_if_they_raise():
    request, provider, guardian, _ = fixture(assessment_phase='ENTRY', maximum=None, estimate=None)
    local = AsyncMock(side_effect=AssertionError('Backtest fee source must never be consumed.'))
    provider.fee_sources = local
    from src.risk_service.options_entry_policies import OptionEntryPolicies
    registry = OptionEntryPolicies(fallback=provider)
    evidence = await registry.policy(request)
    await registry.validate_current(request, evidence)
    assert evidence.opening_fee_cash is None and evidence.closing_fee_cash is None
    assert guardian.admission_activation.runner.preview_option_order.await_count == 1
    local.assert_not_awaited()
    await registry.aclose()
