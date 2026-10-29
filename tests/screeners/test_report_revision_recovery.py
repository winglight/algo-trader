"""Retry actual frozen observations, never reconstruct historical membership."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest

from algo_trader_broker_sdk.dto import ScreenerSnapshot
from src.screeners.report_archive import scan_event_hash
from src.screeners.runtime_coordinator import RuntimeCoordinator
from tests.screeners.test_report_archive_plan_recovery import Clock, OPEN, definition_and_plan
from tests.screeners.test_report_scan_archive import DAY, RuntimeArchiveRepository, SqliteArchiveStore, wait_for
from tests.screeners.test_runtime_coordinator import FakeRuntimeBroker, _settings


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain_commit", [False, True])
async def test_finished_empty_scan_recovers_at_retry_deadline_without_another_observation(uncertain_commit):
    store = SqliteArchiveStore()

    class TransientRepository(RuntimeArchiveRepository):
        def __init__(self):
            super().__init__(store)
            self.attempts = []

        async def append_report_scan_revision(self, plan, scan):
            self.attempts.append((plan, scan))
            if len(self.attempts) == 1:
                if uncertain_commit:
                    await super().append_report_scan_revision(plan, scan)
                raise ConnectionError("offline injected transient write failure")
            return await super().append_report_scan_revision(plan, scan)

    class EmptyBroker(FakeRuntimeBroker):
        async def stream_discovery(self, request):
            self.discovery_calls[request.source_key] = 1
            async def stream():
                yield ScreenerSnapshot(source_key=request.source_key, rows=(), received_at=OPEN)
                await asyncio.Event().wait()
            return stream()

    repo, broker, clock = TransientRepository(), EmptyBroker(), Clock()
    definition, physical = definition_and_plan()
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo, broker_runner=broker,
                                     redis=None, clock=clock)

    async def first_attempt():
        worker = coordinator._workers.get(definition.id)
        # append_report_scan_revision records the attempt before wait_for
        # resumes its caller's exception handler. Wait for that handler's
        # observable state, rather than racing its scheduled continuation.
        return (repo.attempts and worker is not None
                and worker.report_archive_error_count == 1
                and worker.report_revision_retry_at is not None)

    await coordinator.start(definition=definition, plan=physical)
    try:
        await wait_for(first_attempt)
        worker = coordinator._workers[definition.id]
        original_plan, original_scan = repo.attempts[0]
        assert original_scan.status == "COMPLETE_EMPTY"
        assert worker.report_archive_error_count == 1 and repo.state == "RUNNING"
        await asyncio.sleep(0.05)
        assert len(repo.attempts) == 1
        clock.now += timedelta(seconds=1)
        # No new provider event, no enrichment, and no new cadence slot occurs.
        async def retried():
            return len(repo.attempts) == 2
        await wait_for(retried)
        assert repo.attempts[1][0] is original_plan
        assert repo.attempts[1][1] is original_scan
        assert scan_event_hash(repo.attempts[1][1]) == scan_event_hash(original_scan)
        result = await repo.report_scan_archive(
            definition.id, definition_hash=physical.definitionHash, session_date=DAY)
        assert len(result["scans"]) == 1
        assert result["scans"][0]["revision"] == 1
        assert result["scans"][0]["availableAt"] == original_scan.available_at.isoformat()
        assert result["scans"][0]["sourceObservedAt"] == OPEN.isoformat()
        assert result["scans"][0]["scheduledAt"] == OPEN.isoformat()
        assert broker.discovery_calls == {"TOP_PERC_GAIN": 1}
        assert broker.snapshot_requests == []
        assert result["coverage"]["archivedSlots"] == 1
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()


async def isolated_archive_worker():
    from tests.screeners.test_report_archive_plan_recovery import isolated_worker
    store = SqliteArchiveStore()
    repo = RuntimeArchiveRepository(store)
    clock = Clock()
    worker = isolated_worker(repo, clock)
    await worker._open_report_archive(DAY)
    return store, repo, clock, worker


@pytest.mark.asyncio
async def test_candidate_write_failure_wakes_an_already_idle_session_without_new_market_data():
    from src.screeners.runtime import SessionWindow
    from src.screeners.runtime_coordinator import _Worker
    from tests.screeners.test_report_scan_archive import scan
    store, clock = SqliteArchiveStore(), Clock()
    repo = RuntimeArchiveRepository(store)
    definition, physical = definition_and_plan()
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo,
                                     broker_runner=FakeRuntimeBroker(), redis=None, clock=clock)
    worker = _Worker(coordinator, definition, physical, current_session=DAY, source_version=0)
    await worker._open_report_archive(DAY)
    window = SessionWindow.from_definition(timezone_name=definition.runtime.timezone,
        session_start=definition.runtime.sessionStart, session_end=definition.runtime.sessionEnd)
    idle = asyncio.create_task(worker._run_session_tick(window))
    for _ in range(30):
        await asyncio.sleep(0)
    assert not idle.done()
    store.fail_scan_insert = True
    try:
        await worker._queue_report_scan_revision(worker.report_scan_plan,
            scan(worker.report_scan_plan, slot=OPEN, available=clock.now))
        await asyncio.wait_for(idle, timeout=0.2)
        assert worker.report_pending_revisions
        assert worker.report_revision_retry_at == clock.now + timedelta(seconds=1)
        store.fail_scan_insert = False
        clock.now = worker.report_revision_retry_at
        await worker._retry_report_scan_revisions()
        assert not worker.report_pending_revisions
    finally:
        idle.cancel()
        await asyncio.gather(idle, return_exceptions=True)
        await coordinator.close()
        store.connection.close()


@pytest.mark.asyncio
async def test_recovery_preserves_each_frozen_enrichment_revision_in_order():
    from src.screeners.report_archive import ReportScanCycle
    store, repo, clock, worker = await isolated_archive_worker()
    cycle = ReportScanCycle(
        worker.report_scan_plan, OPEN, OPEN, "original-snapshot", OPEN,
        OPEN + timedelta(minutes=5),
        ({"symbolKey": "one", "symbol": "AAA", "contract": {"conId": 1}},), True)
    cycle.update(symbol_key="one", status="PENDING_FIELDS", fields={"price": 1})
    worker.report_scan_cycles["cycle"] = cycle
    store.fail_scan_insert = True
    try:
        await worker._publish_report_scan("cycle")
        first = next(iter(worker.report_pending_revisions.values()))[1]
        clock.now += timedelta(milliseconds=100)
        cycle.update(symbol_key="one", status="WATCHING", fields={"price": 2})
        await worker._publish_report_scan("cycle")
        second = list(worker.report_pending_revisions.values())[1][1]
        cycle.update(symbol_key="one", status="FILTERED", fields={"price": 999})
        assert json.loads(first.rows[0].fields_json)["price"] == 1
        assert json.loads(second.rows[0].fields_json)["price"] == 2
        assert worker.report_archive_error_count == 1  # New events respect the backoff.
        store.fail_scan_insert = False
        clock.now = worker.report_revision_retry_at
        await worker._retry_report_scan_revisions()
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash, session_date=DAY)
        assert [item["revision"] for item in result["scans"]] == [1, 2]
        assert [item["rows"][0]["fields"]["price"] for item in result["scans"]] == [1, 2]
        assert [item["status"] for item in result["scans"]] == ["PARTIAL", "COMPLETE"]
        assert [item["availableAt"] for item in result["scans"]] == [
            first.available_at.isoformat(), second.available_at.isoformat()]
        assert not worker.report_pending_revisions
    finally:
        store.connection.close()


@pytest.mark.asyncio
async def test_revision_backoff_caps_and_session_close_discards_only_unpersisted_buffer():
    from src.screeners.runtime_coordinator import REPORT_ARCHIVE_REVISION_RETRY_MAX_SECONDS
    from tests.screeners.test_report_scan_archive import scan
    store, repo, clock, worker = await isolated_archive_worker()
    store.fail_scan_insert = True
    original = scan(worker.report_scan_plan, slot=OPEN, available=clock.now)
    try:
        await worker._queue_report_scan_revision(worker.report_scan_plan, original)
        for delay in (1, 2, 4, 8, 16, 30, 30):
            retry_at = worker.report_revision_retry_at
            assert retry_at == clock.now + timedelta(seconds=delay)
            attempts = worker.report_archive_error_count
            clock.now = retry_at - timedelta(microseconds=1)
            await worker._retry_report_scan_revisions()
            assert worker.report_archive_error_count == attempts
            clock.now = retry_at
            await worker._retry_report_scan_revisions()
            assert worker.report_archive_error_count == attempts + 1
            assert next(iter(worker.report_pending_revisions.values()))[1] is original
            assert worker.report_revision_retry_delay_seconds <= REPORT_ARCHIVE_REVISION_RETRY_MAX_SECONDS
        await worker._close_session(status=None)
        assert not worker.report_pending_revisions
        assert worker.report_revision_retry_at is None
        assert worker.report_revision_retry_delay_seconds == 1
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash, session_date=DAY)
        assert result["scans"] == []  # Never claim a lost buffer became historical evidence.
    finally:
        store.connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", [
    "SCAN_REVISION_CLOCK_INVALID", "SCAN_PLAN_IMMUTABILITY_CONFLICT", "SCAN_UNKNOWN_FAILURE",
])
async def test_evidence_error_does_not_poison_later_revisions_and_cancellation_propagates(error_code, caplog):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.screener_report_replay import ScanEvidenceError
    from tests.screeners.test_report_scan_archive import scan
    store, repo, clock, worker = await isolated_archive_worker()
    plan = worker.report_scan_plan
    first = scan(plan, slot=OPEN, available=clock.now)
    append = repo.append_report_scan_revision
    repo.append_report_scan_revision = AsyncMock(side_effect=asyncio.CancelledError)
    try:
        with pytest.raises(asyncio.CancelledError):
            await worker._queue_report_scan_revision(plan, first)
        assert worker.report_archive_error_count == 0
        assert len(worker.report_pending_revisions) == 1
        repo.append_report_scan_revision = AsyncMock(side_effect=ScanEvidenceError(error_code))
        await worker._retry_report_scan_revisions()
        assert not worker.report_pending_revisions and worker.report_archive_error_count == 1
        assert any(record.levelname == "ERROR" and record.exc_info
                   and str(record.exc_info[1]) == error_code for record in caplog.records)
        repo.append_report_scan_revision = append
        later = replace(first, available_at=clock.now + timedelta(seconds=1))
        await worker._queue_report_scan_revision(plan, later)
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash, session_date=DAY)
        assert len(result["scans"]) == 1
        assert result["scans"][0]["availableAt"] == later.available_at.isoformat()
    finally:
        store.connection.close()


@pytest.mark.asyncio
async def test_revision_buffer_deduplicates_bounds_memory_and_drains_in_bounded_batches(monkeypatch):
    from dataclasses import replace
    from src.screeners import runtime_coordinator as module
    from tests.screeners.test_report_scan_archive import scan
    monkeypatch.setattr(module, "REPORT_ARCHIVE_REVISION_QUEUE_LIMIT", 3)
    monkeypatch.setattr(module, "REPORT_ARCHIVE_REVISION_BATCH_LIMIT", 2)
    store, repo, clock, worker = await isolated_archive_worker()
    plan = worker.report_scan_plan
    first = scan(plan, slot=OPEN, available=clock.now)
    store.fail_scan_insert = True
    try:
        await worker._queue_report_scan_revision(plan, first)
        await worker._queue_report_scan_revision(plan, first)
        assert len(worker.report_pending_revisions) == 1
        for index in (1, 2):
            await worker._queue_report_scan_revision(plan, replace(first,
                available_at=clock.now+timedelta(milliseconds=index)))
        with pytest.raises(RuntimeError, match="screener_report_revision_queue_full"):
            await worker._queue_report_scan_revision(plan, replace(first,
                available_at=clock.now+timedelta(milliseconds=3)))
        assert len(worker.report_pending_revisions) == 3
        store.fail_scan_insert = False
        clock.now = worker.report_revision_retry_at
        await worker._retry_report_scan_revisions()
        assert len(worker.report_pending_revisions) == 1
        await worker._retry_report_scan_revisions()
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash, session_date=DAY)
        assert [item["revision"] for item in result["scans"]] == [1, 2, 3]
    finally:
        store.connection.close()


@pytest.mark.asyncio
async def test_failed_discovery_evidence_uses_the_same_recovery_path():
    store, repo, clock, worker = await isolated_archive_worker()
    store.fail_scan_insert = True
    try:
        await worker._archive_discovery_failure("gainers")
        assert len(worker.report_pending_revisions) == 1
        original = next(iter(worker.report_pending_revisions.values()))[1]
        store.fail_scan_insert = False
        clock.now = worker.report_revision_retry_at
        await worker._retry_report_scan_revisions()
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash, session_date=DAY)
        assert result["scans"][0]["status"] == "FAILED"
        assert result["scans"][0]["reason"] == "SCAN_DISCOVERY_FAILED"
        assert result["scans"][0]["availableAt"] == original.available_at.isoformat()
    finally:
        store.connection.close()


@pytest.mark.asyncio
async def test_hung_write_is_time_bounded_and_other_writers_never_wait_for_the_lock(monkeypatch):
    from dataclasses import replace
    from src.screeners import runtime_coordinator as module
    from tests.screeners.test_report_scan_archive import scan
    monkeypatch.setattr(module, "REPORT_ARCHIVE_REVISION_FLUSH_TIMEOUT_SECONDS", 0.03)
    store, repo, clock, worker = await isolated_archive_worker()
    entered = asyncio.Event()
    append = repo.append_report_scan_revision
    async def hanging_write(plan, revision):
        entered.set()
        await asyncio.Event().wait()
    repo.append_report_scan_revision = hanging_write
    plan = worker.report_scan_plan
    first = scan(plan, slot=OPEN, available=clock.now)
    try:
        pending = asyncio.create_task(worker._queue_report_scan_revision(plan, first))
        await entered.wait()
        # Another live tick or enrichment only queues/returns; it cannot join a
        # convoy behind the in-flight storage operation.
        await asyncio.wait_for(worker._retry_report_scan_revisions(), timeout=0.01)
        await asyncio.wait_for(worker._queue_report_scan_revision(plan, replace(
            first, available_at=clock.now+timedelta(milliseconds=1))), timeout=0.01)
        await asyncio.wait_for(pending, timeout=0.1)
        assert len(worker.report_pending_revisions) == 2
        assert worker.report_archive_error_count == 1
        assert not worker.report_revision_lock.locked()
        repo.append_report_scan_revision = append
        clock.now = worker.report_revision_retry_at
        await worker._retry_report_scan_revisions()
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash, session_date=DAY)
        assert [item["revision"] for item in result["scans"]] == [1, 2]
    finally:
        store.connection.close()


@pytest.mark.asyncio
async def test_session_close_awaits_candidate_owned_flush_before_clearing_or_reopening():
    from tests.screeners.test_report_scan_archive import scan
    store, repo, clock, worker = await isolated_archive_worker()
    append = repo.append_report_scan_revision
    entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def slow_cancel_write(plan, revision):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelling.set()
            await release.wait()
    repo.append_report_scan_revision = slow_cancel_write
    original_plan = worker.report_scan_plan
    original = scan(original_plan, slot=OPEN, available=clock.now)
    task = asyncio.create_task(worker._queue_report_scan_revision(original_plan, original))
    worker.candidate_tasks["candidate"] = task
    await entered.wait()
    closing = asyncio.create_task(worker._close_session(status=None))
    try:
        await cancelling.wait()
        assert not closing.done()
        assert worker.report_revision_lock.locked()
        assert len(worker.report_pending_revisions) == 1
        release.set()
        await closing
        assert task.cancelled()
        assert not worker.report_revision_lock.locked()
        assert not worker.report_pending_revisions
        assert worker.report_revision_retry_at is None
        repo.append_report_scan_revision = append
        worker.current_session = DAY + timedelta(days=1)
        clock.now = OPEN + timedelta(days=1, seconds=2)
        await worker._open_report_archive(worker.current_session)
        new_plan = worker.report_scan_plan
        assert new_plan.day_key != original_plan.day_key
        await worker._queue_report_scan_revision(new_plan, scan(
            new_plan, slot=OPEN+timedelta(days=1), available=clock.now))
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash,
            session_date=worker.current_session)
        assert len(result["scans"]) == 1
        assert worker.report_revision_retry_at is None
        assert worker.report_revision_retry_delay_seconds == 1
    finally:
        release.set()
        await asyncio.gather(task, closing, return_exceptions=True)
        store.connection.close()



@pytest.mark.asyncio
@pytest.mark.parametrize("empty_replacement", [False, True])
async def test_superseded_observation_is_a_normal_skip_and_report_consumer_keeps_new_membership(
    empty_replacement, caplog,
):
    from dataclasses import replace
    import logging
    from ati_shared_sdk.common.screener_report_replay import select_report_instances
    from src.screeners.report_archive import scan_from_payload
    from tests.screeners.test_report_scan_archive import row, scan

    store, repo, clock, worker = await isolated_archive_worker()
    plan = worker.report_scan_plan
    caplog.set_level(logging.INFO, logger="src.screeners.runtime_coordinator")
    original = scan(plan, slot=OPEN, rows=(row("AAA", eligible=None),),
                    available=OPEN+timedelta(seconds=1))
    rows = () if empty_replacement else (row("BBB"),)
    replacement = scan(plan, slot=OPEN, observed=OPEN+timedelta(seconds=2), rows=rows)
    late = replace(original, rows=(row("AAA"),), status="COMPLETE", reason=None,
                   available_at=OPEN+timedelta(seconds=5))
    try:
        await worker._queue_report_scan_revision(plan, original)
        await worker._queue_report_scan_revision(plan, replacement)
        # Both events queue behind an in-flight writer. Rejecting the older
        # observation must not strand the newer slot or manufacture a revision.
        async with worker.report_revision_lock:
            await worker._queue_report_scan_revision(plan, late)
            await worker._queue_report_scan_revision(plan, scan(
                plan, slot=OPEN+timedelta(minutes=5), rows=rows))
        await worker._retry_report_scan_revisions()
        for minute in (10, 15):
            await worker._queue_report_scan_revision(plan, scan(
                plan, slot=OPEN+timedelta(minutes=minute), rows=rows))
        result = await repo.report_scan_archive(
            worker.definition.id, definition_hash=worker.plan.definitionHash, session_date=DAY)
        scans = [scan_from_payload(item) for item in result["scans"]]
        assert [item.revision for item in scans] == [1, 2, 1, 1, 1]
        assert scans[1].observed_at == replacement.observed_at
        assert scans[1].rows == replacement.rows
        assert all(item.available_at != late.available_at for item in scans)
        assert not worker.report_pending_revisions
        assert worker.report_revision_retry_at is None
        assert worker.report_archive_error_count == 0
        assert not any(record.levelno >= logging.ERROR for record in caplog.records)
        skipped = [record for record in caplog.records
                   if getattr(record, "error_code", None) == "SCAN_OBSERVATION_SUPERSEDED"]
        assert len(skipped) == 1 and skipped[0].levelno == logging.INFO
        assert skipped[0].exc_info is None
        # Exercise the shared report consumer against the actual SQL archive.
        # A discarded old enrichment cannot replace BBB with AAA, or turn an
        # authoritative empty replacement back into a selected instrument.
        selected = select_report_instances(
            scans=scans, plan=plan.schedule, screener_id=plan.screener_id,
            definition_hash=plan.definition_hash, session_open=OPEN,
            session_close=OPEN+timedelta(minutes=21),
        )
        assert [item.symbol for item in selected.selections] == ([] if empty_replacement else ["BBB"])
        assert selected.state == ("COMPLETE_NO_SELECTION" if empty_replacement else "SELECTED")
    finally:
        store.connection.close()
