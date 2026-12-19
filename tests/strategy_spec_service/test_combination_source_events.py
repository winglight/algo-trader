import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.combination_refresh import CombinationRefreshService


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


def service():
    value = CombinationRefreshService(SimpleNamespace(session_factory=lambda:None),
        screeners_client=None, engine=object())
    value.schedule_once = AsyncMock()
    value._next_session_boundary = AsyncMock(return_value=datetime.now(timezone.utc)+timedelta(hours=1))
    value.jobs = SimpleNamespace(claim=AsyncMock(return_value=None),
        resume_waiting_inputs=AsyncMock(),resume_portfolio_dependencies=AsyncMock(),next_lease_deadline=AsyncMock(return_value=None))
    return value


@pytest.mark.asyncio
async def test_idle_report_workers_never_sample_jobs_or_inputs_on_a_timer():
    value = service()
    # Complete the recovery capture first; start the long-lived consumers only
    # once so this assertion does not depend on task startup ordering.
    await value._inputs_changed(None)
    tasks = [asyncio.create_task(value._schedule_loop()), asyncio.create_task(value._worker_loop())]
    try:
        await until(lambda:value.jobs.claim.await_count == 1)
        await asyncio.sleep(.05)
        value.schedule_once.assert_awaited_once()
        value.jobs.claim.assert_awaited_once()
        await value._job_updated('combo','combination')
        await until(lambda:value.jobs.claim.await_count == 2)
        # A projection output wakes the queue, never the planning/input reader.
        value.schedule_once.assert_awaited_once()
        value.jobs.resume_waiting_inputs.assert_awaited_once()
        await value._inputs_changed({'screener'})
        await until(lambda:value.schedule_once.await_count == 2)
        assert value.jobs.resume_waiting_inputs.await_count == 2
    finally:
        value._stopping = True
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)


@pytest.mark.asyncio
async def test_report_worker_wakes_at_real_foreign_lease_expiry_then_blocks():
    value = service()
    value.jobs.next_lease_deadline.side_effect = [datetime.now(timezone.utc)+timedelta(seconds=.03),None]
    task = asyncio.create_task(value._worker_loop())
    try:
        await until(lambda:value.jobs.claim.await_count == 2)
        await asyncio.sleep(.05)
        assert value.jobs.claim.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_report_planning_failure_retains_next_close_without_idle_polling():
    value = service()
    value.schedule_once.side_effect = ValueError('missing frozen source')
    task = asyncio.create_task(value._schedule_loop())
    try:
        await asyncio.sleep(.05)
        value.schedule_once.assert_awaited_once()
        value._next_session_boundary.assert_awaited_once()
        value.wake()
        await until(lambda:value.schedule_once.await_count == 2)
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_report_command_wakes_workers_without_claiming_input_recovery():
    subscribers = []

    async def open_stream():
        queue = asyncio.Queue()
        subscribers.append(queue)
        return SimpleNamespace(wait=queue.get)

    value = service()
    value.signals = SimpleNamespace(open=open_stream, notify=lambda *args: None)
    value.start()
    try:
        await until(lambda: value._resumed_input_generation > 0
                    and value.jobs.resume_portfolio_dependencies.await_count > 0)
        await until(lambda: not value._wake.is_set())
        baseline = value.schedule_once.await_count
        for queue in subscribers:
            queue.put_nowait([('reports.combination.command', '*')])
        await until(lambda: value.schedule_once.await_count > baseline)
        value.jobs.resume_waiting_inputs.assert_awaited_once()

        for queue in subscribers:
            queue.put_nowait([('screeners.report.archive', 'fixture')])
        await until(lambda: value.jobs.resume_waiting_inputs.await_count == 2)
    finally:
        await value.stop()

