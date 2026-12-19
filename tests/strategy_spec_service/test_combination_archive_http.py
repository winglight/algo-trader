"""Real scan route/client and report SQL jobs: missing inputs never become zero."""
import asyncio
from datetime import timedelta
from decimal import Decimal
import json
import logging
import re
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware
from ati_shared_sdk.common.screeners_api import ScreenersServiceClient
from ati_shared_sdk.common.screener_report_replay import ARCHIVE_VERSION, ReportScanPlan
from src.screeners.recommendations import RecommendationObservation
from src.screeners.repository import ScreenersRepository
from src.screeners.routes.report_scans import router
from src.screeners.service import ScreenersService
from src.strategy_spec_service.combination_refresh import ReportInputsUnavailable
from src.strategy_spec_service.reports_api import router as reports_router
from tests.screeners.test_report_scan_archive import SqliteArchiveStore
from tests.screeners.test_runtime_coordinator import _settings
from tests.strategy_spec_service.test_combination_initial_history import database
from tests.strategy_spec_service.test_combination_refresh import DAY, SESSION, service


async def route_consumer(*, selected=False):
    coordinator, row, archive = await service(selected=selected)
    store = SqliteArchiveStore()
    repo = ScreenersRepository(store.session)
    app = FastAPI()
    app.state.screeners_service = ScreenersService(
        settings=_settings(), repository=repo, redis_client=None,
        broker_runner_resolver=None, strategy_spec_resolver=None,
    )
    app.include_router(router)
    app.add_middleware(RequestIdMiddleware)
    requests = []

    @app.middleware("http")
    async def capture(request, call_next):
        requests.append((request.url.path, dict(request.query_params), request.headers.get("x-request-id")))
        return await call_next(request)

    async def resolve():
        return "http://offline-screeners"

    coordinator.screeners = ScreenersServiceClient(
        base_url_resolver=resolve, transport=httpx.ASGITransport(app=app),
    )
    # The candidate endpoints read the active definition and the committed
    # runtime candidate rows. Whole scans are optional enrichment for this API.
    plan = ReportScanPlan.from_payload(archive["plan"])
    store.connection.executescript("""
        CREATE TABLE screeners_definitions (
            id INTEGER PRIMARY KEY, screener_id TEXT, name TEXT, status TEXT, enabled INTEGER,
            created_by TEXT, created_at TEXT, updated_at TEXT, active_revision_id INTEGER, deleted_at TEXT
        );
        CREATE TABLE screeners_definition_revisions (
            id INTEGER PRIMARY KEY, definition_id INTEGER, revision INTEGER, definition_json TEXT,
            compiled_plan_json TEXT, definition_hash TEXT, compiled_plan_hash TEXT
        );
        CREATE TABLE screeners_runs (id INTEGER PRIMARY KEY, run_id TEXT, definition_id INTEGER, revision_id INTEGER, mode TEXT, session_date TEXT);
        CREATE TABLE screeners_recommendation_events (
            id INTEGER PRIMARY KEY, session_run_id INTEGER, observation_key TEXT UNIQUE,
            symbol_key TEXT, status TEXT, input_json TEXT, output_json TEXT, created_at TEXT
        );
        CREATE TABLE screeners_run_stages (id INTEGER, run_id TEXT, stage_key TEXT);
        CREATE TABLE screeners_stage_symbol_results (
            id INTEGER PRIMARY KEY, stage_id INTEGER, symbol_key TEXT, status TEXT,
            input_json TEXT, output_json TEXT, created_at TEXT, reason_code TEXT, error_json TEXT
        );
        INSERT INTO screeners_run_stages VALUES (1, 'run', 'RESULTS');
    """)
    store.connection.execute("INSERT INTO screeners_runs VALUES (1, 'run', 1, 1, 'SESSION', ?)", (DAY.isoformat(),))
    store.connection.execute(
        "INSERT INTO screeners_definitions VALUES (1, ?, 'Source', 'ACTIVE', 1, 'test', ?, ?, 1, NULL)",
        (row["screener_id"], SESSION.session_open.isoformat(), SESSION.session_open.isoformat()),
    )
    store.connection.execute(
        "INSERT INTO screeners_definition_revisions VALUES (1, 1, 1, ?, '{}', ?, 'fixture-plan')",
        (json.dumps(archive["plan"]["definition"]), plan.definition_hash),
    )
    store.connection.execute(
        "INSERT INTO screeners_report_scan_days VALUES(?,?,?,?,?,?)",
        (plan.day_key, row["screener_id"], plan.definition_hash, DAY.isoformat(),
         plan.content_hash, json.dumps(archive["plan"])),
    )
    for number, scan in enumerate(archive["scans"]):
        store.connection.execute(
            "INSERT INTO screeners_report_scan_revisions VALUES(?,?,?,?,?,?,?,?,?)",
            (plan.day_key, scan["logicalScanId"], scan["revision"], scan["scheduledAt"],
             scan["availableAt"], scan["status"], scan["contentHash"], str(number), json.dumps(scan)),
        )
        candidates = scan["rows"] or [{"instrumentId": "conid:empty", "symbol": "EMPTY", "rank": 1,
                                       "eligible": False, "fields": {}, "contract": {}}]
        store.connection.executemany(
            """INSERT INTO screeners_stage_symbol_results
               (stage_id, symbol_key, status, input_json, output_json, created_at)
               VALUES (1, ?, ?, ?, ?, ?)""",
            [(entry["instrumentId"], "WATCHING" if entry["eligible"] else "FILTERED",
              json.dumps({"cycleId": scan["logicalScanId"], "cycleAt": scan["scheduledAt"],
                          "rank": entry["rank"], "summaryVisible": entry["eligible"]}),
              json.dumps({"symbol": entry["symbol"], "contract": entry["contract"], "fields": entry["fields"]}),
              scan["availableAt"]) for entry in candidates],
        )
    store.connection.commit()
    return coordinator, row, store, requests


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_update", [False, True])
async def test_real_archive_route_continuation_uses_frozen_input_and_single_result(auto_update):
    coordinator, row, store, requests = await route_consumer(selected=True)
    db = database()
    try:
        db.conn.execute("UPDATE report_combinations SET auto_update=?", (int(auto_update),))
        row["auto_update"] = int(auto_update)
        coordinator.jobs = db.repo
        initial = await coordinator.request_initial_history(
            "c", DAY, DAY, expected_revision=1, request_id="fresh-bounded-request",
        )
        repeated = await coordinator.request_initial_history(
            "c", DAY, DAY, expected_revision=1, request_id="fresh-bounded-request",
        )
        assert initial["jobs"] == repeated["jobs"]
        first = await db.repo.claim()
        await coordinator.run_claimed(first)  # immutable initial -> prepared continuation
        next_job = await db.repo.claim()
        assert next_job["job_id"] != first["job_id"]
        await coordinator.run_claimed(next_job)
        assert await db.repo.claim() is None
        day = db.one("report_combination_days")
        assert day["state"] == "COMPLETE" and day["trade_count"] == 3
        assert db.conn.execute("SELECT count(*) FROM report_combination_day_results").fetchone()[0] == 1
        assert db.one("report_combinations")["auto_update"] == int(auto_update)
        assert db.one("report_combinations")["history_start"] == DAY.isoformat()
        frozen = json.loads(next_job["input_json"])
        assert frozen["snapshotHash"] == row["snapshot_hash"]
        assert frozen["sessionDate"] == DAY.isoformat()
        assert all(query == {"sessionDate": DAY.isoformat(),
                             "definitionHash": json.loads(row["snapshot_json"])["definitionHash"]}
                   for _, query, _ in requests)
        assert len({request_id for _, _, request_id in requests}) == len(requests)
        assert all(re.fullmatch(r"[a-f0-9]{32}", request_id) for _, _, request_id in requests)
    finally:
        store.connection.close()
        db.conn.close()


@pytest.mark.asyncio
async def test_recommendations_alone_supply_a_complete_report_and_retry_safely():
    coordinator, row, store, _ = await route_consumer(selected=False)
    db = database()
    try:
        legacy = store.connection
        legacy.executescript("""
            DELETE FROM screeners_stage_symbol_results;
            DELETE FROM screeners_report_scan_revisions;
            DELETE FROM screeners_report_scan_days;
        """)
        repository = ScreenersRepository(store.session)
        lifecycle = ("WATCHING", "WATCHING", "COMPLETE_EMPTY", "WATCHING")
        for occurrence, status in enumerate(lifecycle):
            cycle_at = SESSION.session_open + timedelta(minutes=5 * occurrence)
            store.recorded_at = cycle_at + timedelta(seconds=1)
            visible = status == "WATCHING"
            observation = RecommendationObservation(
                "conid:1" if visible else "", status,
                {"cycleId": f"cycle-{occurrence}", "cycleAt": cycle_at.isoformat(), "rank": 1,
                 "summaryVisible": visible},
                {"symbol": "TEST", "contract": {"conId": 1, "secType": "STK"}} if visible else {},
            )
            await repository.append_recommendations("run", [observation])
            await repository.append_recommendations("run", [observation])
        assert legacy.execute("SELECT COUNT(*) FROM screeners_recommendation_events").fetchone()[0] == 4
        assert legacy.execute("SELECT COUNT(*) FROM screeners_stage_symbol_results").fetchone()[0] == 0
        coordinator.jobs = db.repo
        del coordinator._archived_dates
        assert await coordinator._archived_dates(row) == [DAY]
        await coordinator.request_initial_history(
            "c", DAY, DAY, expected_revision=1, request_id="new-recommendation-history-001",
        )
        await coordinator.run_claimed(await db.repo.claim())
        await coordinator.run_claimed(await db.repo.claim())
        assert db.one("report_combination_days")["trade_count"] == 1
        assert coordinator.engine.runs == 1
    finally:
        store.connection.close()
        db.conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("coverage_gap", [False, True])
async def test_real_archive_recovers_missing_runtime_trace_only_with_proven_coverage(coverage_gap):
    coordinator, row, store, _ = await route_consumer(selected=True)
    db = database()
    try:
        db.conn.execute("UPDATE report_combinations SET auto_update=1")
        coordinator.jobs = db.repo
        del coordinator._archived_dates
        await coordinator.schedule_once()
        job = await db.repo.claim()
        # The worker loses access to the same candidate rows that the planner saw.
        store.connection.execute("DELETE FROM screeners_stage_symbol_results")
        if coverage_gap:
            store.connection.execute("""
                DELETE FROM screeners_report_scan_revisions
                WHERE scheduled_at = (SELECT MIN(scheduled_at) FROM screeners_report_scan_revisions)
            """)
        store.connection.commit()
        assert await coordinator._archived_dates(row) == [DAY]
        await coordinator.run_claimed(job)
        if coverage_gap:
            day = db.one("report_combination_days")
            assert day["reason"] == "SCAN_COVERAGE_GAP" and day["net_pnl"] is None
            assert coordinator.engine.runs == 0
        else:
            next_job = await db.repo.claim()
            manifest = json.loads(next_job["input_json"])
            assert manifest["scanCoverage"]["archiveVersion"] == ARCHIVE_VERSION
            await coordinator.run_claimed(next_job)
            assert db.one("report_combination_days")["state"] == "COMPLETE"
            assert coordinator.engine.runs == 3
    finally:
        store.connection.close()
        db.conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected", [
    ("missing_plan", "REPORT_SCAN_ARCHIVE_UNAVAILABLE"),
    ("changed_definition", "REPORT_SCREENER_REVISION_CHANGED"),
    ("invalid_hash", "REPORT_SCAN_REQUEST_INVALID"),
])
async def test_actual_http_failure_is_persisted_and_correlated_without_zero(failure, expected, caplog):
    coordinator, row, store, requests = await route_consumer()
    db = database()
    try:
        coordinator.jobs = db.repo
        # Existing jobs still need durable diagnostics if evidence becomes
        # unavailable after successful admission.
        await coordinator.request_initial_history(
            "c", DAY, DAY, expected_revision=1, request_id="failed-input-request-001",
        )
        if failure == "missing_plan":
            store.connection.execute("DELETE FROM screeners_stage_symbol_results")
            store.connection.execute("DELETE FROM screeners_report_scan_revisions")
            store.connection.execute("DELETE FROM screeners_report_scan_days")
        elif failure == "changed_definition":
            store.connection.execute("UPDATE screeners_definition_revisions SET definition_hash=?", ("a" * 64,))
            store.connection.execute("UPDATE screeners_report_scan_days SET definition_hash=?", ("a" * 64,))
        else:
            snapshot = json.loads(row["snapshot_json"])
            snapshot["definitionHash"] = "invalid-frozen-hash"
            row["snapshot_json"] = json.dumps(snapshot)
        store.connection.commit()
        job = await db.repo.claim()
        before_input = job["input_json"]
        with caplog.at_level(logging.WARNING):
            await coordinator.run_claimed(job)
        persisted = db.one("report_combination_jobs")
        day = db.one("report_combination_days")
        assert persisted["reason"] == day["reason"] == expected
        assert persisted["state"] == day["state"] == ("WAITING_DATA" if failure == "invalid_hash" else "FAILED")
        if failure != "invalid_hash":
            assert persisted["next_retry_at"] is None
        assert persisted["input_json"] == before_input
        assert day["net_pnl"] is None and day["trade_count"] is None
        assert db.conn.execute("SELECT count(*) FROM report_combination_day_results").fetchone()[0] == 0
        assert coordinator.engine.runs == 0
        assert job["job_id"] in caplog.text and "session_date=2026-10-16" in caplog.text
        assert requests[-1][2] in caplog.text and "stage=http" in caplog.text
    finally:
        store.connection.close()
        db.conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,expected,safe_code", [
    (503, {"detail": {"code": "screeners_report_schema_unavailable", "sql": "PRIVATE"}},
     "REPORT_SCAN_SCHEMA_UNAVAILABLE", "screeners_report_schema_unavailable"),
    (503, {"detail": {"code": "screeners_report_archive_unavailable"}},
     "REPORT_SCREENERS_UNAVAILABLE", "screeners_report_archive_unavailable"),
    (401, {"detail": "Authorization Bearer PRIVATE"}, "REPORT_SCREENERS_ACCESS_DENIED", None),
    (403, {"detail": {"code": "PRIVATE"}}, "REPORT_SCREENERS_ACCESS_DENIED", None),
    (409, {"detail": {"code": ["PRIVATE"]}}, "REPORT_SCAN_ARCHIVE_CONFLICT", None),
    (404, {"detail": "Not Found"}, "REPORT_SCREENERS_UNAVAILABLE", None),
    (500, {"detail": {"code": "SECRET_PRIVATE", "stacktrace": "PRIVATE"}}, "REPORT_SCREENERS_UNAVAILABLE", None),
    (302, {"location": "https://PRIVATE"}, "REPORT_SCREENERS_UNAVAILABLE", None),
])
async def test_untrusted_http_errors_keep_only_fixed_evidence(status, body, expected, safe_code):
    coordinator, row, _ = await service()

    async def resolve():
        return "http://offline-screeners"

    coordinator.screeners = ScreenersServiceClient(
        base_url_resolver=resolve,
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body)),
    )
    with pytest.raises(ReportInputsUnavailable) as caught:
        await coordinator._read_archive(row, DAY)
    error = caught.value
    assert error.code == expected
    assert error.evidence.http_status == status and error.evidence.upstream_code == safe_code
    assert "PRIVATE" not in repr(error.evidence) and "PRIVATE" not in str(error)


class ReportRow(sqlite3.Row):
    def __getitem__(self, key):
        value = super().__getitem__(key)
        # MariaDB returns these DECIMAL columns as Decimal. Keep SQLite storage
        # as text to preserve the exact value while matching the production read.
        if key in ("net_pnl", "gross_pnl", "fees") and value is not None:
            return Decimal(value)
        return value


def reports_app(coordinator, row, db):
    db.conn.row_factory = ReportRow
    extras = {**row, "package_id": 1, "version_id": 1, "screener_name": "Frozen screener",
              "strategy_name": "Frozen strategy", "version_label": "v6"}
    existing = {column[1] for column in db.conn.execute("PRAGMA table_info(report_combinations)")}
    for key, value in extras.items():
        if key not in existing:
            db.conn.execute(f"ALTER TABLE report_combinations ADD COLUMN {key} TEXT")
            if value is not None:
                db.conn.execute(f"UPDATE report_combinations SET {key}=?", (str(value),))
    coordinator.jobs = db.repo
    app = FastAPI()
    app.include_router(reports_router)
    app.state.strategy_spec_repository = SimpleNamespace(session_factory=db.repo.session_factory)
    app.state.strategy_spec_service = None
    app.state.screeners_client = coordinator.screeners
    app.state.combination_refresh_service = coordinator
    return app


@pytest.mark.asyncio
async def test_schema_failure_survives_backfill_retry_and_actual_report_detail(caplog):
    coordinator, row, _ = await service()
    db = database()
    try:
        app = reports_app(coordinator, row, db)
        calls = []

        async def resolve():
            return "http://offline-screeners"

        def unavailable(request):
            calls.append(request)
            return httpx.Response(503, json={"detail": {
                "code": "screeners_report_schema_unavailable", "raw": "PRIVATE SQL statement"}})

        failing_client = ScreenersServiceClient(
            base_url_resolver=resolve, transport=httpx.MockTransport(unavailable),
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
            body = {"startDate": DAY.isoformat(), "endDate": DAY.isoformat(),
                    "expectedRevision": 1, "requestId": "original-bounded-request"}
            accepted = await client.post("/spec/reports/v2/combinations/c/backfill", json=body)
            assert accepted.status_code == 202
            identity = accepted.json()["jobs"][0]["jobId"]
            # Simulate a storage outage after a valid archive was admitted.
            coordinator.screeners = failing_client
            app.state.screeners_client = failing_client
            job = await db.repo.claim()
            assert job["job_id"] == identity
            with caplog.at_level(logging.WARNING):
                await coordinator.run_claimed(job)
            retry = await client.post("/spec/reports/v2/combinations/c/backfill", json=body)
            assert retry.status_code == 202 and retry.json()["jobs"][0]["jobId"] == identity
            assert retry.json()["jobs"][0]["reason"] == "REPORT_SCAN_SCHEMA_UNAVAILABLE"
            detail = await client.get("/spec/reports/v2/combinations/c")
            assert detail.status_code == 200
            report = detail.json()
            assert report["dataState"] == "WAITING_DATA"
            assert report["completeDays"] == 0 and report["targetDays"] == 1
            assert report["netRealizedPnl"] is None and report["autoUpdate"] is False
            assert report["days"][0]["reason"] == "REPORT_SCAN_SCHEMA_UNAVAILABLE"
            assert report["days"][0]["jobId"] == identity
        assert len(calls) == 1 and coordinator.engine.runs == 0
        assert calls[0].headers["x-request-id"] in caplog.text
        assert identity in caplog.text and "http_status=503" in caplog.text
        assert "PRIVATE" not in caplog.text
    finally:
        db.conn.close()


@pytest.mark.asyncio
async def test_discovery_transport_and_cancellation_are_distinct():
    coordinator, row, _ = await service()

    async def absent():
        return None

    coordinator.screeners = ScreenersServiceClient(base_url_resolver=absent)
    with pytest.raises(ReportInputsUnavailable) as missing:
        await coordinator._read_archive(row, DAY)
    assert missing.value.evidence.stage == "discovery"

    async def resolve():
        return "http://offline-screeners"

    def timeout(request):
        raise httpx.ReadTimeout("PRIVATE", request=request)

    coordinator.screeners = ScreenersServiceClient(
        base_url_resolver=resolve, transport=httpx.MockTransport(timeout),
    )
    with pytest.raises(ReportInputsUnavailable) as transport:
        await coordinator._read_archive(row, DAY)
    assert transport.value.evidence.stage == "transport"
    assert transport.value.evidence.error_type == "ReadTimeout"
    assert "PRIVATE" not in repr(transport.value.evidence)

    async def broken_resolver():
        raise ConnectionError("PRIVATE redis URL")

    coordinator.screeners = ScreenersServiceClient(base_url_resolver=broken_resolver)
    with pytest.raises(ReportInputsUnavailable) as resolver:
        await coordinator._read_archive(row, DAY)
    assert resolver.value.evidence.stage == "request"
    assert resolver.value.evidence.error_type == "ConnectionError"
    assert "PRIVATE" not in repr(resolver.value.evidence)

    async def cancelled():
        raise asyncio.CancelledError()

    coordinator.screeners = ScreenersServiceClient(base_url_resolver=cancelled)
    with pytest.raises(asyncio.CancelledError):
        await coordinator._read_archive(row, DAY)

@pytest.mark.asyncio
@pytest.mark.parametrize('missing_optional_scan', [False, True])
async def test_unified_calculate_discovers_real_archive_route_without_dates(missing_optional_scan):
    """HTTP → discovery → archive proof → atomic jobs → existing runner publication."""
    from types import MethodType
    from unittest.mock import AsyncMock
    from src.strategy_spec_service.combination_refresh import CombinationRefreshService
    coordinator,row,store,requests=await route_consumer(selected=True)
    db=database()
    try:
        db.conn.execute('CREATE TABLE report_combination_calculations(combo_id TEXT,request_id TEXT,result_json TEXT,PRIMARY KEY(combo_id,request_id))')
        app = reports_app(coordinator, row, db)
        coordinator._archived_dates=MethodType(CombinationRefreshService._archived_dates,coordinator)
        async def current(*args):
            return {**row,**db.one('report_combinations')}
        coordinator.repo.fetch_one=AsyncMock(side_effect=current)
        if missing_optional_scan:
            store.connection.execute('DELETE FROM screeners_report_scan_revisions WHERE scheduled_at=(SELECT MIN(scheduled_at) FROM screeners_report_scan_revisions)')
            store.connection.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://reports') as client:
            response=await client.post('/spec/reports/v2/combinations/c/calculate',json={'expectedRevision':1,'requestId':'unified-http-intent-001'})
            assert response.status_code == 202, response.text
            result=response.json()
            assert any(path.endswith('/report-candidate-days') for path,_,_ in requests)
            assert result['eligibleDays']==1 and not result['skipped']
            first=await db.repo.claim();await coordinator.run_claimed(first)
            prepared=await db.repo.claim();await coordinator.run_claimed(prepared)
            assert db.one('report_combination_days')['state']=='COMPLETE'
            retry=await client.post('/spec/reports/v2/combinations/c/calculate',json={
                'expectedRevision':db.one('report_combinations')['revision'],'requestId':'unified-http-intent-002'})
            assert retry.status_code==202
            assert retry.json()['jobs'][0]['jobId']==prepared['job_id']
            assert db.conn.execute('SELECT COUNT(*) FROM report_combination_jobs').fetchone()[0]==2
            assert db.conn.execute('SELECT COUNT(*) FROM report_combination_day_results').fetchone()[0]==1
    finally:
        store.connection.close();db.conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, 502])
async def test_archive_outage_preserves_original_job_and_publishes_once_on_recovery(status):
    coordinator, _, archive = await service(selected=True)
    db = database()
    db.conn.execute("UPDATE report_combinations SET auto_update=1 WHERE combo_id='c'")
    coordinator.jobs = db.repo
    requests = []
    ready = False

    async def resolve():
        return "http://offline-screeners"

    def upstream(request):
        requests.append(request.headers["x-request-id"])
        if ready:
            return httpx.Response(200, json=archive)
        if status is None:
            raise httpx.ConnectError("offline connection refused", request=request)
        return httpx.Response(status)

    coordinator.screeners = ScreenersServiceClient(
        base_url_resolver=resolve, transport=httpx.MockTransport(upstream),
    )
    try:
        await coordinator.schedule_once()
        job = await db.repo.claim()
        await coordinator.run_claimed(job)
        assert db.one("report_combination_jobs")["reason"] == "REPORT_SCREENERS_UNAVAILABLE"
        assert db.one("report_combination_jobs")["next_retry_at"] is not None

        ready = True
        prior_requests = len(requests)
        await coordinator.schedule_once()
        assert len(requests) == prior_requests
        assert await db.repo.claim() is None

        await db.repo.resume_waiting_inputs()
        retry = await db.repo.claim()
        assert retry["job_id"] == job["job_id"]
        await coordinator.run_claimed(retry)
        prepared = await db.repo.claim()
        assert prepared["job_id"] != retry["job_id"]
        await coordinator.run_claimed(prepared)

        assert await db.repo.claim() is None
        assert db.one("report_combination_days")["state"] == "COMPLETE"
        assert db.conn.execute("SELECT count(*) FROM report_combination_day_results").fetchone()[0] == 1
        assert len(set(requests)) == len(requests)
    finally:
        db.conn.close()
