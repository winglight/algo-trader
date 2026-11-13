"""Unified calculation discovers facts and atomically reuses durable generations."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import asyncio
import json
import pytest

from src.strategy_spec_service.combination_refresh import (
    CombinationRefreshService,
    ReportInputsUnavailable,
    ReportReplayCapability,
)
from tests.strategy_spec_service.test_combination_initial_history import (
    database,
    manifests,
    START,
    END,
    REQUEST,
)
from tests.strategy_spec_service.test_combination_refresh import SESSION, CLOSE
from tests.strategy_spec_service.test_combination_input_queue import InputQueueDatabase


def db_with_receipts():
    db = database()
    db.conn.execute(
        "CREATE TABLE report_combination_calculations(combo_id TEXT,request_id TEXT,result_json TEXT,PRIMARY KEY(combo_id,request_id))"
    )
    return db


async def submit(db, **changes):
    args = dict(
        combo_id="c",
        snapshot_hash="frozen",
        manifests=[
            {**m, "scanPlanHash": "plan", "consumedScanHashes": ["scan"]} for m in manifests()
        ],
        skipped=[{"sessionDate": "2026-10-14", "reason": "SCAN_PARTIAL"}],
        expected_revision=1,
        request_id=REQUEST,
        history_anchor=START.isoformat(),
    )
    args.update(changes)
    return await db.repo.enqueue_calculation(**args)


@pytest.mark.asyncio
async def test_parallel_intents_and_retries_share_jobs_and_preserve_frozen_origin():
    db = db_with_receipts()
    first, retry = await asyncio.gather(submit(db), submit(db))
    assert first["jobs"] == retry["jobs"]
    assert sorted([first["reused"], retry["reused"]]) == [False, True]
    second = await submit(db, request_id="another-calculation-001", expected_revision=2)
    assert first["jobs"] == second["jobs"]
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_jobs").fetchone()[0] == 2
    assert db.one("report_combinations")["history_start"] == START.isoformat()
    assert db.one("report_combinations")["auto_update"] == 0


@pytest.mark.asyncio
async def test_failed_day_retries_but_completed_day_is_reused_and_conflict_is_atomic():
    db = db_with_receipts()
    first = await submit(db)
    db.conn.execute(
        "UPDATE report_combination_jobs SET state=CASE WHEN session_date=? THEN 'FAILED' ELSE 'COMPLETE' END",
        (START.isoformat(),),
    )
    with pytest.raises(ValueError, match="OPERATION_CONFLICT"):
        await submit(db, request_id="conflicting-request-01")
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_jobs").fetchone()[0] == 2
    second = await submit(db, expected_revision=2, request_id="next-calculation-001")
    assert second["jobs"][0]["jobId"] != first["jobs"][0]["jobId"]
    assert second["jobs"][1]["jobId"] == first["jobs"][1]["jobId"]
    assert db.one("report_combinations")["history_start"] == START.isoformat()


@pytest.mark.asyncio
async def test_new_calculation_releases_verified_queued_outage_backoff_but_receipt_retry_does_not():
    db = db_with_receipts()
    initial = await submit(db)
    job = await db.repo.claim()
    await db.repo.fail(job, reason='REPORT_SCREENERS_UNAVAILABLE', retry_on_timer=True)
    repeated = await submit(db)
    assert repeated['reused']
    pending = db.conn.execute('SELECT next_retry_at FROM report_combination_jobs WHERE job_id=?',
                              (job['job_id'],)).fetchone()
    assert pending['next_retry_at'] is not None
    fresh = await submit(db, expected_revision=4, request_id='recovered-calculation-001')
    assert [j['jobId'] for j in fresh['jobs']] == [j['jobId'] for j in initial['jobs']]
    assert fresh['jobs'][0]['reason'] is None
    resumed = await db.repo.claim()
    assert resumed['job_id'] == job['job_id']
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 2


@pytest.mark.asyncio
async def test_no_complete_archive_creates_no_zero_results_or_frozen_origin():
    db = db_with_receipts()
    result = await submit(db, manifests=[], history_anchor=None)
    assert result["eligibleDays"] == 0 and not result["jobs"]
    assert result["skipped"][0]["reason"] == "SCAN_PARTIAL"
    assert db.one("report_combinations")["history_start"] is None
    assert db.one("report_combinations")["revision"] == 2
    day = db.one("report_combination_days")
    assert day["state"] == "WAITING_DATA" and day["reason"] == "SCAN_PARTIAL"
    assert day["net_pnl"] is None and day["active_revision"] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_day_results").fetchone()[0] == 0


def service():
    row = {"combo_id": "c", "revision": 1, "snapshot_hash": "frozen", "snapshot_json": json.dumps({"usage": "GENERAL"})}
    value = CombinationRefreshService(
        SimpleNamespace(session_factory=None, fetch_one=AsyncMock(return_value=row)),
        screeners_client=None,
        engine=object(),
        calendar=SimpleNamespace(session=AsyncMock(return_value=SESSION)),
        clock=lambda: CLOSE + timedelta(days=3),
        input_queue=InputQueueDatabase().queue(),
    )
    value.capability_for_combination = AsyncMock(
        return_value=ReportReplayCapability(True, engine_digest="engine")
    )
    value._archived_dates = AsyncMock(return_value=[START, END])
    value._read_archive = AsyncMock(
        side_effect=[ReportInputsUnavailable("SCAN_PARTIAL"), {"planHash": "p"}]
    )
    value._selection = Mock(return_value=(None, ["s"]))
    value.jobs = SimpleNamespace(
        calculation_result=AsyncMock(return_value=None),
        current_inputs=AsyncMock(return_value={}),
        enqueue_calculation=AsyncMock(return_value={"accepted": True}),
    )
    return value


@pytest.mark.asyncio
async def test_partial_day_does_not_reject_other_available_days_and_no_market_replay_in_request():
    value = service()
    result = await value.request_calculation("c", expected_revision=1, request_id=REQUEST)
    assert result["accepted"]
    args = value.jobs.enqueue_calculation.call_args.kwargs
    assert [m["sessionDate"] for m in args["manifests"]] == [END.isoformat()]
    assert args["history_anchor"] == END.isoformat()
    assert args["skipped"] == [{"sessionDate": START.isoformat(), "reason": "SCAN_PARTIAL"}]


@pytest.mark.asyncio
async def test_service_outage_does_not_publish_misleading_empty_success():
    value = service()
    value._read_archive = AsyncMock(
        side_effect=ReportInputsUnavailable("REPORT_SCREENERS_ACCESS_DENIED")
    )
    with pytest.raises(ReportInputsUnavailable, match="ACCESS_DENIED"):
        await value.request_calculation("c", expected_revision=1, request_id=REQUEST)
    value.jobs.enqueue_calculation.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_definition_day_is_visible_but_not_added_to_economic_samples():
    db = db_with_receipts()
    exclusion = {"sessionDate": "2026-10-30", "reason": "REPORT_SCREENER_REVISION_CHANGED"}
    result = await submit(db, manifests=[], skipped=[exclusion], history_anchor=None)
    assert not result['jobs'] and result['eligibleDays'] == 0
    day = db.one('report_combination_days')
    assert day['session_date'] == '2026-10-30'
    assert day['reason'] == exclusion['reason'] and day['net_pnl'] is None
    assert db.one('report_combinations')['history_start'] is None

@pytest.mark.asyncio
async def test_discovery_exclusion_preserves_existing_completed_economics():
    db = db_with_receipts()
    db.conn.execute("INSERT INTO report_combination_days VALUES('c','2026-10-30','COMPLETE',NULL,'12.5',1,7)")
    await submit(db, manifests=[], skipped=[{'sessionDate':'2026-10-30',
        'reason':'REPORT_SCREENER_REVISION_CHANGED'}], history_anchor=None)
    day = db.one('report_combination_days')
    assert day['state'] == 'COMPLETE' and day['net_pnl'] == '12.5' and day['active_revision'] == 7

@pytest.mark.asyncio
async def test_changed_definition_is_a_visible_exclusion_not_a_replay_manifest():
    value = service()
    value._read_archive.side_effect = [ReportInputsUnavailable('REPORT_SCREENER_REVISION_CHANGED'), {'planHash':'p'}]
    await value.request_calculation('c', expected_revision=1, request_id=REQUEST)
    args = value.jobs.enqueue_calculation.call_args.kwargs
    assert [m['sessionDate'] for m in args['manifests']] == [END.isoformat()]
    assert args['skipped'] == [{'sessionDate': START.isoformat(), 'reason':'REPORT_SCREENER_REVISION_CHANGED'}]




@pytest.mark.asyncio
async def test_preflight_status_updates_do_not_conflict_with_unchanged_user_configuration():
    from src.strategy_spec_service.combination_jobs import calculation_configuration
    db = db_with_receipts()
    expected = calculation_configuration(dict(db.one('report_combinations')))
    # A background day transition advances the public result revision only.
    db.conn.execute("UPDATE report_combinations SET revision=revision+1")
    result = await submit(db, expected_configuration=expected)
    assert result['eligibleDays'] == 2
    assert db.one('report_combinations')['revision'] == 3


@pytest.mark.asyncio
async def test_preflight_still_rejects_a_changed_configuration_atomically():
    from src.strategy_spec_service.combination_jobs import calculation_configuration
    db = db_with_receipts()
    expected = calculation_configuration(dict(db.one('report_combinations')))
    db.conn.execute("UPDATE report_combinations SET auto_update=1,revision=revision+1")
    with pytest.raises(ValueError, match='OPERATION_CONFLICT'):
        await submit(db, expected_configuration=expected)
    assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0] == 0


@pytest.mark.asyncio
async def test_market_updates_do_not_release_portfolio_predecessor_waits():
    db = db_with_receipts()
    await submit(db)
    db.conn.execute("UPDATE report_combination_jobs SET state='WAITING_DATA',reason='REPORT_PORTFOLIO_PREVIOUS_DAY_PENDING'")
    await db.repo.resume_waiting_inputs()
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_jobs WHERE state='QUEUED'").fetchone()[0] == 0
    db.conn.execute("UPDATE report_combination_jobs SET reason='REPORT_HISTORY_UNAVAILABLE' WHERE session_date=?", (START.isoformat(),))
    await db.repo.resume_waiting_inputs()
    assert db.conn.execute("SELECT COUNT(*) FROM report_combination_jobs WHERE state='QUEUED'").fetchone()[0] == 1
