"""Live Screener session orchestration over Broker Runner REST and Redis only."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4

from algo_trader_broker_sdk.dto import (
    HistoricalBar,
    RealTimePrice,
    ScreenerDiscoveryRequest,
    ScreenerSnapshot,
    ScreenerSymbolRow,
)
from ati_shared_sdk.common.broker.dto import BrokerHistoricalNewsRequest
from ati_shared_sdk.common.screener_report_replay import ScanEvidenceError, ScanRevision
from ati_shared_sdk.common.workflow_runtime import (
    FormulaSessionContext,
    evaluate_formula_features,
)

from .broker_runner_client import ScreenersBrokerRunnerClient
from .asset_fields import normalize_asset_fields as _normalize_fields
from .classification import normalize_ib_classification
from .compiler import CompiledScreenerPlan, ScreenerDefinition
from .enrichment_fields import (
    build_formula_rows,
    float_shares_from_fundamental_report,
    float_shares_from_snapshot,
)
from .repository import ScreenersRepository
from .report_archive import (
    ReportScanCycle, ReportScanPlan, canonical_json as _archive_json,
    payload_hash as _archive_hash, report_instrument_spec, scan_event_hash,
)
from .runtime import (
    CandidateMembership,
    EvaluationStatus,
    HighOfDayDetector,
    RuntimeCandidate,
    ScreenerRuntimeState,
    SessionWindow,
    evaluate_filters,
)
from .runtime_resources import ReferenceCountedStreamPool
from .settings import ScreenersSettings

if False:  # pragma: no cover - type-only cycle guard
    from .actions import ScreenerActionCoordinator


LOGGER = logging.getLogger(__name__)
CANDIDATE_FIELD_RETRY_ATTEMPTS = 3
REPORT_ARCHIVE_PLAN_RETRY_INITIAL_SECONDS = 1.0
REPORT_ARCHIVE_PLAN_RETRY_MAX_SECONDS = 30.0
REPORT_ARCHIVE_REVISION_RETRY_INITIAL_SECONDS = 1.0
REPORT_ARCHIVE_REVISION_RETRY_MAX_SECONDS = 30.0
REPORT_ARCHIVE_REVISION_QUEUE_LIMIT = 1024
REPORT_ARCHIVE_REVISION_BATCH_LIMIT = 16
REPORT_ARCHIVE_REVISION_FLUSH_TIMEOUT_SECONDS = 1.0


def _stream_transport_failure(error):
    from algo_trader_broker_sdk.errors import is_transport_failure
    import httpx
    return is_transport_failure(error) or isinstance(error, httpx.TransportError)


class RuntimeRedis(Protocol):
    async def publish(self, channel: str, message: str) -> Any: ...


Clock = Callable[[], datetime]
DefinitionLoader = Callable[[str], Awaitable[tuple[ScreenerDefinition, CompiledScreenerPlan]]]


class ScreenerResourceError(RuntimeError):
    """Adds the failed upstream resource to supplemental-field diagnostics."""

    def __init__(self, *, resource: str, path: str, cause: BaseException) -> None:
        super().__init__(f"{resource} request failed: {cause or type(cause).__name__}")
        self.code = "screener_runtime_supplemental_field_unavailable"
        self.details = {
            "resource": resource,
            "method": "POST",
            "path": path,
            "causeType": type(cause).__name__,
        }
        self.__cause__ = cause


@dataclass(slots=True, frozen=True)
class RuntimeControlResult:
    screenerId: str
    state: str
    enabled: bool
    eventChannel: str
    summaryChannel: str = "screeners:runtime:summaries"


@dataclass(slots=True)
class _DiscoveryMessage:
    kind: str
    source_id: str
    snapshot: ScreenerSnapshot | None = None
    error: BaseException | None = None
    attempt: int = 0
    # Original provider observation survives the scheduled received_at refresh.
    source_observed_at: datetime | None = None
    source_snapshot_id: str | None = None
    source_timestamp_reliable: bool = True
    source_valid_until: datetime | None = None


@dataclass(slots=True)
class _PendingSortCycle:
    cycle_at: datetime
    primary_ranks: dict[str, int]
    resolved: dict[str, tuple[str, dict[str, Any] | None]] = field(default_factory=dict)


@dataclass(slots=True)
class _Worker:
    coordinator: "RuntimeCoordinator"
    definition: ScreenerDefinition
    plan: CompiledScreenerPlan
    state: ScreenerRuntimeState = ScreenerRuntimeState.PREPARING
    task: asyncio.Task[None] | None = None
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event)
    pause_requested: asyncio.Event = field(default_factory=asyncio.Event)
    pause_applied: asyncio.Event = field(default_factory=asyncio.Event)
    resume_requested: asyncio.Event = field(default_factory=asyncio.Event)
    resume_applied: asyncio.Event = field(default_factory=asyncio.Event)
    explicit_stop: bool = False
    retry_after_failure: bool = False
    current_session: date | None = None
    run_id: str | None = None
    membership: CandidateMembership | None = None
    detector: HighOfDayDetector | None = None
    discovery_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    candidate_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    candidate_contracts: dict[str, dict[str, Any]] = field(default_factory=dict)
    qualified_candidate_ids: set[str] = field(default_factory=set)
    history_semaphore: asyncio.Semaphore | None = None
    price_pool: ReferenceCountedStreamPool[str, RealTimePrice] | None = None
    event_count: int = 0
    error_count: int = 0
    last_event: dict[str, Any] | None = None
    last_summary_hash: str | None = None
    source_version: int = -1
    state_changed: asyncio.Event = field(default_factory=asyncio.Event)
    last_cycle_at: datetime | None = None
    processing_cycle_id: str | None = None
    last_cycle_result: dict[str, Any] | None = None
    pending_result_cycles: dict[str, dict[str, tuple[int, datetime]]] = field(default_factory=dict)
    pending_sort_cycles: dict[str, _PendingSortCycle] = field(default_factory=dict)
    active_result_cycle: dict[str, tuple[str, datetime, int]] = field(default_factory=dict)
    projected_result_statuses: dict[tuple[str, str], str] = field(default_factory=dict)
    supplemental_error_count: int = 0
    latest_snapshots: dict[str, _DiscoveryMessage] = field(default_factory=dict)
    pending_discovery: dict[str, _DiscoveryMessage] = field(default_factory=dict)
    report_scan_plan: ReportScanPlan | None = None
    report_pending_scan_plan: ReportScanPlan | None = None
    report_archive_retry_at: datetime | None = None
    report_archive_retry_delay_seconds: float = REPORT_ARCHIVE_PLAN_RETRY_INITIAL_SECONDS
    report_scan_cycles: dict[str, ReportScanCycle] = field(default_factory=dict)
    report_pending_revisions: dict[str, tuple[ReportScanPlan, ScanRevision]] = field(default_factory=dict)
    report_revision_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    report_revision_changed: asyncio.Event = field(default_factory=asyncio.Event)
    report_revision_retry_at: datetime | None = None
    report_revision_retry_delay_seconds: float = REPORT_ARCHIVE_REVISION_RETRY_INITIAL_SECONDS
    report_archive_error_count: int = 0
    report_instrument_specs: dict[str, dict[str, Any] | None] = field(default_factory=dict)

    @property
    def repository(self) -> ScreenersRepository:
        return self.coordinator.repository

    @property
    def broker(self) -> ScreenersBrokerRunnerClient:
        return self.coordinator.broker_runner

    @property
    def settings(self) -> ScreenersSettings:
        return self.coordinator.settings

    def now(self) -> datetime:
        value = self.coordinator.clock()
        return (
            value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        )

    async def run(self) -> None:
        window = SessionWindow.from_definition(
            timezone_name=self.definition.runtime.timezone,
            session_start=self.definition.runtime.sessionStart,
            session_end=self.definition.runtime.sessionEnd,
        )
        try:
            while not self.stop_requested.is_set():
                if self.pause_requested.is_set():
                    await self._close_session(status="CANCELLED")
                    await self._transition(
                        ScreenerRuntimeState.PAUSED,
                        summary={**self._summary(), "reason": "manual_pause"},
                    )
                    self.pause_applied.set()
                    await self._wait_until_resumed_or_stopped()
                    continue

                if self.source_version != self.coordinator._source_revision:
                    self.source_version = self.coordinator._source_revision
                    if self.current_session is not None:
                        await self._close_session(status="COMPLETED")
                    if not await self._adapter_matches_binding():
                        await self._close_session(status="FAILED")
                        await self._transition(
                            ScreenerRuntimeState.ADAPTER_UNAVAILABLE,
                            summary={**self._summary(), "reason": "adapter_binding_unavailable",
                                     "bindingAdapterId": self.definition.adapterBinding.adapterId},
                        )
                        await self._wait_for_runtime_event()
                        continue

                session_date = window.session_date(self.now())
                if session_date is None:
                    await self._close_session(status="COMPLETED")
                    await self._transition(
                        ScreenerRuntimeState.PAUSED,
                        summary={**self._summary(), "reason": "outside_session"},
                    )
                    await self._wait_for_runtime_event(deadline=window.next_open(self.now()))
                    continue

                if self.current_session != session_date:
                    await self._open_session(session_date)
                await self._run_session_tick(window)
        except asyncio.CancelledError:
            await self._close_session(status=None)
            if not self.explicit_stop:
                with suppress(Exception):
                    await self._transition(
                        ScreenerRuntimeState.RECOVERING,
                        summary={**self._summary(), "reason": "service_shutdown"},
                    )
            raise
        except Exception as exc:
            LOGGER.exception(
                "Screener runtime cycle failed; awaiting source change",
                extra={"screener_id": self.definition.id},
            )
            self.error_count += 1
            cycle_at = self.last_cycle_at or self.now()
            cycle_id = self.processing_cycle_id or _cycle_id(self.run_id, cycle_at)
            error = _error_payload(exc)
            self.last_cycle_result = {
                "cycleId": cycle_id,
                "cycleAt": cycle_at.isoformat(),
                "symbols": [],
                "status": "ERROR",
                "error": error,
            }
            with suppress(Exception):
                await self._trace(
                    "DISCOVERY",
                    logical_order=1,
                    symbol_key="runtime",
                    status="ERROR",
                    input_payload={"cycleId": cycle_id, "cycleAt": cycle_at.isoformat()},
                    output_payload={},
                    reason_code="screener_runtime_cycle_failed",
                    error_payload=error,
                )
            with suppress(Exception):
                await self._publish(
                    "screener.runtime.failed",
                    {"cycleId": cycle_id, "error": error, "retryScheduled": False, "recoveryTrigger": "SOURCE_CHANGE"},
                )
            with suppress(Exception):
                await self._notify_cycle_failure(cycle_id, error)
            self.retry_after_failure = True
            try:
                await self._close_session(status="FAILED")
            except Exception:
                LOGGER.exception(
                    "Failed to clean up Screener runtime after a cycle error",
                    extra={"screener_id": self.definition.id},
                )
            with suppress(Exception):
                await self._transition(
                    ScreenerRuntimeState.DEGRADED,
                    summary={
                        **self._summary(),
                        "error": error,
                        "reason": "runtime_cycle_failed",
                    },
                )
        finally:
            if self.explicit_stop:
                await self._close_session(status="CANCELLED")
                with suppress(Exception):
                    await self._transition(
                        ScreenerRuntimeState.STOPPED,
                        enabled=False,
                        summary={**self._summary(), "reason": "manual_stop"},
                    )

    async def _open_session(self, session_date: date) -> None:
        previous_session = self.current_session
        await self._close_session(status="COMPLETED")
        if previous_session != session_date:
            self.event_count = 0
            self.error_count = 0
            self.last_event = None
            self.last_summary_hash = None
        self.current_session = session_date
        run = await self.repository.create_session_run(
            self.definition.id,
            revision=self.definition.revision,
            session_date=session_date,
        )
        self.run_id = str(run["run_id"])
        await self._open_report_archive(session_date)
        self.membership = CandidateMembership(
            tuple(source.id for source in self.definition.discoverySources),
            ttl_seconds=self.definition.runtime.candidateTtlSeconds,
        )
        self.detector = (
            HighOfDayDetector(
                definition_id=self.definition.id,
                session_id=session_date.isoformat(),
                min_break_pct=self.definition.detector.minBreakPct,
                cooldown_seconds=self.definition.detector.cooldownSeconds,
            )
            if self.definition.detector is not None
            else None
        )
        self.history_semaphore = asyncio.Semaphore(
            self.settings.runtime_history_concurrency
        )

        async def price_factory(contract_key: str) -> AsyncIterator[RealTimePrice]:
            contract = self.candidate_contracts.get(contract_key)
            if contract is None:
                raise RuntimeError("screener_runtime_contract_unavailable")
            return await self.broker.stream_realtime_price(contract)

        self.price_pool = ReferenceCountedStreamPool(
            factory=price_factory,
            detach_delay_seconds=self.settings.runtime_detach_delay_seconds,
        )
        queue = self.coordinator.discovery_queue(self.definition.id)
        for source in self.definition.discoverySources:
            self.discovery_tasks[source.id] = asyncio.create_task(
                self._read_discovery(source.id, queue),
                name=f"screener-discovery:{self.definition.id}:{source.id}",
            )
        await self._transition(
            ScreenerRuntimeState.RUNNING,
            summary=self._summary(),
            stream_handles={
                "discovery": sorted(self.discovery_tasks),
                "market": [],
            },
        )
        await self._publish(
            "screener.runtime.session.started",
            {"sessionDate": session_date.isoformat(), "runId": self.run_id},
        )

    def _report_archive_failed(self) -> None:
        # Archive storage must never change existing live screening or actions.
        # Missing evidence is visible to report consumers as a gap, not zero PnL.
        self.report_archive_error_count += 1
        LOGGER.exception("Screener report archive write failed", extra={
            "screener_id": self.definition.id, "run_id": self.run_id,
        })

    async def _open_report_archive(self, session_date: date) -> None:
        if self.report_scan_plan is not None or self.report_pending_scan_plan is not None:
            return
        if not callable(getattr(self.repository, "save_report_scan_plan", None)):
            return
        try:
            # Freeze once for this session. Storage recovery must never move the
            # original scan window forward or change its definition identity.
            self.report_pending_scan_plan = ReportScanPlan.freeze(
                self.definition.model_dump(mode="json"),
                definition_hash=self.plan.definitionHash, session_date=session_date,
            )
        except Exception:
            self._report_archive_failed()
            return
        await self._retry_report_archive_plan()

    async def _retry_report_archive_plan(self) -> None:
        plan = self.report_pending_scan_plan
        if self.report_scan_plan is not None or plan is None:
            return
        now = self.now()
        if (plan.session_date != self.current_session
                or not plan.schedule.scan_start <= now < plan.schedule.covered_until
                or (self.report_archive_retry_at is not None and now < self.report_archive_retry_at)):
            return
        try:
            # The repository's immutable insert/read-back also handles an
            # uncertain commit. Only persist the plan, never replay old cycles.
            await self.repository.save_report_scan_plan(plan)
            self.report_scan_plan = plan
            self.report_pending_scan_plan = None
            self.report_archive_retry_at = None
            self.report_archive_retry_delay_seconds = REPORT_ARCHIVE_PLAN_RETRY_INITIAL_SECONDS
        except Exception:
            self._report_archive_failed()
            self.report_archive_retry_at = self.now() + timedelta(
                seconds=self.report_archive_retry_delay_seconds)
            self.report_archive_retry_delay_seconds = min(
                self.report_archive_retry_delay_seconds * 2, REPORT_ARCHIVE_PLAN_RETRY_MAX_SECONDS)

    def _begin_report_scan(self, cycle_id: str, message: _DiscoveryMessage,
                           rows: Sequence[dict[str, Any]]) -> None:
        plan = self.report_scan_plan
        if plan is None or message.snapshot is None:
            return
        try:
            observed_at = self.now()
            source_time = message.source_observed_at
            if source_time is None or source_time > observed_at:
                # Do not fabricate a usable observation clock from a future or
                # unknown provider clock. This slot stays a detectable gap.
                raise ValueError("screener_report_source_clock_invalid")
            valid_until = source_time + timedelta(seconds=plan.schedule.cadence_seconds)
            if message.source_valid_until is not None:
                valid_until = min(valid_until, _as_utc(message.source_valid_until))
            reason = None
            if not message.source_timestamp_reliable:
                reason = "SCAN_SOURCE_TIMESTAMP_UNPROVEN"
                valid_until = None
            if len(self.definition.discoverySources) != 1:
                reason = "SCAN_SOURCE_COMBINATION_UNPROVEN"
            self.report_scan_cycles[cycle_id] = ReportScanCycle(
                plan=plan, scheduled_at=plan.slot_at(observed_at), observed_at=observed_at,
                source_snapshot_id=message.source_snapshot_id or "source-unavailable",
                source_observed_at=source_time, source_valid_until=valid_until,
                primary_rows=tuple(json.loads(_archive_json(rows))),
                complete_replace=message.snapshot.replace, reason=reason,
                secondary_sort_pending=self.definition.secondarySort is not None,
            )
        except Exception:
            self._report_archive_failed()

    async def _publish_report_scan(self, cycle_id: str) -> None:
        archive = self.report_scan_cycles.get(cycle_id)
        if archive is None:
            return
        archive.ready = True
        try:
            scan = archive.seal(self.now())
            await self._queue_report_scan_revision(archive.plan, scan)
        except Exception:
            self._report_archive_failed()

    async def _queue_report_scan_revision(self, plan: ReportScanPlan, scan: ScanRevision) -> None:
        # Seal before any await. A retry must preserve the actual observation,
        # original availability clock and exact event hash, including after an
        # uncertain commit. Never re-seal a mutable cycle from newer live fields.
        event_hash = scan_event_hash(scan)
        # Queue insertion has no await and is atomic on this worker's event loop.
        # Enrichment must not wait behind another slow storage write.
        if event_hash not in self.report_pending_revisions:
            if len(self.report_pending_revisions) >= REPORT_ARCHIVE_REVISION_QUEUE_LIMIT:
                raise RuntimeError("screener_report_revision_queue_full")
            self.report_pending_revisions[event_hash] = (plan, scan)
        await self._retry_report_scan_revisions()

    async def _retry_report_scan_revisions(self) -> None:
        if self.report_revision_lock.locked():
            return
        async with self.report_revision_lock:
            try:
                await self._flush_report_scan_revisions()
            finally:
                # Candidate enrichment can finish while the session loop waits
                # for discovery. Wake it to recompute pending-write deadlines.
                self.report_revision_changed.set()

    async def _flush_report_scan_revisions(self) -> None:
        # All callers hold the lock. Preserve FIFO across concurrent enrichment
        # and deadline retries so newer revisions cannot strand an older event.
        if self.report_revision_retry_at is not None and self.now() < self.report_revision_retry_at:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REPORT_ARCHIVE_REVISION_FLUSH_TIMEOUT_SECONDS
        for _ in range(REPORT_ARCHIVE_REVISION_BATCH_LIMIT):
            remaining = deadline - loop.time()
            if not self.report_pending_revisions or remaining <= 0:
                return
            event_hash = next(iter(self.report_pending_revisions))
            plan, scan = self.report_pending_revisions[event_hash]
            try:
                await asyncio.wait_for(
                    self.repository.append_report_scan_revision(plan, scan), timeout=remaining)
            except ScanEvidenceError as exc:
                if exc.code == "SCAN_OBSERVATION_SUPERSEDED":
                    # A newer observation for this slot is already persisted.
                    # Discard late enrichment without rolling membership back;
                    # this expected causal rejection is not an archive failure.
                    LOGGER.info("Screener report archive skipped superseded observation", extra={
                        "screener_id": self.definition.id, "run_id": self.run_id,
                        "logical_scan_id": scan.logical_scan_id, "error_code": exc.code,
                    })
                else:
                    # Other immutable/causal failures are real evidence gaps.
                    # Keep them visible without blocking unrelated later events.
                    self._report_archive_failed()
            except Exception:
                self._report_archive_failed()
                self.report_revision_retry_at = self.now() + timedelta(
                    seconds=self.report_revision_retry_delay_seconds)
                self.report_revision_retry_delay_seconds = min(
                    self.report_revision_retry_delay_seconds * 2,
                    REPORT_ARCHIVE_REVISION_RETRY_MAX_SECONDS)
                return
            self.report_pending_revisions.pop(event_hash)
            self.report_revision_retry_at = None
            self.report_revision_retry_delay_seconds = REPORT_ARCHIVE_REVISION_RETRY_INITIAL_SECONDS

    async def _archive_discovery_failure(self, source_id: str) -> None:
        plan = self.report_scan_plan
        if plan is None:
            return
        try:
            now = self.now()
            archive = ReportScanCycle(
                plan=plan, scheduled_at=plan.slot_at(now), observed_at=now,
                source_snapshot_id="unavailable:" + source_id,
                source_observed_at=now, source_valid_until=None, primary_rows=(),
                complete_replace=False,
            )
            await self._queue_report_scan_revision(
                plan, archive.seal(now, failure_code="SCAN_DISCOVERY_FAILED"),
            )
        except Exception:
            self._report_archive_failed()

    async def _wait_for_runtime_event(self, *, queue=None, deadline=None):
        self.report_revision_changed.clear()
        tasks = {
            asyncio.create_task(self.report_revision_changed.wait()),
            asyncio.create_task(self.stop_requested.wait()),
            asyncio.create_task(self.pause_requested.wait()),
            asyncio.create_task(self.coordinator.wait_for_source(self.source_version)),
        }
        incoming = asyncio.create_task(queue.get()) if queue is not None else None
        if incoming is not None:
            tasks.add(incoming)
        delay = None if deadline is None else max(0, (_as_utc(deadline)-self.now()).total_seconds())
        try:
            done, _ = await asyncio.wait(tasks, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            if incoming is not None and incoming in done:
                return incoming.result()
            return None
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_session_tick(self, window: SessionWindow) -> None:
        await self._retry_report_archive_plan()
        await self._retry_report_scan_revisions()
        deadlines = [window.close_at(self.now())]
        if self.report_pending_revisions:
            if self.report_revision_lock.locked():
                # The owner will signal completion; avoid spinning while its
                # bounded storage operation is still in flight.
                deadlines.append(self.now() + timedelta(seconds=REPORT_ARCHIVE_REVISION_FLUSH_TIMEOUT_SECONDS))
            else:
                deadlines.append(self.report_revision_retry_at or self.now())
        if self.report_pending_scan_plan is not None and self.report_archive_retry_at is not None:
            deadlines.append(self.report_archive_retry_at)
        if self.membership is not None:
            deadlines.extend(item.expires_at for item in self.membership.candidates.values()
                             if item.expires_at is not None)
        if self.pending_discovery and self.last_cycle_at is not None:
            deadlines.append(self.last_cycle_at + timedelta(seconds=self.definition.runtime.scanIntervalSeconds))
        message = await self._wait_for_runtime_event(
            queue=self.coordinator.discovery_queue(self.definition.id), deadline=min(deadlines))
        if (self.stop_requested.is_set() or self.pause_requested.is_set()
                or self.source_version != self.coordinator._source_revision):
            return
        if message is not None:
            await self._handle_discovery_message(message)
        if (self.pending_discovery and self.last_cycle_at is not None
                and self.now() >= self.last_cycle_at + timedelta(seconds=self.definition.runtime.scanIntervalSeconds)):
            pending, self.pending_discovery = self.pending_discovery, {}
            for item in pending.values():
                await self._handle_discovery_message(item, deferred=True)
        await self._expire_candidates()
        if not window.is_active(self.now()):
            await self._close_session(status="COMPLETED")
            return
        if message is not None:
            await self._persist_heartbeat()
            await self._publish_summary()

    async def _read_discovery(
        self, source_id: str, queue: asyncio.Queue[_DiscoveryMessage]
    ) -> None:
        source = next(item for item in self.definition.discoverySources if item.id == source_id)
        request = ScreenerDiscoveryRequest(
            source_key=source.catalogKey,
            instrument=source.instrument,
            location_code=source.locationCode,
            max_rows=source.maxRows,
            parameters=source.parameters,
        )
        attempt = 0
        delay = self.settings.runtime_reconnect_initial_seconds
        while True:
            stream: AsyncIterator[ScreenerSnapshot] | None = None
            try:
                stream = await self.broker.stream_discovery(request)
                async for snapshot in stream:
                    await queue.put(
                        _DiscoveryMessage(
                            kind="snapshot",
                            source_id=source_id,
                            snapshot=snapshot,
                            attempt=attempt,
                        )
                    )
                    attempt = 0
                    delay = self.settings.runtime_reconnect_initial_seconds
                raise ConnectionError("screener_runtime_discovery_stream_ended")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt += 1
                await queue.put(
                    _DiscoveryMessage(
                        kind="error",
                        source_id=source_id,
                        error=exc,
                        attempt=attempt,
                    )
                )
                if not _stream_transport_failure(exc):
                    return
                if delay:
                    await asyncio.sleep(delay)
                delay = min(
                    max(delay * 2, self.settings.runtime_reconnect_initial_seconds),
                    self.settings.runtime_reconnect_max_seconds,
                )
                await queue.put(
                    _DiscoveryMessage(kind="recovering", source_id=source_id, attempt=attempt)
                )
            finally:
                if stream is not None:
                    close = getattr(stream, "aclose", None)
                    if close is not None:
                        with suppress(Exception):
                            await close()

    async def _handle_discovery_message(self, message: _DiscoveryMessage, *, deferred: bool = False) -> None:
        source = next(
            item for item in self.definition.discoverySources if item.id == message.source_id
        )
        discovery_input = {
            "sourceId": message.source_id,
            "primaryScanCode": source.catalogKey,
            "nativeFilterOptions": source.parameters,
        }
        if message.kind == "error":
            await self._archive_discovery_failure(message.source_id)
            self.error_count += 1
            self.last_cycle_result = {
                "cycleAt": self.now().isoformat(),
                "symbols": [],
                "status": "ERROR",
                "error": _error_payload(message.error),
            }
            await self._transition(
                ScreenerRuntimeState.DEGRADED,
                summary={
                    **self._summary(),
                    "reason": "discovery_stream_error",
                    "sourceId": message.source_id,
                    "attempt": message.attempt,
                    "error": _error_payload(message.error),
                },
            )
            await self._trace(
                "DISCOVERY",
                logical_order=1,
                symbol_key=f"source:{message.source_id}",
                status="ERROR",
                input_payload=discovery_input,
                output_payload={"attempt": message.attempt},
                reason_code="screener_runtime_discovery_stream_error",
                error_payload=_error_payload(message.error),
            )
            return
        if message.kind == "recovering":
            await self._transition(
                ScreenerRuntimeState.RECOVERING,
                summary={
                    **self._summary(),
                    "reason": "discovery_stream_reconnecting",
                    "sourceId": message.source_id,
                    "attempt": message.attempt,
                },
            )
            return
        if message.snapshot is None or self.membership is None:
            return
        if message.source_observed_at is None:
            try:
                raw_time = message.snapshot.received_at
                source_time = _as_utc(raw_time)
                # The hash covers the original replace, never a refreshed cache.
                source_payload = asdict(message.snapshot)
                source_payload["received_at"] = source_time.isoformat()
                message = replace(
                    message, source_observed_at=source_time,
                    source_snapshot_id=_archive_hash(source_payload),
                    source_valid_until=(message.source_valid_until
                                        or getattr(message.snapshot, "source_valid_until", None)),
                    source_timestamp_reliable=(raw_time.tzinfo is not None and raw_time.utcoffset() is not None),
                )
            except Exception:
                # Archive serialization must not break the existing live flow.
                self._report_archive_failed()
                message = replace(message, source_observed_at=_as_utc(message.snapshot.received_at),
                                  source_snapshot_id="source-unavailable",
                                  source_timestamp_reliable=False)
        self.latest_snapshots[message.source_id] = message
        cycle_at = _as_utc(message.snapshot.received_at)
        if (
            not deferred and self.last_cycle_at is not None
            and (cycle_at - self.last_cycle_at).total_seconds()
            < self.definition.runtime.scanIntervalSeconds
        ):
            self.pending_discovery[message.source_id] = message
            return
        self.pending_discovery.pop(message.source_id, None)
        self.last_cycle_at = cycle_at
        cycle_id = _cycle_id(self.run_id, cycle_at)
        self.processing_cycle_id = cycle_id
        rows = _ranked_unique_rows(message.snapshot.rows, max_rows=source.maxRows)
        self._begin_report_scan(cycle_id, message, rows)
        duplicate_count = len(message.snapshot.rows) - len(
            {_symbol_identity(row) for row in message.snapshot.rows}
        )
        if duplicate_count:
            LOGGER.warning(
                "Duplicate contracts in Screener discovery snapshot were collapsed",
                extra={
                    "screener_id": self.definition.id,
                    "source_id": message.source_id,
                    "duplicate_count": duplicate_count,
                },
            )
        delta = self.membership.replace_source(
            message.source_id, rows, received_at=message.snapshot.received_at
        )
        self.active_result_cycle = {
            str(row["symbolKey"]): (cycle_id, cycle_at, rank)
            for rank, row in enumerate(rows, start=1)
        }
        self.projected_result_statuses = {}
        await self._trace(
            "DISCOVERY",
            logical_order=1,
            symbol_key=f"source:{message.source_id}",
            status="PASS",
            input_payload={
                **discovery_input,
                "replace": message.snapshot.replace,
            },
            output_payload={
                "rowCount": len(rows),
                "entered": list(delta.entered),
                "reentered": list(delta.reentered),
                "pendingExit": list(delta.pending_exit),
            },
        )
        secondary_sort = self.definition.secondarySort
        if secondary_sort is not None:
            sort_cycle = _PendingSortCycle(
                cycle_at=cycle_at,
                primary_ranks={
                    str(row["symbolKey"]): rank
                    for rank, row in enumerate(rows, start=1)
                },
            )
            self.pending_sort_cycles[cycle_id] = sort_cycle
            for rank, row in enumerate(rows, start=1):
                symbol_key = str(row["symbolKey"])
                candidate = self.membership.candidates[symbol_key]
                sort_value = _numeric(candidate.fields.get(secondary_sort.fieldKey))
                if sort_value is not None:
                    sort_cycle.resolved[symbol_key] = (candidate.result_status, None)
                else:
                    self.pending_result_cycles.setdefault(symbol_key, {})[cycle_id] = (
                        rank,
                        cycle_at,
                    )
            self.last_cycle_result = {
                "cycleId": cycle_id,
                "cycleAt": cycle_at.isoformat(),
                "symbols": [],
                "status": "ENRICHING",
                "secondarySort": secondary_sort.model_dump(mode="json"),
            }
        cycle_symbols: list[dict[str, Any]] = []
        for rank, row in enumerate(rows, start=1):
            symbol_key = str(row["symbolKey"])
            candidate = self.membership.candidates[symbol_key]
            status = candidate.result_status if candidate.fields else "PENDING_FIELDS"
            if secondary_sort is None and not candidate.fields:
                self.pending_result_cycles.setdefault(symbol_key, {})[cycle_id] = (
                    rank,
                    cycle_at,
                )
            # Persist the Primary Scan result immediately. Supplemental enrichment and
            # secondary sorting may append a newer projection for the same symbol/cycle,
            # but must never determine whether the screening cycle itself is retained.
            await self._record_cycle_result(
                candidate,
                cycle_id=cycle_id,
                cycle_at=cycle_at,
                rank=rank,
                primary_rank=rank,
                status=status,
                summary_visible=rank <= self.definition.runtime.resultLimit,
            )
            if secondary_sort is None and rank <= self.definition.runtime.resultLimit:
                cycle_symbols.append(
                    {
                        "symbol": candidate.symbol,
                        "symbolKey": symbol_key,
                        "rank": rank,
                        "status": status,
                        "fields": dict(candidate.fields),
                    }
                )
        # Retain the whole primary replace, including empty/pending scans, before
        # asynchronously completing any supplemental fields.
        await self._publish_report_scan(cycle_id)
        # Register every cycle projection before enrichment tasks can complete. This
        # prevents a fast async result from missing its pending cycle update.
        for symbol_key in (*delta.entered, *delta.reentered, *delta.retained):
            candidate = self.membership.candidates[symbol_key]
            if symbol_key not in self.candidate_tasks:
                await self._persist_candidate(candidate, lifecycle="ENRICHING")
                task = asyncio.create_task(
                    self._watch_candidate(candidate),
                    name=f"screener-candidate:{self.definition.id}:{symbol_key}",
                )
                self.candidate_tasks[symbol_key] = task
                task.add_done_callback(
                    lambda _task, key=symbol_key: self.candidate_tasks.pop(key, None)
                )
        if secondary_sort is None:
            self.last_cycle_result = {
                "cycleId": cycle_id,
                "cycleAt": cycle_at.isoformat(),
                "symbols": cycle_symbols,
                "status": "SUCCESS",
            }
        else:
            await self._finalize_secondary_sort_cycle(cycle_id)
        await self._publish_summary()
        for symbol_key in delta.pending_exit:
            await self._persist_candidate(
                self.membership.candidates[symbol_key], lifecycle="EXIT_PENDING"
            )
        if self.state in {
            ScreenerRuntimeState.DEGRADED,
            ScreenerRuntimeState.RECOVERING,
        }:
            await self._transition(
                ScreenerRuntimeState.RUNNING,
                summary={**self._summary(), "reason": "discovery_stream_recovered"},
            )
        self.processing_cycle_id = None

    async def _watch_candidate(self, candidate: RuntimeCandidate) -> None:
        async with self.coordinator.candidate_semaphore:
            try:
                bars, snapshot, has_news = await self._enrich(candidate)
                candidate.fields = _normalize_fields(
                    snapshot,
                    bars,
                    has_news=has_news,
                    now=self.now(),
                )
                formula_rows = build_formula_rows(
                    candidate.symbol,
                    bars,
                    current_fields=candidate.fields,
                    evaluation_at=self.now(),
                )
                candidate.fields.update(
                    _evaluate_custom_fields(self.definition, formula_rows, candidate.fields)
                )
                historical_high = _historical_high(bars, snapshot)
                if self.detector is not None and historical_high is not None:
                    self.detector.seed(candidate.symbol_key, historical_high)
                lifecycle = await self._evaluate_and_persist(
                    candidate,
                    source_sequence=0,
                    occurred_at=self.now(),
                    formula_rows=formula_rows,
                )
                await self._complete_pending_results(candidate, status=lifecycle)
                if self.price_pool is None:
                    raise RuntimeError("screener_runtime_price_pool_unavailable")
                contract_key = _contract_key(candidate.contract)
                self.candidate_contracts[contract_key] = candidate.contract
                sequence = 0
                field_retry_attempt = 0
                while candidate.expires_at is None:
                    subscription = await self.price_pool.subscribe(contract_key)
                    try:
                        async for price in subscription:
                            field_retry_attempt = 0
                            sequence += 1
                            _apply_realtime(candidate.fields, price)
                            candidate.last_seen_at = _as_utc(price.timestamp)
                            candidate.fields.update(
                                _evaluate_custom_fields(
                                    self.definition, formula_rows, candidate.fields
                                )
                            )
                            await self._evaluate_and_persist(
                                candidate,
                                source_sequence=sequence,
                                occurred_at=price.timestamp,
                                formula_rows=formula_rows,
                            )
                            if candidate.expires_at is not None:
                                break
                        if candidate.expires_at is None:
                            raise ConnectionError("screener_runtime_market_stream_ended")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        field_retry_attempt += 1
                        exhausted = (not _stream_transport_failure(exc)
                                     or field_retry_attempt >= CANDIDATE_FIELD_RETRY_ATTEMPTS)
                        lifecycle = (
                            "FILTERED"
                            if exhausted and candidate.result_status == "FILTERED"
                            else "PARTIAL_DATA"
                            if exhausted
                            else candidate.result_status
                        )
                        if lifecycle == "ERROR":
                            lifecycle = "PENDING"
                        candidate.result_status = lifecycle
                        await self._persist_candidate(candidate, lifecycle=lifecycle)
                        await self._trace(
                            "WATCH",
                            logical_order=5,
                            symbol_key=candidate.symbol_key,
                            status=lifecycle if exhausted else "PENDING",
                            input_payload={
                                "contract": candidate.contract,
                                "attempt": field_retry_attempt,
                                "maxAttempts": CANDIDATE_FIELD_RETRY_ATTEMPTS,
                            },
                            output_payload={},
                            reason_code=(
                                "screener_runtime_field_retry_exhausted"
                                if exhausted
                                else "screener_runtime_field_retry_scheduled"
                            ),
                            error_payload=_error_payload(exc),
                        )
                        if exhausted:
                            self.supplemental_error_count += 1
                            if lifecycle == "PARTIAL_DATA":
                                await self._project_active_result(
                                    candidate,
                                    status="PARTIAL_DATA",
                                    error={
                                        **_error_payload(exc),
                                        "attempts": field_retry_attempt,
                                    },
                                )
                            return
                        delay = min(
                            self.settings.runtime_reconnect_initial_seconds
                            * (2 ** (field_retry_attempt - 1)),
                            self.settings.runtime_reconnect_max_seconds,
                        )
                        await self._sleep_or_stop(delay)
                    finally:
                        await subscription.aclose()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.supplemental_error_count += 1
                candidate.result_status = "PARTIAL_DATA"
                await self._persist_candidate(candidate, lifecycle="PARTIAL_DATA")
                await self._complete_pending_results(
                    candidate,
                    status="PARTIAL_DATA",
                    error=_error_payload(exc),
                )
                await self._project_active_result(
                    candidate,
                    status="PARTIAL_DATA",
                    error=_error_payload(exc),
                )
                await self._trace(
                    "FIELDS",
                    logical_order=2,
                    symbol_key=candidate.symbol_key,
                    status="PARTIAL_DATA",
                    input_payload={"contract": candidate.contract},
                    output_payload={},
                    reason_code="screener_runtime_enrichment_failed",
                    error_payload=_error_payload(exc),
                )

    async def _record_cycle_result(
        self,
        candidate: RuntimeCandidate,
        *,
        cycle_id: str,
        cycle_at: datetime,
        rank: int,
        primary_rank: int | None = None,
        status: str,
        summary_visible: bool = True,
        error: dict[str, Any] | None = None,
    ) -> None:
        await self._trace(
            "RESULTS",
            logical_order=3,
            symbol_key=candidate.symbol_key,
            status=status,
            input_payload={
                "cycleId": cycle_id,
                "cycleAt": cycle_at.isoformat(),
                "rank": rank,
                "primaryRank": primary_rank if primary_rank is not None else rank,
                "summaryVisible": summary_visible,
            },
            output_payload={
                "symbol": candidate.symbol,
                "fields": {**candidate.fields, "reportInstrumentSpec": self.report_instrument_specs.get(candidate.symbol_key)},
                "contract": dict(candidate.contract),
                "supplementalFieldsReady": status not in {"PENDING_FIELDS", "PARTIAL_DATA"},
            },
            reason_code=("screener_result_supplemental_fields_unavailable" if error else None),
            error_payload=error,
        )
        self.projected_result_statuses[(cycle_id, candidate.symbol_key)] = status
        archive = self.report_scan_cycles.get(cycle_id)
        if archive is not None:
            try:
                archive.update(symbol_key=candidate.symbol_key, status=status, fields={
                    **candidate.fields,
                    "reportInstrumentSpec": self.report_instrument_specs.get(candidate.symbol_key),
                })
                if archive.ready and not archive.secondary_sort_pending:
                    await self._publish_report_scan(cycle_id)
            except Exception:
                self._report_archive_failed()

    async def _project_active_result(
        self,
        candidate: RuntimeCandidate,
        *,
        status: str,
        error: dict[str, Any] | None = None,
    ) -> None:
        active = self.active_result_cycle.get(candidate.symbol_key)
        if active is None:
            return
        cycle_id, cycle_at, rank = active
        if cycle_id in self.pending_result_cycles.get(candidate.symbol_key, {}):
            return
        if cycle_id in self.pending_sort_cycles:
            return
        if self.projected_result_statuses.get((cycle_id, candidate.symbol_key)) == status:
            return
        await self._record_cycle_result(
            candidate,
            cycle_id=cycle_id,
            cycle_at=cycle_at,
            rank=rank,
            primary_rank=rank,
            status=status,
            summary_visible=rank <= self.definition.runtime.resultLimit,
            error=error,
        )
        if self.last_cycle_result and self.last_cycle_result.get("cycleId") == cycle_id:
            for item in self.last_cycle_result.get("symbols", []):
                if item.get("symbolKey") != candidate.symbol_key:
                    continue
                item["status"] = status
                item["fields"] = dict(candidate.fields)
                if error:
                    item["error"] = error
                else:
                    item.pop("error", None)
                await self._publish_summary()
                break

    async def _complete_pending_results(
        self,
        candidate: RuntimeCandidate,
        *,
        status: str,
        error: dict[str, Any] | None = None,
    ) -> None:
        pending = self.pending_result_cycles.pop(candidate.symbol_key, {})
        summary_changed = False
        sort_cycles: set[str] = set()
        for cycle_id, (rank, cycle_at) in pending.items():
            sort_cycle = self.pending_sort_cycles.get(cycle_id)
            if sort_cycle is not None:
                sort_cycle.resolved[candidate.symbol_key] = (status, error)
                sort_cycles.add(cycle_id)
                continue
            await self._record_cycle_result(
                candidate,
                cycle_id=cycle_id,
                cycle_at=cycle_at,
                rank=rank,
                status=status,
                summary_visible=rank <= self.definition.runtime.resultLimit,
                error=error,
            )
            if self.last_cycle_result and self.last_cycle_result.get("cycleId") == cycle_id:
                for item in self.last_cycle_result.get("symbols", []):
                    if item.get("symbolKey") != candidate.symbol_key:
                        continue
                    item["status"] = status
                    item["fields"] = dict(candidate.fields)
                    if error:
                        item["error"] = error
                    summary_changed = True
                    break
        for cycle_id in sort_cycles:
            await self._finalize_secondary_sort_cycle(cycle_id)
        if summary_changed:
            await self._publish_summary()

    async def _finalize_secondary_sort_cycle(self, cycle_id: str) -> None:
        cycle = self.pending_sort_cycles.get(cycle_id)
        secondary_sort = self.definition.secondarySort
        if cycle is None or secondary_sort is None or self.membership is None:
            return
        if not set(cycle.primary_ranks).issubset(cycle.resolved):
            return
        candidates = [
            self.membership.candidates[symbol_key]
            for symbol_key in cycle.primary_ranks
            if symbol_key in self.membership.candidates
        ]

        def sort_key(candidate: RuntimeCandidate) -> tuple[bool, float, int]:
            value = _numeric(candidate.fields.get(secondary_sort.fieldKey))
            primary_rank = cycle.primary_ranks[candidate.symbol_key]
            if value is None:
                return True, 0.0, primary_rank
            ordered_value = -value if secondary_sort.direction == "DESC" else value
            return False, ordered_value, primary_rank

        ordered = sorted(candidates, key=sort_key)
        symbols: list[dict[str, Any]] = []
        visible_rank = 0
        for rank, candidate in enumerate(ordered, start=1):
            status, error = cycle.resolved[candidate.symbol_key]
            candidate_visible = status in {
                "PENDING_FIELDS",
                "PENDING",
                "PARTIAL_DATA",
                "WATCHING",
                "ERROR",
            }
            if candidate_visible:
                visible_rank += 1
            projected_rank = visible_rank if candidate_visible else rank
            summary_visible = (
                candidate_visible and visible_rank <= self.definition.runtime.resultLimit
            )
            self.active_result_cycle[candidate.symbol_key] = (
                cycle_id,
                cycle.cycle_at,
                projected_rank,
            )
            await self._record_cycle_result(
                candidate,
                cycle_id=cycle_id,
                cycle_at=cycle.cycle_at,
                rank=projected_rank,
                primary_rank=cycle.primary_ranks[candidate.symbol_key],
                status=status,
                summary_visible=summary_visible,
                error=error,
            )
            if summary_visible:
                symbols.append(
                    {
                        "symbol": candidate.symbol,
                        "symbolKey": candidate.symbol_key,
                        "rank": projected_rank,
                        "primaryRank": cycle.primary_ranks[candidate.symbol_key],
                        "status": status,
                        "fields": dict(candidate.fields),
                        **({"error": error} if error else {}),
                    }
                )
        if self.last_cycle_result and self.last_cycle_result.get("cycleId") == cycle_id:
            self.last_cycle_result = {
                "cycleId": cycle_id,
                "cycleAt": cycle.cycle_at.isoformat(),
                "symbols": symbols,
                "status": "SUCCESS",
                "secondarySort": secondary_sort.model_dump(mode="json"),
            }
        self.pending_sort_cycles.pop(cycle_id, None)
        archive = self.report_scan_cycles.get(cycle_id)
        if archive is not None:
            # Use full, unique ranks for archive rows. The live UI's visible rank
            # may repeat for filtered candidates and is not a complete ordering.
            archive.order = tuple(candidate.symbol_key for candidate in ordered)
            archive.secondary_sort_pending = False
            await self._publish_report_scan(cycle_id)
        await self._publish_summary()

    async def _enrich(
        self, candidate: RuntimeCandidate
    ) -> tuple[list[HistoricalBar], dict[str, Any], bool | None]:
        if self.history_semaphore is None:
            raise RuntimeError("screener_runtime_history_limiter_unavailable")

        async def history_factory() -> list[HistoricalBar]:
            try:
                async with self.history_semaphore:
                    # Historical bars are supplemental for a candidate.  A
                    # slow/paced IB history request must not hold the quote
                    # fields (price/bid/ask/high/volume) hostage indefinitely.
                    # Preview already uses a bounded stage budget; apply the
                    # same bounded wait to the live candidate path.
                    history_timeout = min(
                        5.0,
                        max(1.0, float(self.settings.preview_stage_timeout_seconds)),
                    )
                    return await asyncio.wait_for(
                        self.broker.historical_bars(
                            candidate.contract,
                            duration="35 D",
                            bar_size="5 mins",
                            what_to_show="TRADES",
                            use_rth=False,
                        ),
                        timeout=history_timeout,
                    )
            except Exception as exc:
                LOGGER.warning(
                    "Candidate historical enrichment unavailable; preserving quote fields",
                    extra={
                        "screener_id": self.definition.id,
                        "symbol_key": candidate.symbol_key,
                        "error": str(exc) or type(exc).__name__,
                    },
                )
                return []

        bars_task = history_factory()
        wants_float = any(field.key == "float_shares" for field in self.definition.fields) or any(
            any(key.startswith("floatShares") for key in source.parameters)
            for source in self.definition.discoverySources
        )

        async def market_snapshot() -> dict[str, Any]:
            try:
                # A quote snapshot is supplemental. A broker that cannot return
                # it must not keep the candidate in an unfinished state; the
                # realtime price stream below can still supply the fields.
                return await asyncio.wait_for(
                    self.broker.market_snapshot(
                        candidate.contract,
                        generic_tick_list="233,258" if wants_float else "233",
                        snapshot_timeout=min(
                            5.0,
                            max(1.0, float(self.settings.preview_stage_timeout_seconds)),
                        ),
                    ),
                    timeout=min(
                        5.0,
                        max(1.0, float(self.settings.preview_stage_timeout_seconds)),
                    ),
                )
            except Exception as exc:
                LOGGER.warning(
                    "Candidate market snapshot unavailable; continuing with realtime enrichment",
                    extra={
                        "screener_id": self.definition.id,
                        "symbol_key": candidate.symbol_key,
                        "error": str(exc) or type(exc).__name__,
                    },
                )
                return {}

        snapshot_task = market_snapshot()

        async def classification_fields() -> dict[str, Any]:
            self.report_instrument_specs[candidate.symbol_key] = None
            try:
                details = await asyncio.wait_for(
                    self.broker.contract_details(candidate.contract),
                    timeout=min(
                        5.0,
                        max(1.0, float(self.settings.preview_stage_timeout_seconds)),
                    ),
                )
                try:
                    self.report_instrument_specs[candidate.symbol_key] = report_instrument_spec(
                        details, contract=candidate.contract, observed_at=self.now(),
                    )
                except Exception:
                    # Report evidence extraction is isolated from live fields.
                    self._report_archive_failed()
                return normalize_ib_classification(
                    details, contract_id=_contract_id(candidate.contract)
                )
            except Exception:
                # Classification is display metadata and must not prevent a
                # candidate from being evaluated against its trading filters.
                LOGGER.info(
                    "IB candidate classification unavailable",
                    extra={
                        "screener_id": self.definition.id,
                        "symbol_key": candidate.symbol_key,
                    },
                )
                return {}

        bars, snapshot, classification = await asyncio.gather(
            bars_task, snapshot_task, classification_fields()
        )
        snapshot = {**snapshot, **classification}
        optional_timeout = min(
            5.0,
            max(1.0, float(self.settings.preview_stage_timeout_seconds)),
        )

        async def float_shares() -> float | None:
            if not wants_float or float_shares_from_snapshot(snapshot) is not None:
                return None
            try:
                report = await asyncio.wait_for(
                    self.broker.fundamental_report(
                        candidate.contract, report_type="ReportSnapshot"
                    ),
                    timeout=optional_timeout,
                )
                return float_shares_from_fundamental_report(report)
            except Exception:
                # Float is supplemental. Preserve the other candidate fields
                # when the current IB account lacks Reuters fundamentals.
                LOGGER.info(
                    "IB float-shares enrichment unavailable",
                    extra={
                        "screener_id": self.definition.id,
                        "symbol_key": candidate.symbol_key,
                    },
                )
                return None

        wants_news = any(field.key == "has_news" for field in self.definition.fields)
        contract_id = candidate.contract.get("conId")

        async def news_flag() -> bool | None:
            if not wants_news or not contract_id:
                return None

            async def load() -> bool | None:
                providers = await self.coordinator.news_provider_codes()
                if not providers:
                    return None
                end_at = self.now()
                news = await self.broker.historical_news(
                    BrokerHistoricalNewsRequest(
                        contract_id=int(contract_id),
                        provider_codes=providers,
                        start_at=end_at - timedelta(days=3),
                        end_at=end_at,
                        limit=100,
                    )
                )
                return bool(news)

            try:
                return await asyncio.wait_for(load(), timeout=optional_timeout)
            except Exception as exc:
                # News is an independent supplemental field. A provider or
                # history timeout must not discard quote/history fields that
                # have already been fetched for this Candidate occurrence.
                LOGGER.warning(
                    "Candidate news enrichment unavailable; preserving other fields",
                    extra={
                        "screener_id": self.definition.id,
                        "symbol_key": candidate.symbol_key,
                        "error": str(exc) or type(exc).__name__,
                    },
                )
                return None

        fetched_float, has_news = await asyncio.gather(float_shares(), news_flag())
        if fetched_float is not None:
            snapshot = {**snapshot, "float_shares": fetched_float}
        await self._trace(
            "FIELDS",
            logical_order=2,
            symbol_key=candidate.symbol_key,
            status="PASS",
            input_payload={"contract": candidate.contract},
            output_payload={
                "barCount": len(bars),
                "hasNews": has_news,
                "snapshotFields": sorted(snapshot),
            },
        )
        return list(bars), dict(snapshot), has_news

    async def _evaluate_and_persist(
        self,
        candidate: RuntimeCandidate,
        *,
        source_sequence: int,
        occurred_at: datetime,
        formula_rows: list[dict[str, Any]],
    ) -> str:
        evaluation = evaluate_filters(
            candidate.fields,
            tuple(item.model_dump(mode="json") for item in self.definition.filters),
        )
        lifecycle = {
            EvaluationStatus.PASS: "WATCHING",
            EvaluationStatus.FAIL: "FILTERED",
            EvaluationStatus.PENDING: "PENDING",
            EvaluationStatus.ERROR: "ERROR",
        }[evaluation.status]
        candidate.result_status = lifecycle
        await self._persist_candidate(candidate, lifecycle=lifecycle)
        await self._trace(
            "FILTERS",
            logical_order=4,
            symbol_key=candidate.symbol_key,
            status=evaluation.status.value,
            input_payload={"fields": candidate.fields},
            output_payload={"conditions": list(evaluation.conditions)},
            reason_code=evaluation.code,
        )
        await self._project_active_result(candidate, status=lifecycle)
        if evaluation.status is not EvaluationStatus.PASS:
            return lifecycle
        await self._publish_qualified_candidate(candidate, occurred_at=occurred_at)
        if self.detector is None:
            return lifecycle
        update = self.detector.update(
            candidate.symbol_key,
            price=_numeric(candidate.fields.get("price")),
            occurred_at=occurred_at,
            source_sequence=source_sequence,
        )
        await self._trace(
            "DETECT",
            logical_order=6,
            symbol_key=candidate.symbol_key,
            status=update.status.value,
            input_payload={
                "price": candidate.fields.get("price"),
                "sourceSequence": source_sequence,
            },
            output_payload={"eventId": update.event.event_id if update.event else None},
            reason_code=update.code,
        )
        if update.event is None or self.run_id is None:
            return lifecycle
        event = update.event
        payload = {
            "schemaVersion": "screener.event.v1",
            "eventId": event.event_id,
            "eventType": "NEW_HIGH_OF_DAY",
            "screenerId": self.definition.id,
            "runId": self.run_id,
            "symbolKey": candidate.symbol_key,
            "symbol": candidate.symbol,
            "previousHigh": event.previous_high,
            "currentHigh": event.current_high,
            "price": event.price,
            "sourceSequence": event.source_sequence,
            "detectorVersion": event.detector_version,
            "occurredAt": event.occurred_at.isoformat(),
            "fields": candidate.fields,
        }
        inserted = await self.repository.create_screener_event(
            self.definition.id,
            run_id=self.run_id,
            event_id=event.event_id,
            symbol_key=candidate.symbol_key,
            event_type="NEW_HIGH_OF_DAY",
            payload=_bounded_payload(payload, self.settings.runtime_trace_payload_bytes),
            occurred_at=event.occurred_at,
        )
        if inserted:
            self.event_count += 1
            self.last_event = payload
            await self._trace(
                "EVENT",
                logical_order=7,
                symbol_key=candidate.symbol_key,
                status="EVENT",
                input_payload={"detector": self.plan.detector},
                output_payload=payload,
            )
            await self._publish("screener.runtime.event", payload)
            if self.coordinator.action_coordinator is not None:
                try:
                    actions = await self.coordinator.action_coordinator.handle_event(
                        self.definition, payload
                    )
                    await self._trace(
                        "ACT",
                        logical_order=8,
                        symbol_key=candidate.symbol_key,
                        status="PASS",
                        input_payload={"eventId": event.event_id},
                        output_payload={
                            "actions": [
                                {
                                    "actionId": item.get("action_id"),
                                    "type": item.get("action_type"),
                                    "status": item.get("status"),
                                }
                                for item in actions
                            ]
                        },
                    )
                except Exception as exc:  # actions must not terminate the scanner
                    LOGGER.warning(
                        "Screener event action scheduling failed",
                        extra={
                            "screener_id": self.definition.id,
                            "event_id": event.event_id,
                        },
                        exc_info=True,
                    )
                    await self._trace(
                        "ACT",
                        logical_order=8,
                        symbol_key=candidate.symbol_key,
                        status="ERROR",
                        input_payload={"eventId": event.event_id},
                        output_payload={},
                        reason_code="screener_action_scheduling_failed",
                        error_payload=_error_payload(exc),
                    )
        return lifecycle

    async def _expire_candidates(self) -> None:
        if self.membership is None:
            return
        for candidate in self.membership.expire(self.now()):
            task = self.candidate_tasks.pop(candidate.symbol_key, None)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await self._complete_pending_results(
                candidate,
                status="PARTIAL_DATA",
                error={"code": "screener_candidate_ttl_expired_before_enrichment_completed"},
            )
            if self.detector is not None:
                self.detector.remove(candidate.symbol_key)
            self.candidate_contracts.pop(_contract_key(candidate.contract), None)
            await self.repository.delete_runtime_candidate(
                self.definition.id, symbol_key=candidate.symbol_key
            )
            await self._trace(
                "LIFECYCLE",
                logical_order=8,
                symbol_key=candidate.symbol_key,
                status="EXITED",
                input_payload={"expiresAt": _iso(candidate.expires_at)},
                output_payload={},
                reason_code="screener_candidate_ttl_expired",
            )

    async def _persist_candidate(self, candidate: RuntimeCandidate, *, lifecycle: str) -> None:
        if self.run_id is None:
            return
        await self.repository.upsert_runtime_candidate(
            self.definition.id,
            run_id=self.run_id,
            symbol_key=candidate.symbol_key,
            symbol=candidate.symbol,
            lifecycle=lifecycle,
            fields=_bounded_payload(candidate.fields, self.settings.runtime_trace_payload_bytes),
            discovery={
                "sourceRanks": candidate.source_ranks,
                # Preserve the contract used for the candidate-time enrichment
                # so fields remain attributable to this screening cycle.
                "contract": candidate.contract,
            },
            last_seen_at=candidate.last_seen_at,
            expires_at=candidate.expires_at,
        )

    async def _publish_qualified_candidate(
        self, candidate: RuntimeCandidate, *, occurred_at: datetime
    ) -> None:
        if self.run_id is None or candidate.symbol_key in self.qualified_candidate_ids:
            return
        self.qualified_candidate_ids.add(candidate.symbol_key)
        candidate_id = hashlib.sha256(
            f"{self.definition.id}:{self.definition.revision}:{self.run_id}:{candidate.symbol_key}".encode()
        ).hexdigest()[:32]
        event = {
            "schemaVersion": "screeners.one-shot-candidate.v1",
            "eventId": f"qualified-{candidate_id}",
            "candidateId": candidate_id,
            "screenerId": self.definition.id,
            "screenerRevision": self.definition.revision,
            "symbol": candidate.symbol,
            "symbolKey": candidate.symbol_key,
            "qualifiedAt": occurred_at.isoformat(),
            "selectionRank": min(candidate.source_ranks.values(), default=0),
            "snapshotVersion": 1,
            "contract": dict(candidate.contract),
            "fields": _bounded_payload(candidate.fields, self.settings.runtime_trace_payload_bytes),
        }
        if self.coordinator.redis is not None:
            await self.coordinator.redis.publish(
                "screeners:one-shot:candidates", _canonical_json(event)
            )
        await self._publish("screener.candidate.qualified", event)

    async def _close_session(self, *, status: str | None) -> None:
        tasks = (*self.discovery_tasks.values(), *self.candidate_tasks.values())
        self.discovery_tasks.clear()
        self.candidate_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        if self.membership is not None:
            for candidate in tuple(self.membership.candidates.values()):
                if candidate.symbol_key not in self.pending_result_cycles:
                    continue
                await self._complete_pending_results(
                    candidate,
                    status="PARTIAL_DATA",
                    error={"code": "screener_session_closed_before_enrichment_completed"},
                )
        if self.price_pool is not None:
            await self.price_pool.close()
            self.price_pool = None
        self.history_semaphore = None
        if status is not None and self.run_id is not None:
            await self.repository.finish_session_run(
                self.run_id, status=status, counts=self._summary()
            )
        self.current_session = None
        self.run_id = None
        self.membership = None
        self.detector = None
        self.candidate_contracts.clear()
        self.pending_result_cycles.clear()
        self.pending_sort_cycles.clear()
        self.active_result_cycle.clear()
        self.projected_result_statuses.clear()
        self.last_cycle_at = None
        self.processing_cycle_id = None
        self.latest_snapshots.clear()
        self.pending_discovery.clear()
        self.report_scan_cycles.clear()
        self.report_pending_revisions.clear()
        self.report_revision_changed.clear()
        self.report_revision_retry_at = None
        self.report_revision_retry_delay_seconds = REPORT_ARCHIVE_REVISION_RETRY_INITIAL_SECONDS
        self.report_instrument_specs.clear()
        self.report_scan_plan = None
        self.report_pending_scan_plan = None
        self.report_archive_retry_at = None
        self.report_archive_retry_delay_seconds = REPORT_ARCHIVE_PLAN_RETRY_INITIAL_SECONDS
        self.coordinator.clear_discovery_queue(self.definition.id)

    async def _adapter_matches_binding(self) -> bool:
        try:
            manifest = await self.broker.manifest()
        except Exception:
            return False
        binding = self.definition.adapterBinding
        return (
            str(manifest.get("adapter_id") or "") == binding.adapterId
            and str(manifest.get("environment") or "").upper() == binding.environment.upper()
            and str(
                (manifest.get("capabilities") or {})
                .get("native", {})
                .get("screener", {})
                .get("provider")
                if isinstance(manifest.get("capabilities"), Mapping)
                else ""
            )
            == binding.provider
        )

    async def _transition(
        self,
        state: ScreenerRuntimeState,
        *,
        summary: dict[str, Any],
        stream_handles: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> None:
        expected = frozenset({self.state.value})
        if state is self.state:
            expected = frozenset({state.value})
        normalized_summary = {**summary, "state": state.value}
        record = await self.repository.transition_runtime(
            self.definition.id,
            expected_states=expected,
            state=state.value,
            session_date=self.current_session,
            stream_handles=stream_handles
            or {
                "discovery": sorted(self.discovery_tasks),
                "market": sorted(self.candidate_contracts),
            },
            summary=_bounded_payload(normalized_summary, self.settings.runtime_trace_payload_bytes),
            enabled=enabled,
        )
        self.state = ScreenerRuntimeState(str(record.get("state") or state.value))
        changed, self.state_changed = self.state_changed, asyncio.Event()
        changed.set()
        await self._publish_summary()

    async def _persist_heartbeat(self) -> None:
        await self._transition(self.state, summary=self._summary())

    async def _trace(
        self,
        stage_key: str,
        *,
        logical_order: int,
        symbol_key: str,
        status: str,
        input_payload: dict[str, Any],
        output_payload: dict[str, Any],
        reason_code: str | None = None,
        error_payload: dict[str, Any] | None = None,
    ) -> None:
        if self.run_id is None:
            return
        occurred_at = self.now()
        bounded_input = _bounded_payload(input_payload, self.settings.runtime_trace_payload_bytes)
        bounded_output = _bounded_payload(output_payload, self.settings.runtime_trace_payload_bytes)
        bounded_error = (
            _bounded_payload(error_payload, self.settings.runtime_trace_payload_bytes)
            if error_payload
            else None
        )
        await self.repository.append_runtime_trace(
            self.run_id,
            stage_key=stage_key,
            logical_order=logical_order,
            symbol_key=symbol_key,
            status=status,
            input_payload=bounded_input,
            output_payload=bounded_output,
            reason_code=reason_code,
            error_payload=bounded_error,
            occurred_at=occurred_at,
        )
        await self._publish(
            "screener.runtime.trace",
            {
                "stage": stage_key,
                "symbolKey": symbol_key,
                "status": status,
                "input": bounded_input,
                "output": bounded_output,
                "reasonCode": reason_code,
                "error": bounded_error,
            },
        )

    def _summary(self) -> dict[str, Any]:
        candidates = tuple(self.membership.candidates.values()) if self.membership else ()
        active = tuple(item for item in candidates if item.expires_at is None)
        return {
            "state": self.state.value,
            "sessionDate": self.current_session.isoformat() if self.current_session else None,
            "runId": self.run_id,
            "candidateCount": len(active),
            "pendingExitCount": len(candidates) - len(active),
            "marketStreamCount": len(self.candidate_contracts),
            "eventCount": self.event_count,
            "errorCount": self.error_count,
            "supplementalErrorCount": self.supplemental_error_count,
            "reportArchiveErrorCount": self.report_archive_error_count,
            "lastEvent": self.last_event,
            "lastCycleResult": self.last_cycle_result,
            "updatedAt": self.now().isoformat(),
        }

    async def _publish_summary(self) -> None:
        summary = self._summary()
        semantic_summary = {key: value for key, value in summary.items() if key != "updatedAt"}
        digest = hashlib.sha256(_canonical_json(semantic_summary).encode()).hexdigest()
        if digest == self.last_summary_hash:
            return
        self.last_summary_hash = digest
        await self._publish("screener.runtime.summary", summary, summary_channel=True)

    async def _notify_cycle_failure(self, cycle_id: str, error: dict[str, Any]) -> None:
        redis = self.coordinator.redis
        if redis is None:
            return
        channels = (
            ("browser", self.definition.actions.browserNotification),
            ("telegram", self.definition.actions.telegramNotification),
        )
        for channel, enabled in channels:
            if not enabled:
                continue
            await redis.publish(
                "screeners.notification.request",
                _canonical_json({
                    "schemaVersion": "screeners.notification-request.v1",
                    "actionId": f"runtime-failure:{cycle_id}:{channel}",
                    "idempotencyKey": f"runtime-failure:{cycle_id}:{channel}",
                    "eventId": f"runtime-failure:{cycle_id}",
                    "channel": channel,
                    "title": "Screener run failed",
                    "message": f"{self.definition.name}: {error['code']}",
                    "payload": {
                        "screenerId": self.definition.id,
                        "cycleId": cycle_id,
                        "error": {"code": error["code"], "type": error.get("type")},
                    },
                }),
            )

    async def _publish(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        summary_channel: bool = False,
    ) -> None:
        redis = self.coordinator.redis
        if redis is None:
            return
        envelope = {
            "schemaVersion": "screener.runtime-event.v1",
            "eventType": event_type,
            "screenerId": self.definition.id,
            "revision": self.definition.revision,
            "runId": self.run_id,
            "occurredAt": self.now().isoformat(),
            "payload": _bounded_payload(payload, self.settings.runtime_trace_payload_bytes),
        }
        channel = (
            "screeners:runtime:summaries"
            if summary_channel
            else _runtime_event_channel(self.definition.id)
        )
        await redis.publish(channel, _canonical_json(envelope))

    async def _wait_until_resumed_or_stopped(self) -> None:
        self.resume_requested.clear()
        resume = asyncio.create_task(self.resume_requested.wait())
        stop = asyncio.create_task(self.stop_requested.wait())
        done, pending = await asyncio.wait({resume, stop}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in pending:
            with suppress(asyncio.CancelledError):
                await task
        if resume in done and resume.result():
            self.source_version = -1
            self.pause_requested.clear()
            self.pause_applied.clear()
            await self._transition(
                ScreenerRuntimeState.PREPARING,
                summary={**self._summary(), "reason": "manual_resume"},
            )
            self.resume_applied.set()

    async def _sleep_or_stop(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stop_requested.wait(), timeout=seconds)


class RuntimeCoordinator:
    """Owns live Definition workers and keeps persisted state authoritative."""

    def __init__(
        self,
        *,
        settings: ScreenersSettings,
        repository: ScreenersRepository,
        broker_runner: ScreenersBrokerRunnerClient,
        redis: RuntimeRedis | None,
        action_coordinator: "ScreenerActionCoordinator | None" = None,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.broker_runner = broker_runner
        self.redis = redis
        self.action_coordinator = action_coordinator
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.candidate_semaphore = asyncio.Semaphore(settings.runtime_candidate_concurrency)
        self._workers: dict[str, _Worker] = {}
        self._retry_jobs: dict[str, asyncio.Task[None]] = {}
        self._discovery_queues: dict[str, asyncio.Queue[_DiscoveryMessage]] = {}
        self._lock = asyncio.Lock()
        self._news_codes: tuple[str, ...] | None = None
        self._source_revision = 0
        self._source_changed = asyncio.Event()
        self._source_task = None


    def notify_source_change(self) -> None:
        self._source_revision += 1
        changed, self._source_changed = self._source_changed, asyncio.Event()
        changed.set()

    async def wait_for_source(self, version: int) -> None:
        while self._source_revision == version:
            changed = self._source_changed
            if self._source_revision != version:
                return
            await changed.wait()

    def start_source_events(self, signals) -> None:
        if self._source_task is not None and not self._source_task.done():
            return
        from ati_shared_sdk.common.change_workers import run_change_worker
        async def changed(_subjects):
            self.notify_source_change()
        self._source_task = asyncio.create_task(run_change_worker(
            signals, changed, topics={"runner.options.context", "runner.connection"},
            registry_services={"broker-runner"}, logger=LOGGER), name="screener-runtime-sources")

    async def start(
        self,
        *,
        definition: ScreenerDefinition,
        plan: CompiledScreenerPlan,
    ) -> RuntimeControlResult:
        if not self.settings.runtime_enabled:
            raise RuntimeError("screener_runtime_disabled")
        async with self._lock:
            existing = self._workers.get(definition.id)
            if existing is not None and existing.task is not None and not existing.task.done():
                raise RuntimeError("screener_runtime_already_active")
            await self.repository.prepare_runtime(
                definition.id,
                revision=definition.revision,
                summary={"reason": "start_requested", "candidateCount": 0},
                max_active_definitions=self.settings.runtime_max_active_definitions,
            )
            retry = self._retry_jobs.pop(definition.id, None)
            if retry is not None:
                retry.cancel()
            worker = _Worker(self, definition, plan)
            self._workers[definition.id] = worker
            worker.task = asyncio.create_task(
                worker.run(), name=f"screener-runtime:{definition.id}"
            )
            worker.task.add_done_callback(
                lambda task, key=definition.id: self._worker_done(key, task)
            )
        return self._result(definition.id, worker)

    async def recover(
        self,
        *,
        definition_loader: DefinitionLoader,
    ) -> dict[str, int]:
        records = await self.repository.recoverable_runtimes()
        recovered = 0
        failed = 0
        for record in records:
            screener_id = str(record["screener_id"])
            try:
                definition, plan = await definition_loader(screener_id)
                await self.repository.transition_runtime(
                    screener_id,
                    expected_states=frozenset({str(record["state"])}),
                    state=ScreenerRuntimeState.RECOVERING.value,
                    session_date=record.get("session_date"),
                    stream_handles={},
                    summary={
                        **dict(record.get("summary") or {}),
                        "reason": "process_restart_recovery",
                    },
                )
                worker = _Worker(
                    self,
                    definition,
                    plan,
                    state=ScreenerRuntimeState.RECOVERING,
                    event_count=int((record.get("summary") or {}).get("eventCount") or 0),
                    error_count=int((record.get("summary") or {}).get("errorCount") or 0),
                    last_event=(record.get("summary") or {}).get("lastEvent"),
                )
                self._workers[screener_id] = worker
                worker.task = asyncio.create_task(
                    worker.run(), name=f"screener-runtime-recovery:{screener_id}"
                )
                worker.task.add_done_callback(
                    lambda task, key=screener_id: self._worker_done(key, task)
                )
                recovered += 1
            except Exception as exc:
                failed += 1
                LOGGER.exception(
                    "Screener runtime recovery failed",
                    extra={"screener_id": screener_id},
                )
                with suppress(Exception):
                    await self.repository.transition_runtime(
                        screener_id,
                        expected_states=frozenset(
                            {
                                str(record["state"]),
                                ScreenerRuntimeState.RECOVERING.value,
                            }
                        ),
                        state=ScreenerRuntimeState.ERROR.value,
                        session_date=record.get("session_date"),
                        stream_handles={},
                        summary={
                            "reason": "process_restart_recovery_failed",
                            "error": _error_payload(exc),
                        },
                    )
        return {"recovered": recovered, "failed": failed}

    async def pause(self, screener_id: str) -> RuntimeControlResult:
        worker = self._require_worker(screener_id)
        if worker.pause_applied.is_set():
            raise RuntimeError("screener_runtime_already_paused")
        worker.pause_applied.clear()
        worker.pause_requested.set()
        await self._wait_for_event(worker, worker.pause_applied)
        return self._result(screener_id, worker)

    async def resume(self, screener_id: str) -> RuntimeControlResult:
        worker = self._require_worker(screener_id)
        if not worker.pause_applied.is_set():
            raise RuntimeError("screener_runtime_not_paused")
        worker.resume_applied.clear()
        worker.resume_requested.set()
        await self._wait_for_event(worker, worker.resume_applied)
        return self._result(screener_id, worker)

    async def stop(self, screener_id: str) -> RuntimeControlResult:
        retry = self._retry_jobs.pop(screener_id, None)
        if retry is not None:
            retry.cancel()
            with suppress(asyncio.CancelledError):
                await retry
        worker = self._workers.get(screener_id)
        if worker is None or worker.task is None or worker.task.done():
            persisted = await self.repository.runtime_state(screener_id)
            current_state = str(persisted["state"])
            if current_state != ScreenerRuntimeState.STOPPED.value or bool(persisted["enabled"]):
                persisted = await self.repository.transition_runtime(
                    screener_id,
                    expected_states=frozenset({current_state}),
                    state=ScreenerRuntimeState.STOPPED.value,
                    session_date=None,
                    stream_handles={},
                    summary={
                        **dict(persisted.get("summary") or {}),
                        "reason": "manual_stop",
                    },
                    enabled=False,
                )
            return RuntimeControlResult(
                screenerId=screener_id,
                state=str(persisted["state"]),
                enabled=bool(persisted["enabled"]),
                eventChannel=_runtime_event_channel(screener_id),
            )
        worker.explicit_stop = True
        worker.stop_requested.set()
        worker.resume_requested.set()
        task = worker.task
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        state = await self.repository.runtime_state(screener_id)
        return RuntimeControlResult(
            screenerId=screener_id,
            state=str(state["state"]),
            enabled=bool(state["enabled"]),
            eventChannel=_runtime_event_channel(screener_id),
        )

    async def close(self) -> None:
        if self._source_task is not None:
            self._source_task.cancel()
            await asyncio.gather(self._source_task, return_exceptions=True)
            self._source_task = None
        retries = tuple(self._retry_jobs.values())
        self._retry_jobs.clear()
        for retry in retries:
            retry.cancel()
        if retries:
            await asyncio.gather(*retries, return_exceptions=True)
        workers = tuple(self._workers.values())
        for worker in workers:
            if worker.task is not None:
                worker.task.cancel()
        for worker in workers:
            if worker.task is not None:
                with suppress(asyncio.CancelledError):
                    await worker.task
        self._workers.clear()
        self._discovery_queues.clear()

    def discovery_queue(self, screener_id: str) -> asyncio.Queue[_DiscoveryMessage]:
        return self._discovery_queues.setdefault(screener_id, asyncio.Queue(maxsize=32))

    def clear_discovery_queue(self, screener_id: str) -> None:
        self._discovery_queues.pop(screener_id, None)

    async def news_provider_codes(self) -> tuple[str, ...]:
        if self._news_codes is None:
            self._news_codes = await self.broker_runner.news_provider_codes()
        return self._news_codes

    def _require_worker(self, screener_id: str) -> _Worker:
        worker = self._workers.get(screener_id)
        if worker is None or worker.task is None or worker.task.done():
            raise RuntimeError("screener_runtime_not_active")
        return worker

    async def _wait_for_state(
        self,
        worker: _Worker,
        expected: set[ScreenerRuntimeState],
        *,
        timeout: float = 5.0,
    ) -> None:
        try:
            async with asyncio.timeout(timeout):
                while worker.state not in expected:
                    changed = worker.state_changed
                    if worker.task is not None and worker.task.done():
                        await worker.task
                        raise RuntimeError("screener_runtime_worker_stopped")
                    waiter = asyncio.create_task(changed.wait())
                    try:
                        targets = {waiter}
                        if worker.task is not None:
                            targets.add(worker.task)
                        await asyncio.wait(targets, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        waiter.cancel()
                        await asyncio.gather(waiter, return_exceptions=True)
        except TimeoutError as exc:
            raise RuntimeError("screener_runtime_transition_timeout") from exc

    async def _wait_for_event(
        self,
        worker: _Worker,
        event: asyncio.Event,
        *,
        timeout: float = 5.0,
    ) -> None:
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            if worker.task is not None and worker.task.done():
                await worker.task
                raise RuntimeError("screener_runtime_worker_stopped") from exc
            raise RuntimeError("screener_runtime_transition_timeout") from exc

    def _result(self, screener_id: str, worker: _Worker) -> RuntimeControlResult:
        return RuntimeControlResult(
            screenerId=screener_id,
            state=worker.state.value,
            enabled=worker.state is not ScreenerRuntimeState.STOPPED,
            eventChannel=_runtime_event_channel(screener_id),
        )

    def _worker_done(self, screener_id: str, task: asyncio.Task[None]) -> None:
        worker = self._workers.get(screener_id)
        if worker is None or worker.task is not task:
            return
        self._workers.pop(screener_id, None)
        if not task.cancelled() and task.exception() is not None:
            LOGGER.error(
                "Screener runtime worker cleanup failed",
                extra={"screener_id": screener_id},
                exc_info=task.exception(),
            )
        if worker.retry_after_failure and not worker.explicit_stop:
            retry = asyncio.create_task(
                self._retry_after_failure(
                    worker.definition, worker.plan, worker.error_count, after_source=worker.source_version
                ),
                name=f"screener-runtime-retry:{screener_id}",
            )
            self._retry_jobs[screener_id] = retry
            retry.add_done_callback(
                lambda finished, key=screener_id: self._retry_job_done(key, finished)
            )

    def _retry_job_done(self, screener_id: str, task: asyncio.Task[None]) -> None:
        if self._retry_jobs.get(screener_id) is task:
            self._retry_jobs.pop(screener_id, None)
        if not task.cancelled() and task.exception() is not None:
            LOGGER.error(
                "Screener retry job failed",
                extra={"screener_id": screener_id},
                exc_info=task.exception(),
            )

    async def _retry_after_failure(
        self,
        definition: ScreenerDefinition,
        plan: CompiledScreenerPlan,
        error_count: int,
        *, after_source: int,
    ) -> None:
        screener_id = definition.id
        while True:
            await self.wait_for_source(after_source)
            after_source = self._source_revision
            try:
                async with self._lock:
                    if screener_id in self._workers:
                        return
                    persisted = await self.repository.runtime_state(screener_id)
                    if not persisted["enabled"] or persisted["state"] == ScreenerRuntimeState.STOPPED.value:
                        return
                    await self.repository.transition_runtime(
                        screener_id,
                        expected_states=frozenset({str(persisted["state"])}),
                        state=ScreenerRuntimeState.RECOVERING.value,
                        session_date=None,
                        stream_handles={},
                        summary={**dict(persisted.get("summary") or {}), "reason": "runtime_source_changed"},
                    )
                    worker = _Worker(
                        self,
                        definition,
                        plan,
                        state=ScreenerRuntimeState.RECOVERING,
                        error_count=error_count,
                    )
                    self._workers[screener_id] = worker
                    worker.task = asyncio.create_task(
                        worker.run(), name=f"screener-runtime:{screener_id}"
                    )
                    worker.task.add_done_callback(
                        lambda finished, key=screener_id: self._worker_done(key, finished)
                    )
                    return
            except Exception:
                LOGGER.exception(
                    "Screener retry job could not start the next cycle",
                    extra={"screener_id": screener_id},
                )


def _runtime_event_channel(screener_id: str) -> str:
    return f"screeners:runtime:{screener_id}:events"


def _cycle_id(run_id: str | None, cycle_at: datetime) -> str:
    return f"{run_id}:{cycle_at.strftime('%Y%m%dT%H%M%S%fZ')}:{uuid4().hex[:12]}"


def _row_payload(row: ScreenerSymbolRow) -> dict[str, Any]:
    contract = _contract(row)
    return {
        "symbolKey": _symbol_identity(row),
        "symbol": row.symbol,
        "rank": row.rank,
        "contract": contract,
    }


def _ranked_unique_rows(
    source_rows: Sequence[ScreenerSymbolRow], *, max_rows: int
) -> tuple[dict[str, Any], ...]:
    """Keep the best ranked occurrence of each contract before applying the limit."""
    unique: dict[str, dict[str, Any]] = {}
    for row in sorted(source_rows, key=lambda item: (item.rank, item.symbol)):
        payload = _row_payload(row)
        unique.setdefault(payload["symbolKey"], payload)
    return tuple(list(unique.values())[:max_rows])


def _symbol_identity(row: ScreenerSymbolRow) -> str:
    if row.contract_id:
        return f"conid:{row.contract_id}"
    return "|".join(
        (
            row.symbol.upper(),
            str(row.sec_type or "STK").upper(),
            str(row.primary_exchange or row.exchange or "").upper(),
            str(row.currency or "USD").upper(),
        )
    )


def _contract(row: ScreenerSymbolRow) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbol": row.symbol,
        "secType": row.sec_type or "STK",
        "exchange": "SMART",
        "currency": row.currency or "USD",
    }
    optional = {
        "conId": row.contract_id,
        "primaryExchange": row.primary_exchange,
        "localSymbol": row.local_symbol,
        "tradingClass": row.trading_class,
    }
    payload.update({key: value for key, value in optional.items() if value is not None})
    return payload


def _contract_key(contract: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(dict(contract)).encode()).hexdigest()


def _contract_id(contract: Mapping[str, Any]) -> int | None:
    try:
        value = contract.get("conId")
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _evaluate_custom_fields(
    definition: ScreenerDefinition,
    formula_rows: list[dict[str, Any]],
    fields: Mapping[str, Any],
) -> dict[str, Any]:
    if not definition.customFields:
        return {}
    rows = [dict(item) for item in formula_rows] or [dict(fields)]
    rows[-1].update({key: value for key, value in fields.items() if value is not None})
    context = FormulaSessionContext.from_rows(rows)
    computed = evaluate_formula_features(
        rows,
        {
            "featureOutputs": [field.key for field in definition.fields],
            "derivedFeatures": {item.key: item.expression for item in definition.customFields},
        },
        session_context=context,
    )[-1]
    return {item.key: computed.get(item.key) for item in definition.customFields}


def _historical_high(bars: Sequence[HistoricalBar], snapshot: Mapping[str, Any]) -> float | None:
    values = [float(item.high) for item in bars if float(item.high) > 0]
    snapshot_high = _numeric(snapshot.get("high"))
    if snapshot_high is not None and snapshot_high > 0:
        values.append(snapshot_high)
    return max(values) if values else None


def _apply_realtime(fields: dict[str, Any], price: RealTimePrice) -> None:
    for key, value in (
        ("bid", price.bid),
        ("ask", price.ask),
        ("close", price.close),
        ("volume", price.volume),
    ):
        numeric = _numeric(value)
        if numeric is not None:
            fields[key] = numeric
    selected = _numeric(price.last)
    if selected is None and price.bid is not None and price.ask is not None:
        selected = (float(price.bid) + float(price.ask)) / 2
    if selected is None:
        selected = _numeric(price.close)
    if selected is not None:
        fields["price"] = selected
        previous = _numeric(fields.get("high_of_day"))
        fields["high_of_day"] = max(previous or selected, selected)
    volume = _numeric(price.volume)
    if volume is not None:
        fields["sessionCumVolume"] = volume
    close = _numeric(fields.get("close"))
    if selected is not None and close not in {None, 0.0}:
        fields["change_pct"] = ((selected - close) / close) * 100


def _bounded_payload(payload: Any, limit: int) -> dict[str, Any]:
    normalized = dict(payload) if isinstance(payload, Mapping) else {"value": payload}
    encoded = _canonical_json(normalized).encode("utf-8")
    if len(encoded) <= limit:
        return normalized
    return {
        "truncated": True,
        "byteLength": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "keys": sorted(str(key) for key in normalized)[:50],
    }


def _error_payload(error: BaseException | None) -> dict[str, Any]:
    if error is None:
        return {"code": "screener_runtime_unknown_error"}
    payload: dict[str, Any] = {
        "code": str(getattr(error, "code", None) or str(error) or "screener_runtime_unknown_error"),
        "type": type(error).__name__,
    }
    details = getattr(error, "details", None)
    if isinstance(details, Mapping) and details:
        payload["details"] = dict(details)
    request = getattr(error, "request", None)
    if request is not None:
        payload["request"] = {
            "method": str(getattr(request, "method", "")),
            "url": str(getattr(request, "url", "")),
        }
    cause = getattr(error, "__cause__", None)
    if cause is not None and cause is not error:
        cause_request = getattr(cause, "request", None)
        payload["cause"] = {
            "type": type(cause).__name__,
            "message": str(cause) or type(cause).__name__,
            **(
                {
                    "request": {
                        "method": str(getattr(cause_request, "method", "")),
                        "url": str(getattr(cause_request, "url", "")),
                    }
                }
                if cause_request is not None
                else {}
            ),
        }
    return payload


def _numeric(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if number == number else None
    return None


def _as_utc(value: datetime) -> datetime:
    return (
        value.astimezone(timezone.utc)
        if value.tzinfo is not None
        else value.replace(tzinfo=timezone.utc)
    )


def _iso(value: datetime | None) -> str | None:
    return _as_utc(value).isoformat() if value is not None else None


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


__all__ = ["RuntimeControlResult", "RuntimeCoordinator"]
