"""Synthetic clocks and inputs for close, queue and restart regressions."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from src.strategy_spec_service.combination_calendar import CashEquityCalendar
from src.strategy_spec_service.combination_jobs import LostReportLease
from tests.strategy_spec_service.test_combination_refresh import service, DAY, CLOSE
from tests.strategy_spec_service.test_combination_source_events import service as loop_service, until
from tests.strategy_spec_service.test_combination_input_queue import InputQueueDatabase
from tests.strategy_spec_service.test_combination_calculation import service as calculation_service, REQUEST


@pytest.mark.asyncio
async def test_discovery_straddling_close_schedules_today_without_market_download():
    value, row, _ = await service(selected=True)
    now = CLOSE + timedelta(minutes=4, seconds=59)
    value.clock = lambda: now

    async def discovery(_):
        nonlocal now
        now = CLOSE + timedelta(minutes=5, seconds=1)
        return [DAY]

    value._archived_dates = discovery
    prepare = value.engine.prepare_instance = AsyncMock(side_effect=value.engine.prepare_instance)
    await value.schedule_once()
    value.jobs.enqueue.assert_awaited_once()
    assert value.jobs.enqueue.call_args.kwargs["manifest"]["phase"] == "SCHEDULED"
    assert value.jobs.enqueue.call_args.kwargs["session_date"] == DAY
    prepare.assert_not_called()
    assert value.engine.runs == 0


@pytest.mark.asyncio
async def test_scheduler_avoids_incompatible_archive_reads_and_manual_discovery_retains_exclusions(monkeypatch):
    value, row, archive = await service(selected=True)
    monkeypatch.delattr(value, '_archived_dates')
    value.clock = lambda: CLOSE + timedelta(hours=1)
    compatible_here = False

    async def request(method, path, *, params, headers=None):
        if path.endswith('/report-candidate-days'):
            broad = params.get('includeAllRevisions') == 'true'
            return httpx.Response(200, json={
                'screenerId': row['screener_id'], 'definitionHash': archive['definitionHash'],
                'sessionDates': [DAY.isoformat()] if broad or compatible_here else [],
            })
        if compatible_here:
            return httpx.Response(200, json=archive)
        return httpx.Response(409, json={'detail': {'code': 'screener_report_definition_changed'}})

    value.screeners.request.side_effect = request
    for _ in range(3):
        await value.schedule_once()
    assert len(value.screeners.request.await_args_list) == 3
    assert all(call.args[1].endswith('/report-candidate-days') for call in value.screeners.request.await_args_list)
    value.jobs.enqueue.assert_not_awaited()

    row['revision'] = 1
    value.jobs.calculation_result = AsyncMock(return_value=None)
    value.jobs.enqueue_calculation = AsyncMock(return_value={})
    await value.request_calculation(row['combo_id'], expected_revision=1, request_id=REQUEST)
    calculation = value.jobs.enqueue_calculation.call_args.kwargs
    assert not calculation['manifests']
    assert calculation['skipped'] == [{'sessionDate': DAY.isoformat(), 'reason': 'REPORT_SCREENER_REVISION_CHANGED'}]

    compatible_here = True
    await value.schedule_once()
    value.jobs.enqueue.assert_awaited_once()
    assert value.jobs.enqueue.call_args.kwargs['manifest']['phase'] == 'SCHEDULED'


@pytest.mark.asyncio
async def test_startup_after_close_enqueues_missing_day_once_and_restart_reuses_head():
    value, row, _ = await service(selected=True)
    value.clock = lambda: CLOSE + timedelta(hours=2)

    async def enqueue(**kwargs):
        value.jobs.current_inputs.return_value = {DAY.isoformat(): {
            "state": "QUEUED", "job_id": "durable-job",
            "input_json": json.dumps(kwargs["manifest"]),
        }}

    value.jobs.enqueue.side_effect = enqueue
    await value.schedule_once()
    # Reconstructing the service retains persisted heads, not an in-memory flag.
    restarted, _, _ = await service(selected=True)
    restarted.jobs.current_inputs.return_value = value.jobs.current_inputs.return_value
    await restarted.schedule_once()
    value.jobs.enqueue.assert_awaited_once()
    restarted.jobs.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_restored_archive_reopens_a_failed_head_with_identical_inputs():
    from tests.strategy_spec_service.test_combination_jobs import Database

    value, _, _ = await service(selected=True)
    db = Database()
    value.jobs = db.repo
    try:
        await value.schedule_once()
        first = await db.repo.claim()
        await db.repo.fail(first, reason="REPORT_SCAN_ARCHIVE_UNAVAILABLE", retryable=False)
        await value.schedule_once()
        recovered = await db.repo.claim()
        assert recovered["job_id"] != first["job_id"]
        assert recovered["input_hash"] == first["input_hash"]
        await value.schedule_once()
        assert (await db.repo.current_inputs("c"))[DAY.isoformat()]["job_id"] == recovered["job_id"]
    finally:
        db.conn.close()


@pytest.mark.asyncio
async def test_scheduler_retains_elapsed_cutoff_when_planning_crosses_it():
    value = loop_service()
    now = CLOSE + timedelta(minutes=4, seconds=59)
    cutoff = CLOSE + timedelta(minutes=5)
    value.clock = lambda: now
    value._next_session_boundary.side_effect = [cutoff, cutoff + timedelta(days=1)]

    async def plan():
        nonlocal now
        now = cutoff + timedelta(seconds=1)

    value.schedule_once.side_effect = plan
    task = asyncio.create_task(value._schedule_loop())
    try:
        await until(lambda: value.schedule_once.await_count == 2)
        await asyncio.sleep(.02)
        assert value.schedule_once.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_auto_planner_does_not_overwrite_a_concurrently_advanced_head():
    value, _, _ = await service(selected=True)
    value.clock = lambda: CLOSE + timedelta(hours=2)
    value.jobs.enqueue.side_effect = LostReportLease("REPORT_PLAN_CHANGED")
    await value.schedule_once()
    value.jobs.enqueue.assert_awaited_once()
    assert value.jobs.enqueue.call_args.kwargs["expected_head_job_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["calendar", "database", "database_without_boundary"])
async def test_infrastructure_failure_keeps_finite_recovery_deadline(monkeypatch, failure):
    value = loop_service()
    now = CLOSE + timedelta(hours=1)
    value.clock = lambda: now
    if failure == "calendar":
        value._next_session_boundary.side_effect = RuntimeError("calendar unavailable")
    else:
        value._next_session_boundary.return_value = None if failure == "database_without_boundary" else now + timedelta(hours=23)
        value.schedule_once.side_effect = RuntimeError("database unavailable")
    delays = []

    async def wait(awaitable, timeout):
        awaitable.close()
        delays.append(timeout)
        value._stopping = True

    monkeypatch.setattr(asyncio, "wait_for", wait)
    await value._schedule_loop()
    assert delays == [60]


@pytest.mark.asyncio
@pytest.mark.parametrize("clock,expected", [
    ("2026-10-30T19:59:00+00:00", "2026-10-30T20:05:00+00:00"),
    ("2026-10-31T21:00:00+00:00", "2026-11-02T21:05:00+00:00"),
    ("2026-11-27T17:59:00+00:00", "2026-11-27T18:05:00+00:00"),
    ("2026-12-25T17:00:00+00:00", "2026-12-28T21:05:00+00:00"),
])
async def test_real_xnys_cutoff_handles_fall_dst_weekend_half_day_and_holiday(clock, expected):
    value, _, _ = await service()
    value.calendar = CashEquityCalendar()
    value.clock = lambda: datetime.fromisoformat(clock)
    assert (await value._next_session_boundary()).isoformat() == expected


@pytest.mark.asyncio
async def test_archive_discovery_and_worker_market_reads_share_one_replica_lane():
    first, row1, _ = await service(selected=True)
    second, row2, _ = await service(selected=True)
    db = InputQueueDatabase()
    first.input_queue, second.input_queue = db.queue(), db.queue()
    active = maximum = market_reads = 0

    def wrapped(original, market=False):
        async def read(*args, **kwargs):
            nonlocal active, maximum, market_reads
            active += 1
            maximum = max(maximum, active)
            market_reads += int(market)
            try:
                await asyncio.sleep(0)
                return await original(*args, **kwargs)
            finally:
                active -= 1
        return read

    for value in (first, second):
        value.screeners.request = wrapped(value.screeners.request)
        value.engine.prepare_instance = wrapped(value.engine.prepare_instance, market=True)
    await asyncio.gather(first.prepare_day(row1, await first.calendar.session(DAY)),
                         second.prepare_day(row2, await second.calendar.session(DAY)))
    assert maximum == 1 and market_reads == 6
    assert first.engine.runs == second.engine.runs == 0


@pytest.mark.asyncio
async def test_manual_discovery_reads_days_in_order_without_fanout():
    value = calculation_service()
    days = [DAY - timedelta(days=index) for index in reversed(range(8))]
    value._archived_dates.return_value = days
    value._selection.return_value = (None, ["scan"])
    active = maximum = 0
    seen = []

    async def read(row, day):
        nonlocal active, maximum
        seen.append(day)
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0)
        active -= 1
        return {"planHash": "verified"}

    value._read_archive = read
    await value.request_calculation("c", expected_revision=1, request_id=REQUEST)
    assert maximum == 1 and seen == days


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['archive', 'calendar', 'enqueue'])
async def test_isolated_per_day_infrastructure_failures_schedule_recovery(monkeypatch, failure):
    from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
    value, _, _ = await service()
    value._next_session_boundary = AsyncMock(return_value=CLOSE + timedelta(days=1, minutes=5))
    if failure == 'archive':
        value._archived_dates.side_effect = ReportInputsUnavailable('REPORT_SCREENERS_UNAVAILABLE')
    elif failure == 'calendar':
        value.calendar.session.side_effect = RuntimeError('calendar read failed')
    else:
        value.jobs.enqueue.side_effect = RuntimeError('enqueue commit failed')
    delays = []

    async def wait(awaitable, timeout):
        awaitable.close()
        delays.append(timeout)
        value._stopping = True

    monkeypatch.setattr(asyncio, 'wait_for', wait)
    await value._schedule_loop()
    assert delays == [60]


@pytest.mark.asyncio
async def test_worker_database_failure_never_discards_its_recovery_deadline(monkeypatch):
    value = loop_service()
    value.clock = lambda: CLOSE
    value.jobs.claim.side_effect = RuntimeError('database unavailable')
    delays = []

    async def wait(awaitable, timeout):
        awaitable.close()
        delays.append(timeout)
        value._stopping = True

    monkeypatch.setattr(asyncio, 'wait_for', wait)
    await value._worker_loop()
    assert delays == [60.01]


@pytest.mark.asyncio
async def test_failed_source_resume_remains_pending_until_database_recovery():
    value = loop_service()
    value.jobs.resume_waiting_inputs.side_effect = [RuntimeError('transient database error'), None]
    with pytest.raises(RuntimeError):
        await value._inputs_changed({'new candidate'})
    assert value._wake.is_set() and value._input_generation != value._resumed_input_generation
    task = asyncio.create_task(value._schedule_loop())
    try:
        await until(lambda: value.schedule_once.await_count == 1)
        assert value.jobs.resume_waiting_inputs.await_count == 2
        assert value._input_generation == value._resumed_input_generation
        await asyncio.sleep(.02)
        assert value.jobs.resume_waiting_inputs.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('code,timed,retryable', [('REPORT_HISTORY_UNAVAILABLE', True, True),
    ('REPORT_SCREENERS_UNAVAILABLE', True, True), ('REPORT_HISTORY_PROVIDER_UNAVAILABLE', True, True),
    ('REPORT_CONTRACT_SPEC_MISSING', False, True),
    ('REPORT_INSTRUMENT_REFERENCE_UNRESOLVED', False, False)])
async def test_worker_only_transport_failures_get_timed_input_retry(code, timed, retryable):
    from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
    value, _, _ = await service()
    value.prepare_day = AsyncMock(side_effect=ReportInputsUnavailable(code))
    await value.run_claimed({'job_id': 'j', 'combo_id': 'c', 'session_date': DAY,
                            'lease_token': 'lease', 'input_hash': 'pending'})
    assert value.jobs.fail.await_args.kwargs['retry_on_timer'] is timed
    assert value.jobs.fail.await_args.kwargs['retryable'] is retryable
    value.jobs.complete.assert_not_called()


@pytest.mark.asyncio
async def test_scheduler_resume_success_wakes_worker_that_already_drained_failed_hint():
    value = loop_service()
    value.jobs.resume_waiting_inputs.side_effect = [RuntimeError('database temporarily down'), None]
    with pytest.raises(RuntimeError):
        await value._inputs_changed({'late inputs'})
    worker = asyncio.create_task(value._worker_loop())
    try:
        await until(lambda: value.jobs.claim.await_count == 1)
        await asyncio.sleep(.01)
        # Scheduler recovery uses this method independently of the original
        # source callback. It must wake consumers after the QUEUED commit.
        await value._resume_inputs()
        await until(lambda: value.jobs.claim.await_count == 2)
        assert value._input_generation == value._resumed_input_generation
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('waiting', [False, True])
@pytest.mark.parametrize('failure', ['lost', 'database'])
async def test_lease_failure_cancels_input_and_never_continues_stale_job(monkeypatch, waiting, failure):
    from src.strategy_spec_service.combination_jobs import LostReportLease
    value, _, _ = await service()
    db = InputQueueDatabase()
    value.input_queue = db.queue()
    entered, released = asyncio.Event(), asyncio.Event()
    pulse_ready = asyncio.Event()
    original_sleep = asyncio.sleep
    foreign = None

    async def read():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    async def prepare(*args, **kwargs):
        pulse_ready.set()
        return await value.input_queue.run(read)

    async def sleep(delay):
        if delay == 30:
            await pulse_ready.wait()
            if not waiting:
                await entered.wait()
        else:
            await original_sleep(delay)

    if waiting:
        foreign = asyncio.create_task(db.queue().run(read))
        await entered.wait()
        entered.clear()
    value.prepare_day = prepare
    value.jobs.heartbeat.side_effect = LostReportLease('REPORT_LEASE_LOST') if failure == 'lost' else RuntimeError('database lost')
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    try:
        await value.run_claimed({'job_id': 'j', 'combo_id': 'c', 'session_date': DAY,
                                'lease_token': 'stale', 'input_hash': 'pending'})
        value.jobs.complete.assert_not_called()
        value.jobs.enqueue.assert_not_called()
        assert not value._running
        if failure == 'lost':
            value.jobs.fail.assert_not_called()
        else:
            assert value.jobs.fail.call_args.kwargs['retry_on_timer'] is True
        if waiting:
            assert not entered.is_set() and not released.is_set()
        else:
            assert released.is_set()
            assert await db.queue().run(AsyncMock(return_value='next')) == 'next'
    finally:
        if foreign:
            foreign.cancel()
            await asyncio.gather(foreign, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [
    "WAITING_INPUT", "REPLAN_REQUEST", "INITIAL_HISTORY_REQUEST", "CALCULATE_REQUEST",
])
async def test_scheduler_keeps_pending_day_with_its_original_worker(phase):
    value, _, _ = await service()
    # Older pending manifests do not carry the selection policy until prepared.
    value.jobs.current_inputs.return_value = {DAY.isoformat(): {
        "state": "QUEUED", "job_id": "existing", "input_json": json.dumps({
            "phase": phase, "engineDigest": "engine", "instrumentSpecPolicy": "historical-only",
        }),
    }}
    await value.schedule_once()
    value.screeners.request.assert_not_awaited()
    value.jobs.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_history_provider_keeps_scheduler_recovery_deadline():
    from src.strategy_spec_service.combination_refresh import ReportReplayCapability

    value, _, _ = await service()
    value.capability_for_combination = AsyncMock(side_effect=[
        ReportReplayCapability(False, "REPORT_HISTORY_PROVIDER_UNAVAILABLE"),
        ReportReplayCapability(True, engine_digest="engine"),
    ])
    with pytest.raises(RuntimeError, match="REPORT_PLANNING_INFRASTRUCTURE_UNAVAILABLE"):
        await value.schedule_once()
    value.jobs.enqueue.assert_not_awaited()
    await value.schedule_once()
    value.jobs.enqueue.assert_awaited_once()
