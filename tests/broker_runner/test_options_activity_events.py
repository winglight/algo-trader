import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk.options_backfill import OptionRecoveryPolicy

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.broker_runner.options_context import RunnerOptionContext
from tests.options_change_fixture import MemoryChangeSignals
from tests.orders.test_options_journal_push import until


def worker():
    signals = MemoryChangeSignals()
    runtime = N(journal=N(signals=signals))
    actor = RunnerOptionActivityWorker(runtime, None, None, None)
    actor.run_once = AsyncMock()
    return actor


@pytest.mark.asyncio
async def test_qualification_replay_scope_requires_a_live_successful_worker():
    target = ExecutionTarget(broker="IBKR", environment="PAPER", account_id="account",
                             profile_id="profile", expected_generation=2)
    adapter = N(adapter_id="ibkr_paper", bind_option_account=lambda _: None, reconcile_options=AsyncMock(),
                manifest=lambda: N(provider_id="IBKR", environment="PAPER"),
                option_recovery_policy=lambda: OptionRecoveryPolicy("CALLBACK_RECONCILIATION"))
    signals = MemoryChangeSignals()
    runtime = N(journal=N(signals=signals), current_target=AsyncMock(return_value=target),
                scope=RunnerOptionContext.scope, current_account=AsyncMock(return_value=(adapter, object())),
                guard=AsyncMock())
    actor = RunnerOptionActivityWorker(runtime, None, None, N(native_request=AsyncMock()))
    actor.restore_calendar = AsyncMock()
    actor._replay = AsyncMock()
    scope = (account_key(target), target.profile_id, adapter.adapter_id)
    assert actor.replay_scope is None
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: actor.replay_scope == scope)
        actor._replay.side_effect = ConnectionError("journal unavailable")
        signals.notify("runner.options.interpret", account_key(target))
        await until(lambda: actor.replay_scope is None)
        actor._replay.side_effect = None
        signals.notify("runner.options.interpret", account_key(target))
        await until(lambda: actor.replay_scope == scope)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert actor.replay_scope is None


@pytest.mark.asyncio
async def test_activity_worker_blocks_idle_ignores_own_read_outputs_and_distinguishes_acquisition_from_replay():
    actor = worker()
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda:actor.run_once.await_count==1)
        actor.signals.notify('runner.options.journal','account')
        actor.signals.notify('runner.options.financial','account')
        actor.signals.notify('options.account','account')
        await asyncio.sleep(.03)
        assert actor.run_once.await_count==1
        actor.signals.notify('runner.options.interpret','account')
        await until(lambda:actor.run_once.await_count==2)
        actor.run_once.assert_awaited_with(drain=True,acquire=False,keys={'account'},restore_schedule=False)
        actor.signals.notify('runner.options.native','account')
        await until(lambda:actor.run_once.await_count==3)
        actor.run_once.assert_awaited_with(drain=True,acquire=True,keys={'account'},restore_schedule=False)
        actor.signals.notify('runner.options.context')
        await until(lambda:actor.run_once.await_count==4)
        actor.run_once.assert_awaited_with(drain=True,acquire=True,keys=None,restore_schedule=True)
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_activity_projection_failure_waits_for_a_new_source_instead_of_timer_scans():
    actor = worker()
    actor.run_once.side_effect=ConnectionError('Storage unavailable')
    task=asyncio.create_task(actor.run())
    try:
        await until(lambda:actor.run_once.await_count==1)
        await asyncio.sleep(.55)
        assert actor.run_once.await_count==1
        actor.run_once.side_effect=None
        actor.signals.notify('runner.options.native','account')
        await until(lambda:actor.run_once.await_count==2)
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_actual_calendar_boundary_wakes_once_and_older_calendars_cannot_restore_replaced_timers():
    actor=worker()
    target=ExecutionTarget(broker='opaque',environment='LIVE',account_id='account',profile_id='profile',expected_generation=1)
    now=datetime.now(timezone.utc)
    def calendar(at,observed):
        return N(trade_date='2026-10-15',observed_at=utc_string(observed),sessions=[N(session_open_at=None,
            session_close_at=utc_string(at),exercise_cutoff_at=utc_string(at))])
    early=calendar(now+timedelta(milliseconds=100),now)
    latest=calendar(now+timedelta(milliseconds=20),now+timedelta(microseconds=1))
    actor.calendar_changed(target,early)
    actor.calendar_changed(target,latest)
    actor.calendar_changed(target,early)
    assert len(actor.timers)==1
    await until(lambda:bool(actor.signals.events))
    await asyncio.sleep(.12)
    assert actor.signals.events==[('runner.options.deadline',next(iter(actor.fired))[0])]
    actor.run_once.assert_not_awaited()
    assert not actor.timers


@pytest.mark.asyncio
async def test_ib_activity_statement_wake_uses_next_business_morning_and_a_single_notification(monkeypatch):
    from src.broker_runner import options_activity_worker as module

    assert utc_string(module.next_activity_report_at('2026-12-04')) == '2026-12-07T10:15:00Z'
    actor=worker()
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='account',profile_id='profile',expected_generation=1)
    now=datetime.now(timezone.utc)
    monkeypatch.setattr(module,'next_activity_report_at',lambda _:now+timedelta(milliseconds=25))
    calendar=N(trade_date='2026-12-04',observed_at=utc_string(now),sessions=[N(session_open_at=None,
        session_close_at=utc_string(now-timedelta(minutes=5)),exercise_cutoff_at=None)])
    actor.calendar_changed(target,calendar)
    actor.calendar_changed(target,calendar)
    assert len(actor.timers)==1
    await until(lambda:bool(actor.signals.events))
    assert actor.signals.events==[('runner.options.lifecycle',account_key(target))]
