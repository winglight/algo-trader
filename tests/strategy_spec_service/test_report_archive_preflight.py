"""Actual frozen archive contract must pass before a durable history origin exists."""
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
from src.strategy_spec_service.reports_api import router
from tests.strategy_spec_service.test_combination_initial_history import database, REQUEST
from tests.strategy_spec_service.test_combination_refresh import service, DAY, SESSION


async def coordinator():
    db = database()
    value, frozen, archive = await service(selected=True)
    value.jobs = db.repo
    async def current(*args):
        return {**frozen, **db.one('report_combinations')}
    value.repo.fetch_one = AsyncMock(side_effect=current)
    return value, db, archive


def untouched(db):
    assert db.one('report_combinations')['history_start'] is None
    assert db.one('report_combinations')['revision'] == 1
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 0
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_days').fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('status,detail,code', [
    (404, 'screener_report_scan_plan_missing', 'REPORT_SCAN_ARCHIVE_UNAVAILABLE'),
    (503, 'screeners_report_schema_unavailable', 'REPORT_SCAN_SCHEMA_UNAVAILABLE'),
    (403, 'forbidden', 'REPORT_SCREENERS_ACCESS_DENIED'),
    (503, 'screeners_report_archive_unavailable', 'REPORT_SCREENERS_UNAVAILABLE'),
])
async def test_missing_or_unreadable_archive_never_freezes_history(status, detail, code):
    value, db, _ = await coordinator()
    value.screeners.request.return_value = httpx.Response(status, json={'detail': {'code': detail}})
    with pytest.raises(ReportInputsUnavailable, match=code) as error:
        await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    assert error.value.session_date == DAY
    untouched(db)
    assert value.engine.runs == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation,code', [
    ('missing_slot', 'SCAN_COVERAGE_GAP'),
    ('wrong_hash', 'REPORT_SCAN_IDENTITY_MISMATCH'),
    ('wrong_day', 'REPORT_SCAN_IDENTITY_MISMATCH'),
    ('current_membership', 'REPORT_SCAN_IDENTITY_MISMATCH'),
])
async def test_causal_evidence_not_current_membership_controls_admission(mutation, code):
    value, db, archive = await coordinator()
    broken = deepcopy(archive)
    if mutation == 'missing_slot': broken['scans'] = broken['scans'][1:]
    elif mutation == 'wrong_hash': broken['definitionHash'] = 'b' * 64
    elif mutation == 'wrong_day': broken['sessionDate'] = (DAY - timedelta(days=1)).isoformat()
    else: broken = {'candidates': [{'symbol': 'QQQ'}]}
    value.screeners.request.return_value = httpx.Response(200, json=broken)
    with pytest.raises(ReportInputsUnavailable, match=code):
        await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    untouched(db)
    assert value.screeners.request.await_args.args[0] == 'GET'
    assert value.screeners.request.await_args.kwargs['params']['definitionHash'] == archive['definitionHash']


@pytest.mark.asyncio
async def test_failed_preflight_can_recover_same_range_without_changing_revision():
    value, db, archive = await coordinator()
    value.screeners.request.return_value = httpx.Response(404, json={'detail': {'code': 'screener_report_scan_plan_missing'}})
    with pytest.raises(ReportInputsUnavailable):
        await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    untouched(db)
    value.screeners.request.return_value = httpx.Response(200, json=archive)
    result = await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST)
    assert result['jobs'][0]['state'] == 'QUEUED'
    assert db.one('report_combinations')['history_start'] == DAY.isoformat()
    assert db.one('report_combinations')['auto_update'] == 0
    value.screeners.request.side_effect = AssertionError('idempotent retry must reuse durable jobs')
    assert (await value.request_initial_history('c', DAY, DAY, expected_revision=1, request_id=REQUEST))['jobs'] == result['jobs']
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 1
    assert value.engine.runs == 0


@pytest.mark.asyncio
async def test_later_missing_day_rolls_back_entire_new_range_before_writes():
    from dataclasses import replace
    value, db, archive = await coordinator()
    previous = DAY - timedelta(days=1)
    prior = replace(SESSION, session_date=previous, session_open=SESSION.session_open-timedelta(days=1),
                    session_close=SESSION.session_close-timedelta(days=1))
    value.calendar.session.side_effect = lambda day: prior if day == previous else SESSION
    # A valid first day's selection is checked with the real selector; its full
    # shifted archive is not required to prove the all-or-nothing enqueue boundary.
    read = AsyncMock(side_effect=[archive, ReportInputsUnavailable('REPORT_SCAN_ARCHIVE_UNAVAILABLE')])
    value._read_archive = read
    original = value._selection
    value._selection = lambda row, session, source: original(row, SESSION, source)
    with pytest.raises(ReportInputsUnavailable) as error:
        await value.request_initial_history('c', previous, DAY, expected_revision=1, request_id=REQUEST)
    assert error.value.session_date == DAY
    untouched(db)


@pytest.mark.asyncio
async def test_http_preflight_failure_has_exact_day_code_and_no_private_payload():
    app = FastAPI(); app.include_router(router)
    app.state.combination_refresh_service = SimpleNamespace(request_initial_history=AsyncMock(
        side_effect=ReportInputsUnavailable('REPORT_SCAN_ARCHIVE_UNAVAILABLE', session_date=DAY)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        result = await client.post('/spec/reports/v2/combinations/c/backfill', json={
            'startDate': DAY.isoformat(), 'endDate': DAY.isoformat(), 'expectedRevision': 1, 'requestId': REQUEST})
    assert result.status_code == 409
    detail = result.json()['detail']
    assert set(detail) == {'code', 'sessionDate', 'message'}
    assert detail['sessionDate'] == DAY.isoformat()
    assert detail['code'] == 'REPORT_SCAN_ARCHIVE_UNAVAILABLE'
    assert '未创建回填任务' in detail['message']


@pytest.mark.asyncio
async def test_preflight_reads_are_bounded_and_cancelled_requests_cannot_enqueue():
    import asyncio
    from dataclasses import replace
    from unittest.mock import Mock
    value, db, _ = await coordinator()
    first = DAY - timedelta(days=7)
    value.calendar.session.side_effect = lambda day: replace(SESSION, session_date=day,
        session_open=SESSION.session_open-(DAY-day), session_close=SESSION.session_close-(DAY-day))
    active = peak = calls = 0
    gate = asyncio.Event()
    async def read(*args):
        nonlocal active, peak, calls
        active += 1; calls += 1; peak = max(peak, active)
        try:
            await gate.wait()
            return {}
        finally:
            active -= 1
    value._read_archive = read
    value._selection = Mock(return_value=((), []))
    task = asyncio.create_task(value.request_initial_history('c', first, DAY,
        expected_revision=1, request_id=REQUEST))
    while calls < 4:
        await asyncio.sleep(0)
    assert active == peak == 4 and calls == 4
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert active == 0 and calls == 4
    untouched(db)


@pytest.mark.asyncio
async def test_concurrent_same_intent_still_uses_atomic_one_time_history():
    import asyncio
    value, db, _ = await coordinator()
    first, second = await asyncio.gather(*(value.request_initial_history('c', DAY, DAY,
        expected_revision=1, request_id=REQUEST) for _ in range(2)))
    assert first['jobs'] == second['jobs']
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 1
    assert db.one('report_combinations')['revision'] == 2
