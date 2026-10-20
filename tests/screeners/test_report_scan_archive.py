from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from algo_trader_broker_sdk.dto import ScreenerSnapshot, ScreenerSymbolRow
from ati_shared_sdk.common.screener_report_replay import ScanEvidenceError, ScanRow, archive_scan_revision
from src.screeners.compiler import ScreenerDefinition
from src.screeners.report_archive import (
    ReportScanCycle, ReportScanPlan, archive_response, canonical_json, payload_hash,
    scan_from_payload, scan_to_payload,
)
from src.screeners.repository import ScreenersRepository
from src.screeners.routes.report_scans import router
from src.screeners.runtime_coordinator import RuntimeCoordinator, _DiscoveryMessage
from src.screeners.service import ScreenersService
from .test_compiler import _definition
from .test_runtime_coordinator import FakeRuntimeBroker, MemoryRuntimeRepository, _plan, _settings

UTC = timezone.utc
DAY = date(2026, 8, 11)
START = datetime(2026, 8, 11, 8, tzinfo=UTC)


def frozen_plan(day=DAY):
    definition = ScreenerDefinition.model_validate(_definition()).model_dump(mode="json")
    return ReportScanPlan.freeze(definition, definition_hash=payload_hash(definition), session_date=day)


def scan(plan, *, slot=START, available=None, rows=(), complete=True, failed=None,
         expected=None, observed=None, source=None, validity=None):
    observed = observed or slot
    source = source or observed
    return archive_scan_revision(
        screener_id=plan.screener_id, definition_hash=plan.definition_hash,
        logical_scan_id=plan.logical_scan_id(slot), revision=1, scheduled_at=slot,
        observed_at=observed, available_at=available or observed,
        source_snapshot_id="provider-snapshot-one", source_observed_at=source,
        source_valid_until=validity or source + timedelta(seconds=300),
        expected_row_count=len(rows) if expected is None else expected,
        rows=rows, complete_replace=complete, failure_code=failed,
    )


def row(symbol="AAA", rank=1, eligible=True):
    return ScanRow.from_values(instrument_id="conid:"+symbol, symbol=symbol, rank=rank,
                               eligible=eligible, fields={"nested": {"value": 1}},
                               contract={"symbol": symbol})


class SqliteArchiveStore:
    """Offline transactional SQL adapter; no MariaDB or network connection.

    Only dialect spelling (INSERT IGNORE and FOR UPDATE) is translated. The
    production repository executes its actual SQL and serialization logic.
    """
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.lock = asyncio.Lock()
        self.statements = []
        self.fail_scan_insert = False
        self.connection.executescript('''
            PRAGMA foreign_keys = ON;
            CREATE TABLE screeners_report_scan_days (
                day_key TEXT PRIMARY KEY, screener_id TEXT NOT NULL,
                definition_hash TEXT NOT NULL, session_date TEXT NOT NULL,
                plan_hash TEXT NOT NULL, plan_json TEXT NOT NULL CHECK(json_valid(plan_json)),
                UNIQUE(screener_id, definition_hash, session_date));
            CREATE TABLE screeners_report_scan_revisions (
                day_key TEXT NOT NULL REFERENCES screeners_report_scan_days(day_key) ON DELETE RESTRICT,
                logical_scan_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision > 0),
                scheduled_at TEXT NOT NULL, available_at TEXT NOT NULL, status TEXT NOT NULL,
                content_hash TEXT NOT NULL, event_hash TEXT NOT NULL,
                scan_json TEXT NOT NULL CHECK(json_valid(scan_json)),
                PRIMARY KEY(day_key, logical_scan_id, revision),
                UNIQUE(day_key, scheduled_at, revision), UNIQUE(day_key, logical_scan_id, event_hash));
        ''')

    def session(self):
        store = self

        class Session:
            async def __aenter__(self):
                await store.lock.acquire()
                store.connection.execute("BEGIN")
                return self

            async def __aexit__(self, kind, *_):
                try:
                    if kind is None:
                        store.connection.commit()
                    else:
                        store.connection.rollback()
                finally:
                    store.lock.release()

            async def execute(self, sql, parameters=()):
                store.statements.append(sql)
                if store.fail_scan_insert and "INSERT INTO screeners_report_scan_revisions" in sql:
                    raise RuntimeError("offline injected insert failure")
                query = sql.replace("INSERT IGNORE", "INSERT OR IGNORE").replace("FOR UPDATE", "")
                parameters = tuple(value.isoformat() if isinstance(value, (date, datetime)) else value
                                   for value in parameters)
                result = store.connection.execute(query, parameters)
                values = [dict(value) for value in result.fetchall()] if result.description else []
                return SimpleNamespace(mappings=lambda: SimpleNamespace(
                    all=lambda: values, first=lambda: values[0] if values else None))

            async def commit(self):
                store.connection.commit()

        return Session()


@pytest.fixture
def archive_repo():
    store = SqliteArchiveStore()
    yield ScreenersRepository(store.session), store
    store.connection.close()


def test_frozen_plan_uses_real_timezone_dst_and_strict_definition_hash():
    summer = frozen_plan()
    winter = frozen_plan(date(2026, 11, 2))
    assert summer.schedule.scan_start.hour == 8
    assert winter.schedule.scan_start.hour == 9
    assert summer.to_payload()["sourceValidityPolicy"] == "scan-cadence.v1"
    assert ReportScanPlan.from_payload(summer.to_payload()) == summer
    bad = summer.to_payload()
    bad["definition"]["runtime"]["scanIntervalSeconds"] = 600
    with pytest.raises(ScanEvidenceError, match="SCAN_DEFINITION_MISMATCH"):
        ReportScanPlan.from_payload(bad)


@pytest.mark.asyncio
async def test_append_only_whole_revision_retry_restart_and_concurrent_writers(archive_repo):
    repo, store = archive_repo
    plan = frozen_plan()
    await repo.save_report_scan_plan(plan)
    await repo.save_report_scan_plan(plan)
    initial = scan(plan, rows=(row(eligible=None),))
    saved = await repo.append_report_scan_revision(plan, initial)
    assert saved.status == "PARTIAL"
    assert await repo.append_report_scan_revision(plan, initial) == saved
    restart = ScreenersRepository(store.session)
    complete = replace(initial, rows=(row(),), status="COMPLETE", reason=None,
                       available_at=START+timedelta(seconds=30))
    results = await asyncio.gather(*[restart.append_report_scan_revision(plan, complete) for _ in range(4)])
    assert {result.revision for result in results} == {2}
    response = await restart.report_scan_archive(plan.screener_id, definition_hash=plan.definition_hash,
                                                session_date=DAY)
    assert [entry["revision"] for entry in response["scans"]] == [1, 2]
    assert scan_from_payload(response["scans"][0]) == saved
    assert response["coverage"]["archivedSlots"] == 1
    assert response["coverage"]["expectedSlots"] == 144
    assert len(response["coverage"]["missingSlots"]) == 143
    assert not any(statement.lstrip().startswith(("UPDATE", "DELETE")) for statement in store.statements)
    assert len({entry["logicalScanId"] for entry in response["scans"]}) == 1


@pytest.mark.asyncio
async def test_immutability_conflicts_reject_plan_tamper_and_backdated_enrichment(archive_repo):
    repo, store = archive_repo
    plan = frozen_plan()
    await repo.save_report_scan_plan(plan)
    initial = scan(plan, rows=(row(),))
    await repo.append_report_scan_revision(plan, initial)
    with pytest.raises(ScanEvidenceError, match="SCAN_REVISION_CLOCK_INVALID"):
        await repo.append_report_scan_revision(plan, replace(initial, rows=(row("BBB"),)))
    with pytest.raises(ScanEvidenceError, match="SCAN_LOGICAL_ID_CONFLICT"):
        await repo.append_report_scan_revision(plan, replace(initial, logical_scan_id="invented"))
    with pytest.raises(ScanEvidenceError, match="SCAN_SOURCE_POLICY_VIOLATION"):
        await repo.append_report_scan_revision(plan, replace(initial, source_valid_until=START+timedelta(days=1)))
    store.connection.execute("UPDATE screeners_report_scan_days SET plan_hash = 'tampered'")
    store.connection.commit()
    with pytest.raises(ScanEvidenceError, match="SCAN_PLAN_IMMUTABILITY_CONFLICT"):
        await repo.save_report_scan_plan(plan)


@pytest.mark.asyncio
async def test_one_atomic_insert_failure_cannot_leave_partial_rows_or_complete_empty(archive_repo):
    repo, store = archive_repo
    plan = frozen_plan()
    await repo.save_report_scan_plan(plan)
    store.fail_scan_insert = True
    with pytest.raises(RuntimeError, match="injected insert failure"):
        await repo.append_report_scan_revision(plan, scan(plan, rows=(row(), row("BBB", 2))))
    response = await repo.report_scan_archive(plan.screener_id, definition_hash=plan.definition_hash,
                                              session_date=DAY)
    assert response["scans"] == []
    assert response["coverage"]["archivedSlots"] == 0
    assert len(response["coverage"]["missingSlots"]) == 144


def test_sealed_cycle_preserves_full_rows_and_detaches_live_field_mutation():
    plan = frozen_plan()
    cycle = ReportScanCycle(plan, START, START, "source", START, START+timedelta(minutes=5),
        ({"symbolKey": "conid:AAA", "symbol": "AAA", "contract": {"conId": 1}},), True)
    fields = {"nested": {"value": 1}}
    first = cycle.seal(START)
    assert first.status == "PARTIAL"
    cycle.update(symbol_key="conid:AAA", status="WATCHING", fields=fields)
    second = cycle.seal(START+timedelta(seconds=1))
    fields["nested"]["value"] = 999
    assert second.status == "COMPLETE"
    assert json.loads(second.rows[0].fields_json)["nested"]["value"] == 1
    assert first.rows[0].eligible is None
    assert first.available_at < second.available_at
    assert cycle.seal(START+timedelta(seconds=2), failure_code="ERROR").status == "FAILED"


def test_explicit_empty_partial_unknown_and_stale_are_distinct():
    plan = frozen_plan()
    cycle = ReportScanCycle(plan, START, START, "source", START,
                           START+timedelta(minutes=5), (), True)
    assert cycle.seal(START).status == "COMPLETE_EMPTY"
    cycle.complete_replace = False
    assert cycle.seal(START).status == "PARTIAL"
    cycle.complete_replace = True
    cycle.source_valid_until = None
    assert cycle.seal(START).reason == "SCAN_SOURCE_VALIDITY_UNPROVEN"
    cycle.source_valid_until = START
    cycle.observed_at = START+timedelta(seconds=1)
    assert cycle.seal(cycle.observed_at).reason == "SCAN_SOURCE_STALE"


@pytest.mark.asyncio
async def test_http_returns_frozen_evidence_missing_is_404_and_corruption_is_409(archive_repo):
    repo, store = archive_repo
    service = ScreenersService(settings=_settings(), repository=repo, redis_client=None,
                              broker_runner_resolver=None, strategy_spec_resolver=None)
    app = FastAPI()
    app.state.screeners_service = service
    app.include_router(router)
    plan = frozen_plan()
    url = f"/screeners/definitions/{plan.screener_id}/report-scans"
    query = {"sessionDate": DAY.isoformat(), "definitionHash": plan.definition_hash}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        missing = await client.get(url, params=query)
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "screener_report_scan_plan_missing"
        assert (await client.get(url, params={**query, "definitionHash": "latest"})).status_code == 422
        await repo.save_report_scan_plan(plan)
        await repo.append_report_scan_revision(plan, scan(plan))
        response = await client.get(url, params=query)
        assert response.status_code == 200
        data = response.json()
        assert data["plan"]["coveredUntil"] == "2026-08-11T20:00:00+00:00"
        assert data["scans"][0]["status"] == "COMPLETE_EMPTY"
        assert len(data["coverage"]["missingSlots"]) == 143
        store.connection.execute("UPDATE screeners_report_scan_revisions SET content_hash = 'bad'")
        store.connection.commit()
        assert (await client.get(url, params=query)).status_code == 409


class RuntimeArchiveRepository(MemoryRuntimeRepository, ScreenersRepository):
    def __init__(self, store):
        MemoryRuntimeRepository.__init__(self)
        ScreenersRepository.__init__(self, store.session)


class AdvancingClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        self.now += timedelta(microseconds=1)
        return self.now


async def wait_for(predicate):
    for _ in range(200):
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.01)
    pytest.fail("offline runtime condition did not complete")


@pytest.mark.asyncio
async def test_real_runtime_archives_initial_pending_late_enrichment_and_stale_cache():
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)
    gate = asyncio.Event()

    class DelayedBroker(FakeRuntimeBroker):
        async def market_snapshot(self, *args, **kwargs):
            await gate.wait()
            return await super().market_snapshot(*args, **kwargs)

    broker = DelayedBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    definition.detector = None
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    clock = AdvancingClock(datetime(2026, 8, 11, 14, 0, 2, tzinfo=UTC))
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo, broker_runner=broker,
                                     redis=None, clock=clock)

    async def archive():
        try:
            return (await repo.report_scan_archive(definition.id, definition_hash=physical.definitionHash,
                                                   session_date=DAY))["scans"]
        except ValueError:
            return []

    async def pending():
        return next((item for item in await archive() if item["status"] == "PARTIAL"), None)

    async def complete():
        return next((item for item in await archive() if item["status"] == "COMPLETE"), None)

    async def stale():
        return next((item for item in await archive() if item["reason"] == "SCAN_SOURCE_STALE"), None)

    await coordinator.start(definition=definition, plan=physical)
    try:
        original = await wait_for(pending)
        assert original["expectedRowCount"] == 1
        assert original["rows"][0]["eligible"] is None
        clock.now += timedelta(seconds=20)
        gate.set()
        enriched = await wait_for(complete)
        assert enriched["logicalScanId"] == original["logicalScanId"]
        assert enriched["revision"] > original["revision"]
        assert enriched["availableAt"] > original["availableAt"]
        assert enriched["observedAt"] == original["observedAt"]
        assert enriched["sourceObservedAt"] == "2026-08-11T14:00:00+00:00"
        assert enriched["sourceValidUntil"] == "2026-08-11T14:05:00+00:00"
        assert (await archive())[0] == original
        clock.now += timedelta(minutes=10)
        cached = await wait_for(stale)
        assert cached["logicalScanId"] != original["logicalScanId"]
        assert cached["sourceSnapshotId"] == original["sourceSnapshotId"]
        assert cached["sourceObservedAt"] == original["sourceObservedAt"]
        assert cached["sourceValidUntil"] == original["sourceValidUntil"]
        assert cached["status"] == "PARTIAL"
        assert broker.discovery_calls == {"TOP_PERC_GAIN": 1}
        assert repo.state == "RUNNING"
        all_scans = await archive()
        assert all(item["scheduledAt"].endswith("00:00") for item in all_scans)
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()


@pytest.mark.asyncio
async def test_runtime_empty_replace_and_discovery_error_are_explicit_and_no_broker_work_added():
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)

    class EmptyBroker(FakeRuntimeBroker):
        async def stream_discovery(self, request):
            self.discovery_calls[request.source_key] = 1
            async def stream():
                yield ScreenerSnapshot(source_key=request.source_key, rows=(),
                    received_at=datetime(2026, 8, 11, 14, tzinfo=UTC))
                await asyncio.Event().wait()
            return stream()

    broker = EmptyBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    clock = AdvancingClock(datetime(2026, 8, 11, 14, 0, 2, tzinfo=UTC))
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo, broker_runner=broker,
                                     redis=None, clock=clock)
    async def first_scan():
        try:
            result = await repo.report_scan_archive(definition.id, definition_hash=physical.definitionHash,
                                                     session_date=DAY)
            return result["scans"]
        except ValueError:
            return []
    await coordinator.start(definition=definition, plan=physical)
    try:
        result = await wait_for(first_scan)
        assert result[0]["status"] == "COMPLETE_EMPTY"
        assert result[0]["expectedRowCount"] == 0
        assert broker.snapshot_requests == []
        await coordinator._workers[definition.id]._handle_discovery_message(
            _DiscoveryMessage(kind="error", source_id="gainers", error=RuntimeError("offline failure")))
        result = await first_scan()
        assert result[-1]["status"] == "FAILED"
        assert result[-1]["reason"] == "SCAN_DISCOVERY_FAILED"
        assert result[0]["status"] == "COMPLETE_EMPTY"
        assert result[-1]["logicalScanId"] == result[0]["logicalScanId"]
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()


@pytest.mark.asyncio
async def test_late_old_cycle_cannot_supersede_new_membership_in_same_slot(archive_repo):
    repo, _store = archive_repo
    plan = frozen_plan()
    await repo.save_report_scan_plan(plan)
    first = scan(plan, rows=(row(eligible=None),))
    await repo.append_report_scan_revision(plan, first)
    replacement = scan(plan, rows=(row("BBB"),), observed=START+timedelta(seconds=2))
    newer = await repo.append_report_scan_revision(plan, replacement)
    late = replace(first, rows=(row(),), status="COMPLETE", reason=None,
                   available_at=START+timedelta(seconds=5))
    with pytest.raises(ScanEvidenceError, match="SCAN_OBSERVATION_SUPERSEDED"):
        await repo.append_report_scan_revision(plan, late)
    response = await repo.report_scan_archive(plan.screener_id, definition_hash=plan.definition_hash,
                                               session_date=DAY)
    assert scan_from_payload(response["scans"][-1]) == newer


@pytest.mark.asyncio
async def test_runtime_secondary_sort_archives_unique_full_ranks_beyond_visible_limit():
    from .test_runtime_coordinator import SecondarySortRuntimeBroker
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)
    payload = _definition()
    payload["discoverySources"][0]["maxRows"] = 3
    payload["fields"] = [{"key": "price"}, {"key": "volume"}]
    payload["customFields"] = []
    payload["detector"] = None
    payload["filters"] = [{"fieldKey": "volume", "operator": "LTE", "value": 500}]
    payload["secondarySort"] = {"fieldKey": "volume", "direction": "DESC"}
    payload["runtime"]["resultLimit"] = 1
    definition = ScreenerDefinition.model_validate(payload)
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo,
                                     broker_runner=SecondarySortRuntimeBroker(), redis=None,
                                     clock=AdvancingClock(datetime(2026, 8, 11, 14, 0, 2, tzinfo=UTC)))
    async def completed():
        try:
            result = await repo.report_scan_archive(definition.id, definition_hash=physical.definitionHash,
                                                     session_date=DAY)
            return next((item for item in result["scans"] if item["status"] == "COMPLETE"), None)
        except ValueError:
            return None
    await coordinator.start(definition=definition, plan=physical)
    try:
        result = await wait_for(completed)
        assert result["expectedRowCount"] == 3
        assert [item["symbol"] for item in result["rows"]] == ["TEST2", "TEST3", "TEST1"]
        assert [item["rank"] for item in result["rows"]] == [1, 2, 3]
        assert [item["eligible"] for item in result["rows"]] == [False, True, True]
        assert len(coordinator._workers[definition.id].last_cycle_result["symbols"]) == 1
        assert coordinator._workers[definition.id].report_archive_error_count == 0
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()


@pytest.mark.asyncio
async def test_runtime_restart_same_slot_preserves_plan_membership_and_revision_history():
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)
    definition = ScreenerDefinition.model_validate(_definition())
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    clock = AdvancingClock(datetime(2026, 8, 11, 14, 0, 2, tzinfo=UTC))

    class EmptyBroker(FakeRuntimeBroker):
        async def stream_discovery(self, request):
            async def stream():
                yield ScreenerSnapshot(source_key=request.source_key, rows=(),
                    received_at=datetime(2026, 8, 11, 14, tzinfo=UTC))
                await asyncio.Event().wait()
            return stream()

    async def archive():
        try:
            return await repo.report_scan_archive(definition.id, definition_hash=physical.definitionHash,
                                                   session_date=DAY)
        except ValueError:
            return {}
    previous = None
    for index in range(2):
        coordinator = RuntimeCoordinator(settings=_settings(), repository=repo, broker_runner=EmptyBroker(),
                                         redis=None, clock=clock)
        async def wait_new():
            result = await archive()
            return result if len(result.get("scans", [])) == index+1 else None
        await coordinator.start(definition=definition, plan=physical)
        try:
            current = await wait_for(wait_new)
            if previous is not None:
                assert current["plan"] == previous["plan"]
                assert current["scans"][0] == previous["scans"][0]
                assert current["scans"][-1]["revision"] == 2
                assert len({item["logicalScanId"] for item in current["scans"]}) == 1
                assert current["coverage"]["archivedSlots"] == 1
            previous = current
        finally:
            await coordinator.stop(definition.id)
            await coordinator.close()
        clock.now += timedelta(seconds=10)
    store.connection.close()


@pytest.mark.asyncio
async def test_archive_database_failure_does_not_disable_live_runtime():
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)
    store.fail_scan_insert = True
    definition = ScreenerDefinition.model_validate(_definition())
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo, broker_runner=FakeRuntimeBroker(),
                                     redis=None, clock=AdvancingClock(datetime(2026, 8, 11, 14, 0, 2, tzinfo=UTC)))
    await coordinator.start(definition=definition, plan=physical)
    try:
        await asyncio.wait_for(repo.event_created.wait(), timeout=2)
        assert repo.state == "RUNNING"
        assert repo.candidates["conid:101"]["lifecycle"] == "WATCHING"
        assert coordinator._workers[definition.id].report_archive_error_count > 0
        result = await repo.report_scan_archive(definition.id, definition_hash=physical.definitionHash,
                                                 session_date=DAY)
        assert result["scans"] == []
        assert result["coverage"]["archivedSlots"] == 0
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()


def test_missing_secondary_value_cannot_be_a_complete_scan_and_late_values_rerank():
    definition = _definition()
    definition["secondarySort"] = {"fieldKey": "volume", "direction": "DESC"}
    payload = ScreenerDefinition.model_validate(definition).model_dump(mode="json")
    plan = ReportScanPlan.freeze(payload, definition_hash=payload_hash(payload), session_date=DAY)
    cycle = ReportScanCycle(plan, START, START, "source", START, START+timedelta(minutes=5),
        ({"symbolKey": "one", "symbol": "ONE", "contract": {"conId": 1}},
         {"symbolKey": "two", "symbol": "TWO", "contract": {"conId": 2}}), True)
    cycle.update(symbol_key="one", status="WATCHING", fields={"volume": 10})
    cycle.update(symbol_key="two", status="WATCHING", fields={})
    assert cycle.seal(START).reason == "SCAN_SECONDARY_SORT_UNPROVEN"
    cycle.update(symbol_key="two", status="WATCHING", fields={"volume": 20})
    completed = cycle.seal(START+timedelta(seconds=1))
    assert completed.status == "COMPLETE"
    assert [item.symbol for item in completed.rows] == ["TWO", "ONE"]
    cycle.order = ("two", "one")
    cycle.update(symbol_key="one", status="WATCHING", fields={"volume": 30})
    assert [item.symbol for item in cycle.seal(START+timedelta(seconds=2)).rows] == ["ONE", "TWO"]
    assert [item.symbol for item in completed.rows] == ["TWO", "ONE"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind", ["naive", "future"])
async def test_unreliable_provider_clock_is_partial_or_a_gap_never_complete(source_kind):
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)
    source_time = datetime(2026, 8, 11, 14)
    if source_kind == "future":
        source_time = source_time.replace(tzinfo=UTC) + timedelta(minutes=1)

    class UnreliableClockBroker(FakeRuntimeBroker):
        async def stream_discovery(self, request):
            async def stream():
                yield ScreenerSnapshot(source_key=request.source_key, rows=(), received_at=source_time)
                await asyncio.Event().wait()
            return stream()

    definition = ScreenerDefinition.model_validate(_definition())
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo,
        broker_runner=UnreliableClockBroker(), redis=None,
        clock=AdvancingClock(datetime(2026, 8, 11, 14, 0, 2, tzinfo=UTC)))
    async def handled():
        worker = coordinator._workers.get(definition.id)
        return worker if worker and worker.last_cycle_result is not None else None
    await coordinator.start(definition=definition, plan=physical)
    try:
        worker = await wait_for(handled)
        result = await repo.report_scan_archive(definition.id, definition_hash=physical.definitionHash,
                                                 session_date=DAY)
        assert not any(item["status"] in {"COMPLETE", "COMPLETE_EMPTY"} for item in result["scans"])
        if source_kind == "naive":
            assert result["scans"][0]["reason"] == "SCAN_SOURCE_TIMESTAMP_UNPROVEN"
            assert result["scans"][0]["sourceValidUntil"] is None
        else:
            assert result["scans"] == []
            assert result["coverage"]["archivedSlots"] == 0
            assert worker.report_archive_error_count > 0
        assert repo.state == "RUNNING"
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()


@pytest.mark.parametrize("native", [False, True])
def test_instrument_spec_requires_exact_contract_and_preserves_broker_tick(native):
    from src.screeners.report_archive import report_instrument_spec
    matched = {"contract": {"conId": 101, "symbol": "AAA", "secType": "STK",
                            "currency": "USD", "primaryExchange": "NASDAQ"}, "minTick": 0.005}
    unrelated = {"contract": {"conId": 999, "symbol": "WRONG", "secType": "STK"}, "minTick": 0.01}
    details = [unrelated, matched]
    if native:
        details = [SimpleNamespace(**{**item, "contract": SimpleNamespace(**item["contract"])}) for item in details]
    result = report_instrument_spec(details, contract={"conId": 101}, observed_at=START)
    assert result == {"instrumentId": "conid:101", "conId": 101, "symbol": "AAA", "secType": "STK",
                      "currency": "USD", "primaryExchange": "NASDAQ", "tickSize": 0.005, "pointValue": 1,
                      "source": "broker-contract-details", "observedAt": START.isoformat()}
    assert matched["minTick"] == 0.005


@pytest.mark.parametrize("tick", [None, 0, -0.01, float("nan"), float("inf"), True, "0.01"])
def test_missing_or_invalid_broker_tick_is_never_guessed(tick):
    from src.screeners.report_archive import report_instrument_spec
    detail = {"contract": {"conId": 101, "secType": "STK"}, "minTick": tick}
    assert report_instrument_spec([detail], contract={"conId": 101}, observed_at=START) is None


def test_instrument_spec_never_uses_unmatched_conid_or_guesses_futures_multiplier():
    from src.screeners.report_archive import report_instrument_spec
    detail = {"contract": {"conId": 102, "secType": "FUT"}, "minTick": 0.25}
    assert report_instrument_spec([detail], contract={"conId": 101}, observed_at=START) is None
    assert report_instrument_spec([detail], contract={}, observed_at=START) is None
    assert report_instrument_spec([detail], contract={"conId": True}, observed_at=START) is None
    matched = report_instrument_spec([detail], contract={"conId": 102}, observed_at=START)
    assert matched["pointValue"] is None
    assert matched["tickSize"] == 0.25
    assert matched["symbol"] is None
    assert matched["currency"] is None
    assert matched["primaryExchange"] is None
    conflicting = {**detail, "minTick": 0.5}
    assert report_instrument_spec([detail, conflicting], contract={"conId": 102}, observed_at=START) is None


@pytest.mark.asyncio
async def test_existing_enrichment_request_supplies_archive_spec_without_changing_live_contract_or_fields():
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)
    class InstrumentBroker(FakeRuntimeBroker):
        async def contract_details(self, contract):
            self.contract_details_requests += 1
            return [
                {"contract": {"conId": 999, "symbol": "WRONG", "secType": "STK"}, "minTick": 0.01},
                {"contract": {"conId": 101, "symbol": "TEST", "secType": "STK", "currency": "USD",
                              "primaryExchange": "NASDAQ"}, "minTick": 0.005,
                 "industry": "Technology", "category": "Computers", "subcategory": "Software"},
            ]
    broker = InstrumentBroker()
    definition = ScreenerDefinition.model_validate(_definition())
    definition.detector = None
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo, broker_runner=broker,
        redis=None, clock=AdvancingClock(datetime(2026, 8, 11, 14, 0, 2, tzinfo=UTC)))
    async def completed():
        try:
            result = await repo.report_scan_archive(definition.id, definition_hash=physical.definitionHash,
                                                     session_date=DAY)
            return next((item for item in result["scans"] if item["status"] == "COMPLETE"), None)
        except ValueError:
            return None
    await coordinator.start(definition=definition, plan=physical)
    try:
        result = await wait_for(completed)
        instrument = result["rows"][0]["fields"]["reportInstrumentSpec"]
        assert instrument["instrumentId"] == "conid:101"
        assert instrument["tickSize"] == 0.005
        assert instrument["pointValue"] == 1
        assert instrument["source"] == "broker-contract-details"
        assert instrument["observedAt"] <= result["availableAt"]
        candidate = coordinator._workers[definition.id].membership.candidates["conid:101"]
        assert "reportInstrumentSpec" not in candidate.fields
        assert "tickSize" not in candidate.contract
        assert candidate.fields["sector"] == "Technology"
        assert broker.contract_details_requests == 1
        assert broker.discovery_calls == {"TOP_PERC_GAIN": 1}
        assert result["rows"][0]["contract"] == candidate.contract
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()

@pytest.mark.asyncio
async def test_discovery_paginates_exact_frozen_definition_without_claiming_completeness(archive_repo):
    repo,store=archive_repo
    first=frozen_plan()
    second=frozen_plan(DAY+timedelta(days=1))
    await repo.save_report_scan_plan(first)
    await repo.save_report_scan_plan(second)
    page=await repo.report_scan_days(first.screener_id,definition_hash=first.definition_hash,limit=1)
    assert page['sessionDates']==[DAY.isoformat()] and page['nextCursor']==DAY.isoformat()
    next_page=await repo.report_scan_days(first.screener_id,definition_hash=first.definition_hash,
                                        after=DAY,limit=1)
    assert next_page['sessionDates']==[(DAY+timedelta(days=1)).isoformat()]
    assert next_page['nextCursor'] is None
    empty=await repo.report_scan_days(first.screener_id,definition_hash='0'*64)
    assert not empty['sessionDates'] and empty['nextCursor'] is None
    assert not store.connection.execute('SELECT * FROM screeners_report_scan_revisions').fetchall()
