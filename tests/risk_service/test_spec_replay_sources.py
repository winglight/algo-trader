import asyncio
from unittest.mock import AsyncMock

import pytest
from src.risk_service.spec_replay import run_spec_replay
from tests.orders.test_options_journal_push import Signals, until


@pytest.mark.asyncio
async def test_registration_failure_waits_for_its_actual_dependency_recovery():
    signals = Signals()
    replay = AsyncMock(side_effect=RuntimeError('dependency unavailable'))
    task = asyncio.create_task(run_spec_replay(signals,replay))
    try:
        await until(lambda: replay.await_count == 1)
        signals.queue.put_nowait([('service.registry','account'),('risk.strategy.policy','*')])
        await asyncio.sleep(.03)
        assert replay.await_count == 1
        signals.queue.put_nowait([('service.registry','strategy-spec')])
        await until(lambda: replay.await_count == 2)
        await asyncio.sleep(.03)
        assert replay.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_runner_reconnect_replays_failed_calendar_registrations_once():
    signals = Signals()
    replay = AsyncMock(side_effect=[RuntimeError('Runner qualification unavailable'), None])
    task = asyncio.create_task(run_spec_replay(signals, replay))
    try:
        await until(lambda: replay.await_count == 1)
        signals.queue.put_nowait([('runner.connection', '*')])
        await until(lambda: replay.await_count == 2)
        signals.queue.put_nowait([('runner.connection', '*')])
        await asyncio.sleep(.03)
        assert replay.await_count == 2
        assert all(not call.kwargs for call in replay.await_args_list)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
