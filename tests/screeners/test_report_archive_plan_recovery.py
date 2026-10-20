"""Recover plan persistence without inventing unavailable historical scans."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk.dto import ScreenerSnapshot
from ati_shared_sdk.common.screener_report_replay import ScanEvidenceError, select_report_instances
from src.screeners.compiler import ScreenerDefinition
from src.screeners.report_archive import payload_hash, scan_from_payload
from src.screeners.runtime_coordinator import (
    REPORT_ARCHIVE_PLAN_RETRY_MAX_SECONDS,
    RuntimeCoordinator,
    _DiscoveryMessage,
    _Worker,
)
from tests.screeners.test_compiler import _definition
from tests.screeners.test_report_scan_archive import (
    DAY, RuntimeArchiveRepository, SqliteArchiveStore, wait_for,
)
from tests.screeners.test_runtime_coordinator import FakeRuntimeBroker, _plan, _settings

UTC = timezone.utc
OPEN = datetime(2026, 8, 11, 13, 30, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = OPEN + timedelta(seconds=2)

    def __call__(self):
        return self.now


def definition_and_plan():
    definition = ScreenerDefinition.model_validate(_definition())
    definition.runtime.sessionStart = "09:30"
    physical = _plan(definition)
    physical.definitionHash = payload_hash(definition.model_dump(mode="json"))
    return definition, physical


def isolated_worker(repository, clock):
    definition, physical = definition_and_plan()
    coordinator = SimpleNamespace(repository=repository, clock=clock,
                                  clear_discovery_queue=lambda _id: None)
    return _Worker(coordinator, definition, physical, current_session=DAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain_commit", [False, True])
async def test_runtime_retries_same_plan_without_reconstructing_lost_scan(uncertain_commit):
    store = SqliteArchiveStore()

    class RecoveringRepository(RuntimeArchiveRepository):
        def __init__(self):
            super().__init__(store)
            self.attempts = []

        async def save_report_scan_plan(self, plan):
            self.attempts.append(plan)
            if len(self.attempts) == 1:
                if uncertain_commit:
                    await super().save_report_scan_plan(plan)
                raise ConnectionError("offline transient archive failure")
            await super().save_report_scan_plan(plan)

    class QueuedBroker(FakeRuntimeBroker):
        def __init__(self):
            super().__init__()
            self.snapshots = asyncio.Queue()
            self.snapshots.put_nowait(ScreenerSnapshot(
                source_key="TOP_PERC_GAIN", rows=(), received_at=OPEN))

        async def stream_discovery(self, request):
            self.discovery_calls[request.source_key] = 1

            async def stream():
                while True:
                    yield await self.snapshots.get()

            return stream()

    repo, broker, clock = RecoveringRepository(), QueuedBroker(), Clock()
    definition, physical = definition_and_plan()
    coordinator = RuntimeCoordinator(settings=_settings(), repository=repo, broker_runner=broker,
                                     redis=None, clock=clock)

    async def first_live_cycle():
        worker = coordinator._workers.get(definition.id)
        return worker if worker and worker.last_cycle_result is not None else None

    async def recovered():
        return coordinator._workers[definition.id].report_scan_plan

    async def new_scan():
        result = await repo.report_scan_archive(
            definition.id, definition_hash=physical.definitionHash, session_date=DAY)
        return result if result["scans"] else None

    await coordinator.start(definition=definition, plan=physical)
    try:
        worker = await wait_for(first_live_cycle)
        assert repo.state == "RUNNING" and len(repo.attempts) == 1
        assert worker.report_scan_plan is None and worker.report_archive_error_count == 1
        original = repo.attempts[0]
        # Many heartbeats at the same clock cannot hammer the unavailable store.
        await asyncio.sleep(0.05)
        assert len(repo.attempts) == 1
        clock.now += timedelta(seconds=1)
        frozen = await wait_for(recovered)
        assert len(repo.attempts) == 2
        assert repo.attempts[0] is repo.attempts[1] is frozen
        assert frozen.content_hash == original.content_hash and frozen.day_key == original.day_key
        after_recovery = await repo.report_scan_archive(
            definition.id, definition_hash=physical.definitionHash, session_date=DAY)
        assert after_recovery["scans"] == []  # No replay of the pre-recovery live cycle.
        assert after_recovery["coverage"]["expectedSlots"] == 78

        stamp = OPEN + timedelta(minutes=5)
        clock.now = stamp + timedelta(seconds=2)
        # Deliver at the consumer boundary in the same turn as advancing the
        # clock, so an unrelated scheduled cached refresh cannot win the slot.
        await worker._handle_discovery_message(_DiscoveryMessage(
            kind="snapshot", source_id="gainers", snapshot=ScreenerSnapshot(
                source_key="TOP_PERC_GAIN", rows=(), received_at=stamp)))
        result = await wait_for(new_scan)
        assert result["coverage"]["archivedSlots"] == 1
        assert OPEN.isoformat() in result["coverage"]["missingSlots"]
        assert all(scan["scheduledAt"] == stamp.isoformat() for scan in result["scans"])
        assert all(scan["sourceObservedAt"] == stamp.isoformat() for scan in result["scans"])
        with pytest.raises(ScanEvidenceError, match="SCAN_COVERAGE_GAP"):
            select_report_instances(
                scans=tuple(scan_from_payload(scan) for scan in result["scans"]),
                plan=frozen.schedule, screener_id=definition.id,
                definition_hash=physical.definitionHash, session_open=OPEN,
                session_close=OPEN + timedelta(hours=6, minutes=30))
        clock.now += timedelta(minutes=1)
        await asyncio.sleep(0.05)
        assert len(repo.attempts) == 2  # An established plan is never re-saved on ticks.
        assert store.connection.execute("SELECT count(*) FROM screeners_report_scan_days").fetchone()[0] == 1
        assert broker.discovery_calls == {"TOP_PERC_GAIN": 1}
        assert broker.snapshot_requests == [] and repo.state == "RUNNING"
    finally:
        await coordinator.stop(definition.id)
        await coordinator.close()
        store.connection.close()


@pytest.mark.asyncio
async def test_plan_retry_backoff_is_capped_and_ends_at_session_boundary():
    clock = Clock()
    repo = SimpleNamespace(save_report_scan_plan=AsyncMock(side_effect=ConnectionError("offline")))
    worker = isolated_worker(repo, clock)
    await worker._open_report_archive(DAY)
    frozen = worker.report_pending_scan_plan
    assert frozen is not None and repo.save_report_scan_plan.await_count == 1
    for expected_delay in (1, 2, 4, 8, 16, 30, 30):
        retry_at = worker.report_archive_retry_at
        assert retry_at == clock.now + timedelta(seconds=expected_delay)
        attempts = repo.save_report_scan_plan.await_count
        clock.now = retry_at - timedelta(microseconds=1)
        await worker._retry_report_archive_plan()
        assert repo.save_report_scan_plan.await_count == attempts
        clock.now = retry_at
        await worker._retry_report_archive_plan()
        assert repo.save_report_scan_plan.await_count == attempts + 1
        assert worker.report_pending_scan_plan is frozen
        assert worker.report_archive_retry_delay_seconds <= REPORT_ARCHIVE_PLAN_RETRY_MAX_SECONDS
    attempts = repo.save_report_scan_plan.await_count
    clock.now = frozen.schedule.covered_until
    await worker._retry_report_archive_plan()
    assert repo.save_report_scan_plan.await_count == attempts
    await worker._close_session(status=None)
    assert worker.report_pending_scan_plan is None and worker.report_archive_retry_at is None
    assert worker.report_archive_retry_delay_seconds == 1
    next_day = DAY + timedelta(days=1)
    worker.current_session = next_day
    clock.now = OPEN + timedelta(days=1, seconds=2)
    await worker._open_report_archive(next_day)
    assert worker.report_pending_scan_plan.session_date == next_day
    assert worker.report_pending_scan_plan.day_key != frozen.day_key
    assert worker.report_archive_retry_at == clock.now + timedelta(seconds=1)


@pytest.mark.asyncio
async def test_retry_uses_frozen_definition_and_cancellation_propagates():
    clock = Clock()
    repo = SimpleNamespace(save_report_scan_plan=AsyncMock(side_effect=ConnectionError("offline")))
    worker = isolated_worker(repo, clock)
    await worker._open_report_archive(DAY)
    frozen = worker.report_pending_scan_plan
    # Even an unexpected mutation of the worker model cannot change a pending plan.
    worker.definition.name = "changed after the first attempt"
    worker.definition.runtime.sessionStart = "10:00"
    clock.now = worker.report_archive_retry_at
    repo.save_report_scan_plan.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await worker._retry_report_archive_plan()
    assert worker.report_archive_error_count == 1
    assert repo.save_report_scan_plan.call_args.args[0] is frozen
    assert worker.report_scan_plan is None
    repo.save_report_scan_plan.side_effect = None
    await worker._retry_report_archive_plan()
    assert worker.report_scan_plan is frozen and worker.report_pending_scan_plan is None
    assert worker.report_archive_retry_at is None


@pytest.mark.asyncio
async def test_invalid_frozen_definition_is_not_rebuilt_on_each_tick():
    clock = Clock()
    repo = SimpleNamespace(save_report_scan_plan=AsyncMock())
    worker = isolated_worker(repo, clock)
    worker.plan.definitionHash = "mismatched"
    await worker._open_report_archive(DAY)
    for _ in range(3):
        clock.now += timedelta(minutes=1)
        await worker._retry_report_archive_plan()
    assert worker.report_archive_error_count == 1
    assert worker.report_pending_scan_plan is None
    repo.save_report_scan_plan.assert_not_awaited()
