"""Wait before collecting short-lived evidence, across recovery generations."""
import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.options_guardian import OptionGuardian


def details(account='synthetic', generation=1):
    return N(session=N(execution_target=ExecutionTarget(account_id=account, broker='IBKR',
        environment='PAPER', profile_id='paper', expected_generation=generation)))


@pytest.mark.asyncio
async def test_same_account_recovery_generations_wait_before_new_exit_source_capture():
    guardian = OptionGuardian(N())
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def close(value):
        calls.append(value)
        started.set()
        await release.wait()
        return value
    guardian._close_current = AsyncMock(side_effect=close)
    guardian._replace_close_current = AsyncMock(side_effect=close)
    first, other = details(generation=1), details(generation=2)
    task = asyncio.create_task(guardian.close(first))
    await started.wait()
    waiting = asyncio.create_task(guardian.replace_close(other))
    try:
        await asyncio.sleep(.01)
        assert calls == [first]
        release.set()
        assert await task is first and await waiting is other
        assert calls == [first, other]
    finally:
        release.set()
        await asyncio.gather(task, waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_different_accounts_remain_independent_and_cancellation_releases_slot():
    guardian = OptionGuardian(N())
    started = {name:asyncio.Event() for name in ('first','other')}
    async def close(value):
        started[value.session.execution_target.account_id].set()
        await asyncio.gather(*(event.wait() for event in started.values()))
        await asyncio.Event().wait()
    guardian._close_current = AsyncMock(side_effect=close)
    tasks = [asyncio.create_task(guardian.close(details(name))) for name in started]
    try:
        async with asyncio.timeout(1):
            await asyncio.gather(*(event.wait() for event in started.values()))
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        guardian._close_current = AsyncMock(return_value='fresh-source-retry')
        assert await guardian.close(details('first')) == 'fresh-source-retry'
    finally:
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
