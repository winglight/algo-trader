"""Atomic initial history uses existing durable day jobs and the shared runner."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.strategy_spec_service.combination_jobs import LostReportLease
from src.strategy_spec_service.combination_refresh import CombinationRefreshService, ReportReplayCapability
from tests.strategy_spec_service.test_combination_jobs import Database
from tests.strategy_spec_service.test_combination_refresh import DAY, SESSION, CLOSE

START = date(2026, 10, 15)
END = date(2026, 10, 16)
REQUEST = 'initial-history-request-001'


def database():
    db = Database()
    db.conn.execute('ALTER TABLE report_combinations ADD COLUMN history_start TEXT')
    db.conn.execute('UPDATE report_combinations SET auto_update=0')
    return db


def manifests():
    return [{'schemaVersion': 'report-day-input.v1', 'comboId': 'c', 'sessionDate': day.isoformat(),
             'snapshotHash': 'frozen', 'engineDigest': 'engine'} for day in [START, END]]


async def submit(db, **overrides):
    args = dict(combo_id='c', start_date=START, end_date=END, snapshot_hash='frozen',
                manifests=manifests(), expected_revision=1, request_id=REQUEST)
    args.update(overrides)
    return await db.repo.enqueue_initial_history(**args)


@pytest.mark.asyncio
async def test_atomic_initial_history_works_paused_and_retries_share_actual_jobs():
    db = database()
    first, repeat = await asyncio.gather(submit(db), submit(db))
    assert first['jobs'] == repeat['jobs']
    assert sorted([first['reused'], repeat['reused']]) == [False, True]
    assert len(first['jobs']) == 2
    combo = db.one('report_combinations')
    assert combo['auto_update'] == 0
    assert combo['history_start'] == START.isoformat()
    assert combo['revision'] == 2
    job = await db.repo.claim()
    retry = await submit(db, request_id='another-browser-intent-0002')
    assert any(j['jobId'] == job['job_id'] and j['state'] == 'RUNNING' for j in retry['jobs'])
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 2


@pytest.mark.asyncio
async def test_retry_follows_worker_continuation_without_resetting_anchor():
    db = database()
    await submit(db)
    job = await db.repo.claim()
    continuation = await db.repo.enqueue(combo_id='c', session_date=date.fromisoformat(job['session_date']),
        snapshot_hash='frozen', manifest={'phase': 'READY', 'engineDigest': 'engine'}, continuation_job=job)
    retry = await submit(db)
    assert continuation['job_id'] in [j['jobId'] for j in retry['jobs']]
    assert db.one('report_combinations')['history_start'] == START.isoformat()
    with pytest.raises(LostReportLease):
        await db.repo.heartbeat(job['job_id'], job['lease_token'])


@pytest.mark.asyncio
@pytest.mark.parametrize('changes,error', [
    ({'start_date': START - timedelta(days=1)}, 'REPORT_HISTORY_ALREADY_INITIALIZED'),
    ({'end_date': END + timedelta(days=1)}, 'REPORT_HISTORY_ALREADY_INITIALIZED'),
    ({'snapshot_hash': 'changed'}, 'REPORT_SNAPSHOT_CHANGED'),
    ({'combo_id': 'other'}, 'Combination not found'),
])
async def test_initial_history_cannot_change_identity_or_frozen_range(changes, error):
    db = database()
    await submit(db)
    with pytest.raises((ValueError, KeyError), match=error):
        await submit(db, **changes)
    assert db.one('report_combinations')['history_start'] == START.isoformat()


@pytest.mark.asyncio
async def test_existing_auto_history_and_nonlocal_scope_cannot_be_initialized():
    db = database()
    db.conn.execute("INSERT INTO report_combination_days(combo_id,session_date,state) VALUES('c','2026-10-16','COMPLETE')")
    with pytest.raises(ValueError, match='ALREADY_INITIALIZED'):
        await submit(db)
    db.conn.execute("UPDATE report_combinations SET local_scope='other'")
    with pytest.raises(KeyError):
        await submit(db)


@pytest.mark.asyncio
async def test_revision_conflict_and_partial_insert_rollback_leave_no_jobs_or_anchor():
    db = database()
    with pytest.raises(ValueError, match='OPERATION_CONFLICT'):
        await submit(db, expected_revision=2)
    invalid = manifests()
    invalid[-1]['snapshotHash'] = 'changed'
    with pytest.raises(ValueError, match='RANGE_INVALID'):
        await submit(db, manifests=invalid)
    assert db.one('report_combinations')['history_start'] is None
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 0
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_days').fetchone()[0] == 0


def service():
    repo = SimpleNamespace(session_factory=None, fetch_one=AsyncMock(return_value={'snapshot_hash': 'frozen'}))
    value = CombinationRefreshService(repo, screeners_client=None, engine=object(),
        calendar=SimpleNamespace(session=AsyncMock(return_value=SESSION)), clock=lambda: CLOSE + timedelta(minutes=6))
    value.capability_for_combination = AsyncMock(return_value=ReportReplayCapability(True, engine_digest='engine'))
    value._read_archive = AsyncMock(return_value={'archive': 'verified by selection'})
    value._selection = Mock(return_value=((), []))
    value.jobs = SimpleNamespace(initial_history_result=AsyncMock(return_value=None), enqueue_initial_history=AsyncMock(return_value={'jobs': [{'jobId': 'real-job'}]}))
    return value


@pytest.mark.asyncio
async def test_initial_request_checks_frozen_archive_before_async_jobs_not_runner():
    value = service()
    response = await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    assert response['jobs'][0]['jobId'] == 'real-job'
    payload = value.jobs.enqueue_initial_history.call_args.kwargs
    assert payload['manifests'][0]['calendar'] == SESSION.payload()
    value._read_archive.assert_awaited_once_with({'snapshot_hash': 'frozen'}, DAY)
    value._selection.assert_called_once_with({'snapshot_hash': 'frozen'}, SESSION,
                                             {'archive': 'verified by selection'})
    assert value._wake.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('start,end,error', [
    (DAY, DAY - timedelta(days=1), 'RANGE_INVALID'),
    (DAY - timedelta(days=366), DAY, 'RANGE_INVALID'),
    (DAY, DAY + timedelta(days=1), 'SESSION_NOT_FINAL'),
])
async def test_range_validation_happens_before_any_jobs(start, end, error):
    value = service()
    with pytest.raises(ValueError, match=error):
        await value.request_initial_history('c', start, end, expected_revision=1, request_id=REQUEST)
    value.jobs.enqueue_initial_history.assert_not_awaited()


@pytest.mark.asyncio
async def test_closed_range_and_unfinalized_session_are_not_zero_success():
    from dataclasses import replace
    value = service()
    value.calendar.session.return_value = replace(SESSION, session_open=None, session_close=None)
    with pytest.raises(ValueError, match='NO_SESSIONS'):
        await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    value.calendar.session.return_value = SESSION
    value.clock = lambda: CLOSE + timedelta(minutes=4)
    with pytest.raises(ValueError, match='SESSION_NOT_FINAL'):
        await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    value.jobs.enqueue_initial_history.assert_not_awaited()


@pytest.mark.asyncio
async def test_durable_retry_does_not_need_capability_or_calendar():
    value = service()
    prior = {'comboId': 'c', 'reused': True, 'jobs': [{'jobId': 'persisted-job'}]}
    value.jobs.initial_history_result.return_value = prior
    value.capability_for_combination.side_effect = RuntimeError('engine unavailable')
    value.calendar.session.side_effect = RuntimeError('calendar unavailable')
    assert await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST) == prior
    value.capability_for_combination.assert_not_awaited()
    value.calendar.session.assert_not_awaited()


@pytest.mark.asyncio
async def test_initial_result_lookup_preserves_scope_and_range():
    db = database()
    assert await db.repo.initial_history_result('c', START, END) is None
    await submit(db)
    retry = await db.repo.initial_history_result('c', START, END)
    assert retry['reused'] and len(retry['jobs']) == 2
    with pytest.raises(ValueError, match='ALREADY_INITIALIZED'):
        await db.repo.initial_history_result('c', START, END + timedelta(days=1))
    db.conn.execute("UPDATE report_combinations SET local_scope='other'")
    assert await db.repo.initial_history_result('c', START, END) is None


@pytest.mark.asyncio
async def test_api_returns_accepted_real_ids_and_validation_errors():
    from fastapi import FastAPI
    import httpx
    from src.strategy_spec_service.reports_api import router
    app = FastAPI()
    app.include_router(router)
    refresh = SimpleNamespace(request_initial_history=AsyncMock(return_value={
        'comboId': 'c', 'jobs': [{'jobId': 'rjob-persisted', 'sessionDate': DAY.isoformat(), 'state': 'QUEUED'}]}))
    app.state.combination_refresh_service = refresh
    body = {'startDate': DAY.isoformat(), 'endDate': DAY.isoformat(), 'expectedRevision': 1, 'requestId': REQUEST}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/spec/reports/v2/combinations/c/backfill', json=body)
        assert response.status_code == 202 and response.json()['jobs'][0]['jobId'] == 'rjob-persisted'
        refresh.request_initial_history.assert_awaited_once_with('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
        for invalid in [{**body, 'startDate': 'invalid'}, {**body, 'expectedRevision': 0}, {**body, 'requestId': 'x'}]:
            assert (await client.post('/spec/reports/v2/combinations/c/backfill', json=invalid)).status_code == 422
        refresh.request_initial_history.side_effect = KeyError('Combination not found')
        assert (await client.post('/spec/reports/v2/combinations/other/backfill', json=body)).status_code == 404
        refresh.request_initial_history.side_effect = ValueError('REPORT_HISTORY_ALREADY_INITIALIZED')
        response = await client.post('/spec/reports/v2/combinations/c/backfill', json=body)
        assert response.status_code == 409 and response.json()['detail'] == 'REPORT_HISTORY_ALREADY_INITIALIZED'
        app.state.combination_refresh_service = None
        assert (await client.post('/spec/reports/v2/combinations/c/backfill', json=body)).status_code == 409


@pytest.mark.asyncio
async def test_list_detail_exposes_current_job_ids_and_errors():
    from src.strategy_spec_service.combination_reports import CombinationReports
    from tests.strategy_spec_service.test_combination_refresh import service as refresh_service

    db = database()
    for column in ['screener_id', 'package_id', 'screener_name', 'strategy_name', 'version_label', 'snapshot_json']:
        db.conn.execute(f'ALTER TABLE report_combinations ADD COLUMN {column} TEXT')
    _, frozen, _ = await refresh_service()
    db.conn.execute("UPDATE report_combinations SET package_id='1', snapshot_json=?", (frozen['snapshot_json'],))
    await submit(db)
    job = await db.repo.claim()
    await db.repo.fail(job, reason='REPORT_SCAN_ARCHIVE_UNAVAILABLE')
    report = CombinationReports(db.repo, None, screeners_client=None)
    report._availability = AsyncMock(return_value={})
    result = await report.get('c')
    assert result['autoUpdate'] is False
    assert result['historyStart'] == START.isoformat()
    assert result['completeDays'] == 0 and result['targetDays'] == 1
    assert result['excludedDays'] == 1
    assert any(day['jobId'] == job['job_id'] and day['state'] == 'WAITING_DATA'
               and day['reason'] == 'REPORT_SCAN_ARCHIVE_UNAVAILABLE' for day in result['days'])


@pytest.mark.asyncio
async def test_paused_initial_history_runs_through_fenced_continuation_and_stays_bounded():
    from tests.strategy_spec_service.test_combination_refresh import service as refresh_service

    db = database()
    value, frozen, _ = await refresh_service(selected=True)
    value.jobs = db.repo

    async def current_combination(*_args, **_kwargs):
        return {**frozen, **db.one('report_combinations')}

    value.repo.fetch_one = AsyncMock(side_effect=current_combination)
    value.repo.fetch_all = db.repo.fetch_all
    value.engine.prepare_instance = AsyncMock(wraps=value.engine.prepare_instance)
    original_snapshot = frozen['snapshot_json']
    original_bundle = frozen['bundle_storage_json']

    submitted = await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    assert value.engine.runs == 0
    # Admission proves the exact frozen scan archive before fixing history_start;
    # actual price preparation and strategy execution remain asynchronous.
    value.screeners.request.assert_awaited_once()
    requested = await db.repo.claim()
    assert requested['job_id'] == submitted['jobs'][0]['jobId']
    intent = json.loads(requested['input_json'])
    assert intent['phase'] == 'INITIAL_HISTORY_REQUEST'
    assert intent['historyAnchorDate'] == DAY.isoformat()
    await value.run_claimed(requested)

    ready = await db.repo.claim()
    assert ready['job_id'] != requested['job_id']
    assert json.loads(ready['input_json'])['phase'] == 'READY'
    assert ready['generation'] == 2
    with pytest.raises(LostReportLease):
        await db.repo.heartbeat(requested['job_id'], requested['lease_token'])
    await value.run_claimed(ready)

    day = db.one('report_combination_days')
    assert (day['state'], day['net_pnl'], day['trade_count'], day['active_revision']) == ('COMPLETE', '6.45', 3, 1)
    assert value.engine.runs == 3
    assert db.one('report_combinations')['auto_update'] == 0
    assert db.one('report_combinations')['history_start'] == DAY.isoformat()
    assert frozen['snapshot_json'] == original_snapshot
    assert frozen['bundle_storage_json'] == original_bundle
    assert all(call.kwargs['history_anchor'] == datetime(2026, 10, 16, 4, tzinfo=timezone.utc)
               for call in value.engine.prepare_instance.call_args_list)
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_day_results').fetchone()[0] == 1

    await value.schedule_once()
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 2
    assert await db.repo.claim() is None
    value.engine = None
    value.calendar.session.side_effect = RuntimeError('calendar unavailable after acceptance')
    retry = await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    assert retry['reused'] and retry['jobs'] == [{
        'jobId': ready['job_id'], 'sessionDate': DAY.isoformat(), 'state': 'COMPLETE', 'reason': None}]


@pytest.mark.asyncio
async def test_exact_366_calendar_days_are_allowed_with_only_real_sessions_enqueued():
    from src.strategy_spec_service.combination_calendar import CashEquityCalendar

    value = service()
    calendar = CashEquityCalendar()
    value.calendar = SimpleNamespace(session=AsyncMock(wraps=calendar.session))
    start = DAY - timedelta(days=365)
    await value.request_initial_history('c', start, DAY, expected_revision=1, request_id=REQUEST)
    assert value.calendar.session.await_count == 366
    payload = value.jobs.enqueue_initial_history.call_args.kwargs
    assert payload['start_date'] == start and payload['end_date'] == DAY
    planned = payload['manifests']
    assert planned[0]['sessionDate'] == start.isoformat()
    assert planned[-1]['sessionDate'] == DAY.isoformat()
    assert all(not manifest['calendar']['closed'] for manifest in planned)
    assert '2025-12-25' not in {manifest['sessionDate'] for manifest in planned}
    assert len({manifest['sessionDate'] for manifest in planned}) == len(planned)


@pytest.mark.asyncio
async def test_initial_history_holiday_half_day_and_finality_use_exchange_calendar():
    from src.strategy_spec_service.combination_calendar import CashEquityCalendar

    value = service()
    value.calendar = CashEquityCalendar()
    value.clock = lambda: datetime(2026, 11, 27, 18, 4, 59, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match='SESSION_NOT_FINAL'):
        await value.request_initial_history('c', date(2026, 11, 26), date(2026, 11, 27),
                                            expected_revision=1, request_id=REQUEST)
    value.jobs.enqueue_initial_history.assert_not_awaited()
    value.clock = lambda: datetime(2026, 11, 27, 18, 5, tzinfo=timezone.utc)
    await value.request_initial_history('c', date(2026, 11, 26), date(2026, 11, 27),
                                        expected_revision=1, request_id=REQUEST)
    planned = value.jobs.enqueue_initial_history.call_args.kwargs['manifests']
    assert [manifest['sessionDate'] for manifest in planned] == ['2026-11-27']
    assert planned[0]['calendar']['sessionOpen'] == '2026-11-27T14:30:00+00:00'
    assert planned[0]['calendar']['sessionClose'] == '2026-11-27T18:00:00+00:00'


@pytest.mark.asyncio
async def test_initial_history_dst_transition_preserves_new_york_session_dates():
    from src.strategy_spec_service.combination_calendar import CashEquityCalendar

    value = service()
    value.calendar = CashEquityCalendar()
    await value.request_initial_history('c', date(2026, 3, 6), date(2026, 3, 9),
                                        expected_revision=1, request_id=REQUEST)
    planned = value.jobs.enqueue_initial_history.call_args.kwargs['manifests']
    assert [manifest['sessionDate'] for manifest in planned] == ['2026-03-06', '2026-03-09']
    assert [manifest['calendar']['sessionOpen'] for manifest in planned] == [
        '2026-03-06T14:30:00+00:00', '2026-03-09T13:30:00+00:00']
    assert all(manifest['calendar']['timeZone'] == 'America/New_York' for manifest in planned)
