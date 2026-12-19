"""Local, asynchronous, isolated report refresh orchestration.

HTTP/DB preparation is async; the injected pure historical runner executes in a
worker thread. No live deployment, broker, risk service or orders client is used.
Only a concrete parity-verified runner can enable the UI capability.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, asdict
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import threading
from typing import Any, Mapping
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.schemas import StrategyPackageBundle
from ati_shared_sdk.common.screeners_api import ScreenersServiceUnavailable
from ati_shared_sdk.common.screener_report_replay import (
    ARCHIVE_VERSION, DaySelection, ScanEvidenceError, ReportScanPlan,
    scan_revision_from_payload, select_report_instances, select_candidate_events, CANDIDATE_ARCHIVE_VERSION, validate_scan_plan,
    CONFIRMED_SELECTION_VERSION,
)
from .combination_calendar import CashEquityCalendar, CashSession
from .combination_input_queue import CombinationInputQueue
from .combination_instruments import CURRENT_REFERENCE, HISTORICAL_ONLY, history_query_alias, instrument_policy
from .combination_jobs import CombinationJobRepository, LostReportLease, ReportDayResult, input_digest, TRANSIENT_INPUT_ERRORS, calculation_configuration

LOGGER = logging.getLogger(__name__)
MARKET_TZ = ZoneInfo("America/New_York")
_TRANSIENT_INPUT_ERRORS = TRANSIENT_INPUT_ERRORS
_WORKER_OWNED_PHASES = frozenset({"WAITING_INPUT", "REPLAN_REQUEST", "INITIAL_HISTORY_REQUEST", "CALCULATE_REQUEST"})


@dataclass(frozen=True)
class ReportReplayCapability:
    available: bool
    reason: str | None = None
    engine_digest: str | None = None


@dataclass(frozen=True)
class ArchiveRequestEvidence:
    request_id: str
    stage: str
    http_status: int | None = None
    upstream_code: str | None = None
    error_type: str | None = None


# These are protocol codes, never arbitrary upstream error text or stacktraces.
_ARCHIVE_ERROR_CODES = frozenset({
    "screener_report_scan_plan_missing", "screener_report_definition_changed", "screeners_database_unavailable",
    "screeners_service_unavailable", "screeners_request_failed",
    "screeners_report_schema_unavailable", "screeners_report_archive_unavailable",
    "SCAN_PLAN_IMMUTABILITY_CONFLICT", "SCAN_IMMUTABILITY_CONFLICT",
    "SCAN_PLAN_INVALID", "SCAN_HASH_MISMATCH", "SCAN_ARCHIVE_VERSION_UNSUPPORTED",
    "SCAN_CAUSAL_CLOCK_INVALID", "SCAN_COMPLETION_UNPROVEN", "SCAN_COVERAGE_GAP",
    "SCAN_COVERAGE_UNPROVEN", "SCAN_CURRENT_STALE", "SCAN_DEFINITION_MISMATCH",
    "SCAN_ELIGIBILITY_INVALID", "SCAN_IDENTITY_MISSING", "SCAN_INCOMPLETE_REASON_MISSING",
    "SCAN_INSTRUMENT_MISSING", "SCAN_LOGICAL_ID_CONFLICT", "SCAN_OUTSIDE_PLAN",
    "SCAN_PLAN_DEFINITION_MISMATCH", "SCAN_RANK_INVALID", "SCAN_REVISION_CLOCK_INVALID",
    "SCAN_REVISION_INVALID", "SCAN_ROWS_DUPLICATED", "SCAN_ROW_COUNT_INVALID",
    "SCAN_ROW_PAYLOAD_INVALID", "SCAN_SESSION_BOUNDS_INVALID", "SCAN_SLOT_CONFLICT",
    "SCAN_SOURCE_POLICY_UNSUPPORTED", "SCAN_SOURCE_POLICY_VIOLATION", "SCAN_SOURCE_STALE",
    "SCAN_SOURCE_VALIDITY_INVALID", "SCAN_SOURCE_VALIDITY_UNPROVEN", "SCAN_STATUS_INVALID",
    "SCAN_TIMESTAMP_INVALID", "SCAN_FAILED", "SCAN_PARTIAL",
})


class ReportInputsUnavailable(ValueError):
    def __init__(self, code: str, *, evidence: ArchiveRequestEvidence | None = None,
                 session_date: date | None = None):
        self.code = code
        self.evidence = evidence
        self.session_date = session_date
        super().__init__(code)


@dataclass(frozen=True)
class PreparedReportDay:
    combination: Mapping[str, Any]
    session: CashSession
    selection: DaySelection
    instances: tuple[Any, ...]
    manifest: Mapping[str, Any]


class CombinationRefreshService:
    """The engine must implement capability, prepare_instance and run_prepared.

    prepare_instance is async and returns an object with a JSON-safe ``manifest``.
    run_prepared is synchronous, has no I/O clients, accepts a threading.Event for
    cancellation and returns complete normalized accounting facts. Creating this
    coordinator with no engine leaves the feature unavailable and starts no tasks.
    """

    def __init__(self, repository, *, screeners_client, engine=None, calendar=None,
                 clock=None, on_updated=None, input_queue=None, signals=None):
        self.repo = repository
        self.signals = signals if signals is not None else getattr(repository, 'signals', None)
        self.jobs = CombinationJobRepository(repository.session_factory, on_updated=self._job_updated)
        self.input_queue = input_queue or CombinationInputQueue(repository.session_factory)
        self.screeners = screeners_client
        self.engine = engine
        self.calendar = calendar or CashEquityCalendar()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.on_updated = on_updated
        self._wake = asyncio.Event()
        self._jobs_changed = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._running: dict[str, tuple[str, threading.Event]] = {}
        self._input_generation = self._resumed_input_generation = 0
        self._input_resume_lock = asyncio.Lock()
        self.instrument_references = None

    async def capability(self, bundle, execution=None) -> ReportReplayCapability:
        if self.engine is None:
            return ReportReplayCapability(False, "REPORT_HISTORICAL_ENGINE_UNAVAILABLE")
        if bundle is None:
            return ReportReplayCapability(False, "REPORT_FROZEN_BUNDLE_UNAVAILABLE")
        from ati_shared_sdk.common.execution_templates import RUN_TEMPLATE_DEFAULT
        execution = execution or RUN_TEMPLATE_DEFAULT.defaults_by_run_type["backtest"]["execution"]
        if execution.get("flattenAtEnd") is not True:
            return ReportReplayCapability(False, "REPORT_CONTINUOUS_POSITION_UNSUPPORTED")
        try:
            # Capability compilation can be CPU work too; never do it on the API loop.
            result = await asyncio.to_thread(self.engine.capability, bundle, execution)
            if result.available and not result.engine_digest:
                return ReportReplayCapability(False, "REPORT_ENGINE_PROVENANCE_MISSING")
            return ReportReplayCapability(bool(result.available), result.reason, result.engine_digest)
        except Exception:
            LOGGER.exception("Combination historical capability check failed")
            return ReportReplayCapability(False, "REPORT_CAPABILITY_CHECK_FAILED")

    async def frozen_bundle(self, row):
        stored = json.loads(row["bundle_storage_json"])
        # payload_json holds either plaintext JSON or the authenticated encrypted
        # envelope. encrypted_ref is an identity URI, never the encrypted bytes.
        payload = await self.repo._bundle_storage_codec.decode_json_for_internal_use(stored, payload_field="payload_json")
        bundle = StrategyPackageBundle.model_validate(payload)
        snapshot = json.loads(row["snapshot_json"])
        actual_hash = bundle.normalized_spec.spec_hash or bundle.release_metadata.spec_hash
        if actual_hash != snapshot["specHash"]:
            raise ReportInputsUnavailable("REPORT_FROZEN_BUNDLE_HASH_MISMATCH")
        return bundle

    async def capability_for_combination(self, row):
        if self.engine is None:
            return ReportReplayCapability(False, "REPORT_HISTORICAL_ENGINE_UNAVAILABLE")
        try:
            return await self.capability(await self.frozen_bundle(row), json.loads(row["snapshot_json"])["execution"])
        except Exception:
            return ReportReplayCapability(False, "REPORT_FROZEN_BUNDLE_UNAVAILABLE")

    def wake(self):
        self._wake.set()
        self._wake_workers()
        if self.signals is not None:
            self.signals.notify('reports.combination.command')

    def _wake_workers(self):
        event, self._jobs_changed = self._jobs_changed, asyncio.Event()
        event.set()

    async def _job_updated(self, combo_id, kind):
        await self.jobs.resume_portfolio_dependencies()
        self._wake_workers()
        if self.signals is not None:
            self.signals.notify('reports.combination.jobs', combo_id)
        if self.on_updated is not None:
            await self.on_updated(combo_id, kind)

    async def _resume_inputs(self):
        async with self._input_resume_lock:
            if self._resumed_input_generation == self._input_generation:
                return
            generation = self._input_generation
            resume = getattr(self.jobs, 'resume_waiting_inputs', None)
            if callable(resume):
                await resume()
            self._resumed_input_generation = generation
            self._wake_workers()
            if self.signals is not None:
                self.signals.notify('reports.combination.jobs')

    async def _inputs_changed(self, subjects):
        self._input_generation += 1
        try:
            await self._resume_inputs()
        finally:
            # Keep the durable-source hint pending if its DB update fails.
            # The scheduler's infrastructure recovery retries it; an event is
            # not consumed merely because storage was briefly unavailable.
            self._wake.set()
            self._wake_workers()

    async def _job_changes(self, subjects):
        await self.jobs.resume_portfolio_dependencies()
        self._wake_workers()

    async def _commands_changed(self, _subjects):
        self._wake.set()
        self._wake_workers()

    async def _portfolio_capital(self, row, day, engine_digest, *, require_complete=True):
        from .combination_capital import CAPITAL_QUERY, capital_carry
        rows = await self.repo.fetch_all(CAPITAL_QUERY, (row['combo_id'], day.isoformat()))
        execution = json.loads(row['snapshot_json'])['execution']
        try:
            return capital_carry(rows, execution['initialCash'], engine_digest, require_complete=require_complete)
        except ValueError as exc:
            raise ReportInputsUnavailable(str(exc)) from exc

    async def _next_session_boundary(self):
        now = self.clock().astimezone(UTC)
        for offset in range(370):
            session = await self.calendar.session(now.astimezone(MARKET_TZ).date()+timedelta(days=offset))
            if not session.closed and session.session_close+timedelta(minutes=5) > now:
                return session.session_close+timedelta(minutes=5)
        raise ValueError('REPORT_CALENDAR_UNAVAILABLE')

    async def set_auto_update(self, combo_id, enabled, expected_revision):
        await self.jobs.set_auto_update(combo_id, enabled, expected_revision)
        if enabled:
            self.wake()

    async def request_replan(self, combo_id, session_date, *, expected_revision, request_id):
        prior = await self.jobs.request_result(combo_id, request_id)
        if prior:
            if str(prior["session_date"]) != session_date.isoformat():
                raise ValueError("REPORT_REPLAN_REQUEST_CONFLICT")
            return {"jobId": prior["job_id"], "state": prior["state"], "reused": True,
                    "comboId": combo_id, "sessionDate": session_date.isoformat()}
        row = await self.repo.fetch_one(
            "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local'", (combo_id,),
        )
        if row is None:
            raise KeyError("Combination not found")
        capability = await self.capability_for_combination(row)
        if not capability.available:
            raise ReportInputsUnavailable(capability.reason or "REPORT_REPLAY_UNSUPPORTED")
        session = await self.calendar.session(session_date)
        if session.closed or self.clock().astimezone(timezone.utc) < session.session_close + timedelta(minutes=5):
            raise ReportInputsUnavailable("REPORT_SESSION_NOT_FINAL")
        manifest = {"schemaVersion": "report-day-input.v1", "phase": "REPLAN_REQUEST",
                    "instrumentSpecPolicy": instrument_policy(row),
                    **({"instrumentReferenceRequest": request_id} if instrument_policy(row) == CURRENT_REFERENCE else {}),
                    "comboId": combo_id, "sessionDate": session_date.isoformat(),
                    "snapshotHash": row["snapshot_hash"], "engineDigest": capability.engine_digest,
                    "requestId": request_id}
        job = await self.jobs.enqueue(combo_id=combo_id, session_date=session_date,
            snapshot_hash=row["snapshot_hash"], manifest=manifest,
            manual_request_id=request_id, expected_revision=expected_revision)
        self.wake()
        return {"jobId": job["job_id"], "state": job["state"], "reused": job["reused"],
                "comboId": combo_id, "sessionDate": session_date.isoformat()}

    async def request_initial_history(self, combo_id, start_date, end_date, *, expected_revision, request_id):
        if not 0 <= (end_date - start_date).days < 366:
            raise ValueError("REPORT_BACKFILL_RANGE_INVALID")
        row = await self.repo.fetch_one(
            "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local'", (combo_id,),
        )
        if row is None:
            raise KeyError("Combination not found")
        prior = await self.jobs.initial_history_result(combo_id, start_date, end_date)
        if prior is not None:
            return prior
        capability = await self.capability_for_combination(row)
        if not capability.available:
            raise ReportInputsUnavailable(capability.reason or "REPORT_REPLAY_UNSUPPORTED")
        now = self.clock().astimezone(UTC)
        if end_date > now.astimezone(MARKET_TZ).date():
            raise ReportInputsUnavailable("REPORT_SESSION_NOT_FINAL")
        manifests = []
        sessions = []
        day = start_date
        while day <= end_date:
            session = await self.calendar.session(day)
            if not session.closed:
                if now < session.session_close + timedelta(minutes=5):
                    raise ReportInputsUnavailable("REPORT_SESSION_NOT_FINAL")
                manifests.append({"schemaVersion": "report-day-input.v1", "comboId": combo_id,
                                  "instrumentSpecPolicy": instrument_policy(row),
                                  **({"instrumentReferenceRequest": request_id} if instrument_policy(row) == CURRENT_REFERENCE else {}),
                                  "sessionDate": day.isoformat(), "snapshotHash": row["snapshot_hash"],
                                  "engineDigest": capability.engine_digest, "calendar": session.payload()})
                sessions.append(session)
            day += timedelta(days=1)
        if not manifests:
            raise ReportInputsUnavailable("REPORT_BACKFILL_NO_SESSIONS")
        # Validate the exact frozen Screener evidence before committing the
        # one-time history origin. A replay request cannot reconstruct a missing
        # historical scanner membership from today's candidates. Keep this read
        # outside the enqueue transaction; immutable archive revisions are
        # revalidated and bound again by the normal worker preparation path.
        async def check_archive(session):
            day = session.session_date
            try:
                archive = await self._read_archive(row, day)
                await asyncio.to_thread(self._selection, row, session, archive)
            except (ReportInputsUnavailable, ScanEvidenceError) as exc:
                raise ReportInputsUnavailable(
                    exc.code, evidence=getattr(exc, "evidence", None), session_date=day,
                ) from exc
        # Preserve chronological validation and backpressure. Each read also
        # enters the cross-process input lane shared with the report workers.
        for session in sessions:
            await check_archive(session)
        result = await self.jobs.enqueue_initial_history(
            combo_id=combo_id, start_date=start_date, end_date=end_date,
            snapshot_hash=row["snapshot_hash"], manifests=manifests,
            expected_revision=expected_revision, request_id=request_id)
        self.wake()
        return result

    async def _archived_dates(self, row, *, include_all_revisions=False):
        snapshot = json.loads(row["snapshot_json"])
        cursor = None
        days = set()
        while True:
            params = {"definitionHash": snapshot["definitionHash"], "limit": 200}
            if include_all_revisions:
                params["includeAllRevisions"] = "true"
            if cursor:
                params["after"] = cursor
            try:
                response = await self.input_queue.run(self.screeners.request,
                    "GET", f"/screeners/definitions/{quote(row['screener_id'], safe='')}/report-candidate-days",
                    params=params)
            except Exception as exc:
                raise ReportInputsUnavailable("REPORT_SCREENERS_UNAVAILABLE") from exc
            if response.status_code != 200:
                code = "REPORT_SCREENERS_ACCESS_DENIED" if response.status_code in {401, 403} else "REPORT_SCAN_DISCOVERY_UNAVAILABLE"
                raise ReportInputsUnavailable(code)
            try:
                body = response.json()
                if body["screenerId"] != row["screener_id"] or body["definitionHash"] != snapshot["definitionHash"]:
                    raise ValueError("identity")
                page = [date.fromisoformat(value) for value in body["sessionDates"]]
                if page != sorted(set(page)) or (cursor and any(d.isoformat() <= cursor for d in page)):
                    raise ValueError("cursor")
                days.update(page)
                following = body.get("nextCursor")
                if not following:
                    return sorted(days)
                if not page or following != page[-1].isoformat():
                    raise ValueError("cursor")
                cursor = following
            except (ValueError, TypeError, KeyError) as exc:
                raise ReportInputsUnavailable("REPORT_SCAN_PAYLOAD_INVALID") from exc

    async def request_calculation(self, combo_id, *, expected_revision, request_id):
        row = await self.repo.fetch_one(
            "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local'", (combo_id,))
        if row is None:
            raise KeyError("Combination not found")
        prior = await self.jobs.calculation_result(combo_id, request_id)
        if prior:
            return prior
        if row["revision"] != expected_revision:
            raise ValueError("OPERATION_CONFLICT")
        capability = await self.capability_for_combination(row)
        if not capability.available:
            raise ReportInputsUnavailable(capability.reason or "REPORT_REPLAY_UNSUPPORTED")
        archived = await self._archived_dates(row, include_all_revisions=True)
        portfolio = json.loads(row['snapshot_json']).get('usage') == 'SCREENER'
        current = await self.jobs.current_inputs(combo_id)
        # Existing origins never slide. New combinations start at their earliest
        # eligible archived day; absence of evidence is not a replay result.
        anchor = self._history_anchor(row).astimezone(MARKET_TZ).date() if row.get("history_start") or current else None
        now = self.clock().astimezone(UTC)

        async def inspect(day):
            try:
                if anchor and day < anchor:
                    raise ReportInputsUnavailable("REPORT_BEFORE_FROZEN_ORIGIN")
                session = await self.calendar.session(day)
                if session.closed or now < session.session_close + timedelta(minutes=5):
                    raise ReportInputsUnavailable("REPORT_SESSION_NOT_FINAL")
                archive = await self._read_archive(row, day)
                _, consumed = await asyncio.to_thread(self._selection, row, session, archive)
                capital = await self._portfolio_capital(row, day, capability.engine_digest, require_complete=False) if portfolio else None
                return {"schemaVersion": "report-day-input.v1", "comboId": combo_id,
                        **({'executionScope': 'SCREENER_PORTFOLIO', 'capitalDependencyRevisions': capital['dependencies']} if portfolio else {}),
                        "instrumentSpecPolicy": instrument_policy(row),
                        **({"instrumentReferenceRequest": request_id} if instrument_policy(row) == CURRENT_REFERENCE else {}),
                        "snapshotHash": row["snapshot_hash"], "sessionDate": day.isoformat(),
                        "calendar": session.payload(), "engineDigest": capability.engine_digest,
                        "scanPlanHash": archive["planHash"], "consumedScanHashes": consumed,
                        "selectionPolicy": CONFIRMED_SELECTION_VERSION}, None
            except (ReportInputsUnavailable, ScanEvidenceError) as exc:
                # A service outage must not be mistaken for a missing data day.
                if not (exc.code.startswith("SCAN_") or exc.code in {
                    "REPORT_SCAN_ARCHIVE_UNAVAILABLE", "REPORT_SCREENER_REVISION_CHANGED",
                    "REPORT_SESSION_NOT_FINAL", "REPORT_BEFORE_FROZEN_ORIGIN"}):
                    raise
                return None, {"sessionDate": day.isoformat(), "reason": exc.code}

        manifests, skipped = [], []
        for day in archived:
            manifest, exclusion = await inspect(day)
            if manifest:
                manifests.append(manifest)
            else:
                skipped.append(exclusion)
        known = {day.isoformat() for day in archived}
        skipped.extend({"sessionDate": day, "reason": "REPORT_SCAN_ARCHIVE_UNAVAILABLE"}
                       for day in sorted(current) if day not in known)
        origin = (anchor or (date.fromisoformat(manifests[0]["sessionDate"]) if manifests else None))
        result = await self.jobs.enqueue_calculation(
            combo_id=combo_id, snapshot_hash=row["snapshot_hash"], manifests=manifests,
            skipped=skipped, expected_revision=expected_revision, request_id=request_id,
            history_anchor=origin.isoformat() if origin else None,
            expected_configuration=calculation_configuration(row))
        self.wake()
        return result

    def start(self):
        if self.engine is None or self._tasks:
            return
        self._stopping = False
        self._tasks = [asyncio.create_task(self._schedule_loop(), name="report-combination-scheduler")]
        self._tasks.extend(asyncio.create_task(self._worker_loop(), name=f"report-combination-worker-{index}")
                           for index in range(2))
        if self.signals is not None:
            from ati_shared_sdk.common.change_workers import run_change_worker
            self._tasks.extend([
                asyncio.create_task(run_change_worker(self.signals, self._inputs_changed,
                    topics={'market.history','screeners.report.archive'},
                    registry_services={'screeners','market-data','broker-runner'},logger=LOGGER)),
                asyncio.create_task(run_change_worker(self.signals, self._commands_changed,
                    topics={'reports.combination.command'},logger=LOGGER)),
                asyncio.create_task(run_change_worker(self.signals, self._job_changes,
                    topics={'reports.combination.jobs'},logger=LOGGER))])
        else:
            self._tasks.append(asyncio.create_task(self._inputs_changed(None)))

    async def stop(self):
        self._stopping = True
        self._wake.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _read_archive(self, row, day):
        snapshot = json.loads(row["snapshot_json"])
        request_id = uuid4().hex
        try:
            response = await self.input_queue.run(self.screeners.request,
                "GET", f"/screeners/definitions/{quote(row['screener_id'], safe='')}/report-candidates",
                params={"sessionDate": day.isoformat(), "definitionHash": snapshot["definitionHash"]},
                headers={"X-Request-ID": request_id},
            )
        except ScreenersServiceUnavailable as exc:
            cause = exc.__cause__
            raise ReportInputsUnavailable("REPORT_SCREENERS_UNAVAILABLE", evidence=ArchiveRequestEvidence(
                request_id, "transport" if cause is not None else "discovery",
                error_type=type(cause or exc).__name__,
            )) from exc
        except Exception as exc:
            # Discovery resolvers execute outside the SDK transport wrapper.
            # Keep their failures at the input boundary without logging URLs,
            # credentials, or arbitrary exception text. Cancellation propagates.
            raise ReportInputsUnavailable("REPORT_SCREENERS_UNAVAILABLE", evidence=ArchiveRequestEvidence(
                request_id, "request", error_type=type(exc).__name__,
            )) from exc
        if not 200 <= response.status_code < 300:
            upstream_code = None
            try:
                body = response.json()
                detail = body.get("detail") if isinstance(body, dict) else None
                candidate = detail.get("code") if isinstance(detail, dict) else None
                if isinstance(candidate, str) and candidate in _ARCHIVE_ERROR_CODES:
                    upstream_code = candidate
            except ValueError:
                pass
            code = "REPORT_SCREENERS_UNAVAILABLE"
            if response.status_code == 404 and upstream_code == "screener_report_scan_plan_missing":
                code = "REPORT_SCAN_ARCHIVE_UNAVAILABLE"
            elif response.status_code == 409 and upstream_code == "screener_report_definition_changed":
                code = "REPORT_SCREENER_REVISION_CHANGED"
            elif response.status_code == 409:
                code = upstream_code if upstream_code and upstream_code.startswith("SCAN_") else "REPORT_SCAN_ARCHIVE_CONFLICT"
            elif response.status_code in {400, 422}:
                code = "REPORT_SCAN_REQUEST_INVALID"
            elif response.status_code in {401, 403}:
                code = "REPORT_SCREENERS_ACCESS_DENIED"
            elif response.status_code == 503 and upstream_code == "screeners_report_schema_unavailable":
                code = "REPORT_SCAN_SCHEMA_UNAVAILABLE"
            raise ReportInputsUnavailable(code, evidence=ArchiveRequestEvidence(
                request_id, "http", response.status_code, upstream_code,
            ))
        try:
            payload = response.json()
        except ValueError as exc:
            raise ReportInputsUnavailable("REPORT_SCAN_PAYLOAD_INVALID", evidence=ArchiveRequestEvidence(
                request_id, "payload", response.status_code, error_type=type(exc).__name__,
            )) from exc
        if not isinstance(payload, dict):
            raise ReportInputsUnavailable("REPORT_SCAN_PAYLOAD_INVALID", evidence=ArchiveRequestEvidence(
                request_id, "payload", response.status_code,
            ))
        if (payload.get("archiveVersion") not in {ARCHIVE_VERSION, CANDIDATE_ARCHIVE_VERSION}
                or payload.get("sessionDate") != day.isoformat()
                or payload.get("screenerId") != row["screener_id"]
                or payload.get("definitionHash") != snapshot["definitionHash"]):
            raise ReportInputsUnavailable("REPORT_SCAN_IDENTITY_MISMATCH", evidence=ArchiveRequestEvidence(
                request_id, "identity", response.status_code,
            ))
        return payload

    @staticmethod
    def _log_input_failure(exc, *, combo_id, session_date, job_id=None):
        evidence = getattr(exc, "evidence", None)
        LOGGER.warning(
            "Combination report inputs unavailable job_id=%s combo_id=%s session_date=%s "
            "code=%s request_id=%s stage=%s http_status=%s upstream_code=%s error_type=%s",
            job_id, combo_id, session_date, exc.code,
            evidence.request_id if evidence else None, evidence.stage if evidence else "validation",
            evidence.http_status if evidence else None, evidence.upstream_code if evidence else None,
            evidence.error_type if evidence else None,
        )

    @staticmethod
    def _selection(row, session, archive):
        snapshot = json.loads(row["snapshot_json"])
        if snapshot["selection"] != {"cadenceMinutes": 20, "minAppearances": 3, "dailyLimit": 3}:
            raise ReportInputsUnavailable("REPORT_SELECTION_VERSION_UNSUPPORTED")
        if snapshot.get("ruleVersion") != "screener-combination.v1":
            raise ReportInputsUnavailable("REPORT_SELECTION_VERSION_UNSUPPORTED")
        if archive.get("archiveVersion") == CANDIDATE_ARCHIVE_VERSION:
            selection = select_candidate_events(events=archive["events"], session_open=session.session_open,
                                                session_close=session.session_close)
            cutoff = selection.selections[-1].selected_at if len(selection.selections) == 3 else session.session_close
            consumed = sorted(event["contentHash"] for event in archive["events"]
                              if datetime.fromisoformat(event["availableAt"]) <= cutoff)
            consumed.extend(sorted(input_digest(spec) for spec in archive.get("instrumentSpecs", [])))
            return selection, consumed
        frozen_plan = ReportScanPlan.from_payload(archive["plan"])
        if (frozen_plan.content_hash != archive["planHash"]
                or frozen_plan.screener_id != row["screener_id"]
                or frozen_plan.definition_hash != snapshot["definitionHash"]
                or frozen_plan.session_date != session.session_date):
            raise ReportInputsUnavailable("REPORT_SCAN_PLAN_MISMATCH")
        scans = tuple(scan_revision_from_payload(value) for value in archive["scans"])
        for scan in scans:
            validate_scan_plan(frozen_plan, scan)
        # The Screener's scan window may extend beyond an early cash close.
        # Those later observations can never influence the RTH report.
        scans = tuple(scan for scan in scans if scan.scheduled_at < session.session_close)
        selection = select_report_instances(scans=scans, plan=frozen_plan.schedule, screener_id=row["screener_id"],
                                            definition_hash=snapshot["definitionHash"],
                                            session_open=session.session_open, session_close=session.session_close)
        cutoff = selection.selections[-1].selected_at if len(selection.selections) == 3 else session.session_close
        consumed = sorted(scan.content_hash for scan in scans if scan.available_at <= cutoff)
        return selection, consumed

    @staticmethod
    def _scan_coverage(archive, session):
        from .combination_scan_coverage import scan_coverage
        return scan_coverage(archive, session)

    @staticmethod
    def _history_anchor(row):
        # The combination's selected historical range defines one canonical
        # initial state. Do not move it forward with each report session.
        start = row.get("history_start")
        if start is None:
            created = row["created_at"]
            if isinstance(created, str):
                created = datetime.fromisoformat(created)
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            start = created.astimezone(MARKET_TZ).date()
        if isinstance(start, str):
            start = date.fromisoformat(start)
        return datetime.combine(start, datetime.min.time(), MARKET_TZ).astimezone(UTC)

    async def prepare_day(self, row, session: CashSession, *, frozen_inputs=None) -> PreparedReportDay:
        if session.closed or self.clock().astimezone(timezone.utc) < session.session_close + timedelta(minutes=5):
            raise ReportInputsUnavailable("REPORT_SESSION_NOT_FINAL")
        bundle = await self.frozen_bundle(row)
        snapshot = json.loads(row["snapshot_json"])
        capability = await self.capability(bundle, snapshot["execution"])
        if not capability.available:
            raise ReportInputsUnavailable(capability.reason or "REPORT_REPLAY_UNSUPPORTED")
        # A worker cannot substitute a newer runtime for a frozen calculation.
        # Leave the old request terminal; a new user calculation pins the new
        # engine and recomputes predecessors before carrying their capital.
        frozen_engine = (frozen_inputs or {}).get('engineDigest')
        if frozen_engine is not None and frozen_engine != capability.engine_digest:
            raise ReportInputsUnavailable('REPORT_ENGINE_CHANGED')
        contract = getattr(bundle.normalized_spec, 'screener_strategy_spec', None)
        capital = await self._portfolio_capital(row, session.session_date, capability.engine_digest) if contract else None
        archive = await self._read_archive(row, session.session_date)
        selection, consumed = await asyncio.to_thread(self._selection, row, session, archive)
        feature_checkpoints = {}
        use_feature_checkpoints = getattr(self.engine, "supports_feature_checkpoints", False) is True
        if use_feature_checkpoints and selection.selections:
            feature_checkpoints = await self.jobs.latest_feature_checkpoints(
                row["combo_id"], session.session_date, row["snapshot_hash"], capability.engine_digest)
        instances = []
        frozen_inputs = frozen_inputs or {}
        policy = frozen_inputs.get("instrumentSpecPolicy", HISTORICAL_ONLY if frozen_inputs else instrument_policy(row))
        if policy not in {HISTORICAL_ONLY, CURRENT_REFERENCE}:
            raise ReportInputsUnavailable("REPORT_INSTRUMENT_POLICY_INVALID")
        reference_request = frozen_inputs.get("instrumentReferenceRequest") or frozen_inputs.get("requestId") or f"{row['snapshot_hash']}:{session.session_date}"
        references = {}
        aliases = {
            item.instrument_id: alias
            for item in selection.selections
            if (alias := history_query_alias(item.instrument_id, item.symbol, session.session_date)) is not None
        }
        published = {}
        if selection.selections and (policy == CURRENT_REFERENCE or aliases):
            published = await self.jobs.published_day_input(row["combo_id"], session.session_date, row["snapshot_hash"])
        published_instances = {
            (instance["instrument"]["instrumentId"], instance.get("selectedAt")): instance["history"]
            for instance in published.get("instances", [])
            if "history" in instance and "instrument" in instance
        } if aliases else {}
        for item in selection.selections:
            if archive.get("archiveVersion") == CANDIDATE_ARCHIVE_VERSION:
                event = next(event for event in archive["events"] if event["contentHash"] == item.scan_hash)
                metadata = [value for value in archive.get("instrumentSpecs", [])
                            if value["instrumentId"] == item.instrument_id
                            and datetime.fromisoformat(value["availableAt"]) <= item.selected_at]
                metadata.sort(key=lambda value: datetime.fromisoformat(value["availableAt"]))
                spec = event["fields"].get("reportInstrumentSpec") or (metadata[-1]["spec"] if metadata else None)
                selected_row = {"fields": {"reportInstrumentSpec": spec}}
            else:
                selected_scan = next(scan for scan in archive["scans"] if scan["contentHash"] == item.scan_hash)
                selected_row = next(row for row in selected_scan["rows"] if row["instrumentId"] == item.instrument_id)
            instrument_spec = selected_row["fields"].get("reportInstrumentSpec")
            if instrument_spec is None and policy == CURRENT_REFERENCE:
                instrument_spec = frozen_inputs.get("instrumentReferences", {}).get(item.instrument_id)
                if instrument_spec is None:
                    spec = published.get("instrumentReferences", {}).get(item.instrument_id)
                    if spec is not None:
                        instrument_spec = {"reusedFromJobId": published["publishedJobId"], **spec}
                if instrument_spec is None:
                    if self.instrument_references is None:
                        raise ReportInputsUnavailable("REPORT_INSTRUMENT_REFERENCE_UNAVAILABLE")
                    instrument_spec = await self.input_queue.run(self.instrument_references.resolve,
                        contract=json.loads(item.contract_json), instrument_id=item.instrument_id,
                        reference_request=reference_request)
                references[item.instrument_id] = instrument_spec
            alias = aliases.get(item.instrument_id)
            prior_history = published_instances.get((item.instrument_id, item.selected_at.isoformat()), {})
            prior_hash = prior_history.get("normalizedContentHash")
            prepared = await self.input_queue.run(self.engine.prepare_instance,
                bundle=bundle, execution=snapshot["execution"],
                instrument=json.loads(item.contract_json), symbol=item.symbol,
                instrument_id=item.instrument_id,
                instrument_spec=instrument_spec,
                selected_at=item.selected_at, calendar=session.payload(),
                history_anchor=self._history_anchor(row),
                **({"feature_checkpoint": feature_checkpoints.get(item.instrument_id)} if use_feature_checkpoints else {}),
                **({"history_alias": {**alias, "normalizedContentHash": prior_hash, "publishedJobId": published["publishedJobId"]}}
                   if alias and prior_hash else {}),
            )
            instances.append(prepared)
        manifest = {
            "schemaVersion": "report-day-input.v1", "phase": "READY",
            "comboId": row["combo_id"], "snapshotHash": row["snapshot_hash"],
            "sessionDate": session.session_date.isoformat(), "calendar": session.payload(),
            "scanPlanHash": archive["planHash"], "consumedScanHashes": consumed,
            "selectionPolicy": CONFIRMED_SELECTION_VERSION,
            "instrumentSpecPolicy": policy,
            **({"instrumentReferenceRequest": reference_request, "instrumentReferences": references}
               if policy == CURRENT_REFERENCE else {}),
            "scanCoverage": self._scan_coverage(archive, session),
            "selection": [{**asdict(item), "selected_at": item.selected_at.isoformat()}
                          for item in selection.selections],
            "engineDigest": capability.engine_digest,
            "instances": [prepared.manifest for prepared in instances],
            **({'executionScope': 'SCREENER_PORTFOLIO',
                'portfolioContract': contract.model_dump(mode='json', by_alias=True),
                'portfolioExecution': snapshot['execution'], 'capitalCarry': capital,
                'capitalDependencyRevisions': capital['dependencies']} if contract else {}),
        }
        return PreparedReportDay(row, session, selection, tuple(instances), manifest)

    async def schedule_once(self):
        if self.engine is None:
            return
        rows = await self.repo.fetch_all(
            "SELECT * FROM report_combinations WHERE local_scope='local' AND auto_update=1 ORDER BY combo_id"
        )
        now = self.clock().astimezone(timezone.utc)
        infrastructure_failed = False
        for row in rows:
            capability = await self.capability_for_combination(row)
            if not capability.available:
                infrastructure_failed |= capability.reason in _TRANSIENT_INPUT_ERRORS
                continue
            current = await self.jobs.current_inputs(row["combo_id"])
            try:
                archived_dates = set(await self._archived_dates(row))
            except ReportInputsUnavailable as exc:
                infrastructure_failed |= exc.code in _TRANSIENT_INPUT_ERRORS
                LOGGER.warning("Combination scan discovery unavailable", extra={"combo_id": row["combo_id"]})
                continue
            start = row.get("history_start")
            if start is None:
                created = row["created_at"]
                if isinstance(created, str):
                    created = datetime.fromisoformat(created)
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                start = created.astimezone(MARKET_TZ).date()
            if isinstance(start, str):
                start = date.fromisoformat(start)
            day = start
            while day <= now.astimezone(MARKET_TZ).date():
                if day not in archived_dates:
                    day += timedelta(days=1)
                    continue
                previous = current.get(day.isoformat())
                prior_input = json.loads(previous["input_json"]) if previous else {}
                archive_missing = (previous and previous["state"] == "FAILED"
                                   and previous.get("reason") == "REPORT_SCAN_ARCHIVE_UNAVAILABLE")
                if (previous and previous["state"] != "CANCELLED"
                        and not archive_missing
                        and prior_input.get("engineDigest") == capability.engine_digest
                        and prior_input.get("instrumentSpecPolicy", HISTORICAL_ONLY) == instrument_policy(row)
                        and (prior_input.get("selectionPolicy") == CONFIRMED_SELECTION_VERSION
                             or prior_input.get("phase") in _WORKER_OWNED_PHASES)):
                    # Pending manifests can lack a selection policy until the
                    # worker prepares them. Preserve their retries and request IDs.
                    day += timedelta(days=1)
                    continue
                try:
                    session = await self.calendar.session(day)
                except Exception:
                    infrastructure_failed = True
                    LOGGER.exception("Combination calendar unavailable", extra={"combo_id": row["combo_id"]})
                    day += timedelta(days=1)
                    continue
                if not session.closed and self.clock().astimezone(UTC) >= session.session_close + timedelta(minutes=5):
                    try:
                        archive = await self._read_archive(row, day)
                        _, consumed = await asyncio.to_thread(self._selection, row, session, archive)
                        manifest = {"schemaVersion": "report-day-input.v1", "phase": "SCHEDULED",
                                    "instrumentSpecPolicy": instrument_policy(row),
                                    "comboId": row["combo_id"], "snapshotHash": row["snapshot_hash"],
                                    "engineDigest": capability.engine_digest,
                                    "sessionDate": day.isoformat(), "calendar": session.payload(),
                                    "scanPlanHash": archive["planHash"], "consumedScanHashes": consumed,
                                    "selectionPolicy": CONFIRMED_SELECTION_VERSION}
                    except Exception as exc:
                        if isinstance(exc, (ReportInputsUnavailable, ScanEvidenceError)):
                            self._log_input_failure(exc, combo_id=row["combo_id"], session_date=day)
                            if exc.code.startswith("SCAN_") or exc.code in {
                                "REPORT_SCAN_ARCHIVE_UNAVAILABLE", "REPORT_SCREENER_REVISION_CHANGED"}:
                                day += timedelta(days=1)
                                continue
                        else:
                            LOGGER.exception("Combination input preparation failed", extra={"combo_id": row["combo_id"]})
                        if archive_missing:
                            # Reopen a terminal archive failure only after the
                            # restored evidence has passed the same preflight.
                            infrastructure_failed = True
                            day += timedelta(days=1)
                            continue
                        manifest = {"schemaVersion": "report-day-input.v1", "phase": "WAITING_INPUT",
                                    "instrumentSpecPolicy": instrument_policy(row),
                                    "comboId": row["combo_id"], "snapshotHash": row["snapshot_hash"],
                                    "engineDigest": capability.engine_digest,
                                    "sessionDate": day.isoformat(), "calendar": session.payload(),
                                    "reason": exc.code if isinstance(exc, (ReportInputsUnavailable, ScanEvidenceError))
                                    else "REPORT_INPUT_PREPARATION_FAILED"}
                    try:
                        await self.jobs.enqueue(combo_id=row["combo_id"], session_date=day,
                                                snapshot_hash=row["snapshot_hash"], manifest=manifest,
                                                expected_head_job_id=previous["job_id"] if previous else None)
                    except LostReportLease as exc:
                        if str(exc) != "REPORT_PLAN_CHANGED":
                            raise
                        # A competing planner or the worker already published
                        # a newer head. Leave that generation in charge.
                        LOGGER.info("Combination report plan advanced concurrently",
                                    extra={"combo_id": row["combo_id"], "session_date": day.isoformat()})
                    except Exception:
                        infrastructure_failed = True
                        LOGGER.exception("Combination job enqueue failed", extra={"combo_id": row["combo_id"]})
                day += timedelta(days=1)

        if infrastructure_failed:
            # Finish healthy combinations, but do not lose a failed close until
            # tomorrow merely because a transient error was isolated above.
            raise RuntimeError("REPORT_PLANNING_INFRASTRUCTURE_UNAVAILABLE")

    def _execute_prepared(self, prepared: PreparedReportDay, cancelled: threading.Event):
        outputs = []
        portfolio = prepared.manifest.get('executionScope') == 'SCREENER_PORTFOLIO'
        work = prepared.instances
        if portfolio:
            output = self.engine.run_portfolio(prepared.instances,
                contract=prepared.manifest['portfolioContract'], execution=prepared.manifest['portfolioExecution'],
                session=prepared.session.payload(), initial_cash=prepared.manifest['capitalCarry']['openingCash'], cancelled=cancelled)
            work = (output,)
        for instance in work:
            if cancelled.is_set():
                raise ReportInputsUnavailable("REPORT_CANCELLED")
            output = instance if portfolio else self.engine.run_prepared(instance, cancelled=cancelled)
            if (output.get("complete") is not True
                    or output.get("engineDigest") != prepared.manifest["engineDigest"]
                    or not isinstance(output.get("tradeCount"), int)
                    or isinstance(output.get("tradeCount"), bool)
                    or output["tradeCount"] < 0):
                raise ReportInputsUnavailable("REPORT_INSTANCE_INCOMPLETE")
            outputs.append(output)
        if cancelled.is_set():
            raise ReportInputsUnavailable("REPORT_CANCELLED")
        net = sum((Decimal(str(value["netRealizedPnl"])) for value in outputs), Decimal(0))
        gross = sum((Decimal(str(value["grossRealizedPnl"])) for value in outputs), Decimal(0))
        fees = sum((Decimal(str(value["fees"])) for value in outputs), Decimal(0))
        trades = sum(value["tradeCount"] for value in outputs)
        state = "COMPLETE_NO_SELECTION" if not prepared.selection.selections else "COMPLETE_NO_TRADES" if not trades else "COMPLETE"
        price_view = "provider-unspecified" if outputs and all(
            value.get("priceView") == "provider-unspecified" for value in outputs) else None
        metrics = None
        if portfolio:
            result = outputs[0]
            values = [Decimal(str(item['netPnl'])) for item in result['trades']]
            metrics = {'winningTrades': sum(value > 0 for value in values),
                'losingTrades': sum(value < 0 for value in values),
                'grossProfit': str(sum((value for value in values if value > 0), Decimal(0))),
                'grossLoss': str(-sum((value for value in values if value < 0), Decimal(0))),
                'initialCash': result['initialCash'], 'endingCash': result['endingCash'],
                'equityPoints': result['equityCurve'], 'selectedCount': len(prepared.selection.selections),
                'blockedReasons': result['blockedReasons']}
        return ReportDayResult(state, net, trades, {"inputHash": input_digest(prepared.manifest),
                              "engineDigest": prepared.manifest["engineDigest"],
                              **({'portfolioMetrics': metrics} if metrics is not None else {}),
                              "manifest": prepared.manifest, "instances": outputs}, gross, fees, price_view)

    async def run_claimed(self, job):
        cancelled = threading.Event()
        self._running[job["job_id"]] = (job["combo_id"], cancelled)
        async def heartbeat():
            while True:
                await asyncio.sleep(30)
                try:
                    await self.jobs.heartbeat(job["job_id"], job["lease_token"])
                except Exception:
                    cancelled.set()
                    raise
        async def execute():
            row = await self.repo.fetch_one(
                "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local'", (job["combo_id"],)
            )
            if row is None:
                raise ReportInputsUnavailable("REPORT_SOURCE_UNAVAILABLE")
            day = job["session_date"]
            if isinstance(day, str):
                day = date.fromisoformat(day)
            session = await self.calendar.session(day)
            prepared = await self.prepare_day(row, session, frozen_inputs=json.loads(job.get("input_json", "{}")))
            if input_digest(prepared.manifest) != job["input_hash"]:
                await self.jobs.enqueue(combo_id=row["combo_id"], session_date=day,
                                        snapshot_hash=row["snapshot_hash"], manifest=prepared.manifest, continuation_job=job)
                return
            result = await asyncio.to_thread(self._execute_prepared, prepared, cancelled)
            await self.jobs.complete(job, result)

        pulse = asyncio.create_task(heartbeat())
        work = asyncio.create_task(execute())
        try:
            done, _ = await asyncio.wait((pulse, work), return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                await work
            else:
                # Stop a queued or active asynchronous input read before its
                # stale worker can prepare/enqueue another generation. CPU work
                # observes the same cancellation event cooperatively.
                cancelled.set()
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await pulse
        except asyncio.CancelledError:
            cancelled.set()
            raise
        except LostReportLease:
            cancelled.set()
        except (ReportInputsUnavailable, ScanEvidenceError) as exc:
            self._log_input_failure(exc, combo_id=job["combo_id"],
                                    session_date=job["session_date"], job_id=job["job_id"])
            with suppress(LostReportLease):
                await self.jobs.fail(job, reason=exc.code, retryable=not exc.code.startswith("SCAN_") and exc.code not in {
                    "REPORT_SCAN_ARCHIVE_UNAVAILABLE", "REPORT_SCREENER_REVISION_CHANGED",
                    "REPORT_SOURCE_UNAVAILABLE", "REPORT_REPLAY_UNSUPPORTED", "REPORT_CANCELLED", "REPORT_ENGINE_CHANGED",
                    "REPORT_INSTRUMENT_REFERENCE_UNRESOLVED"},
                    retry_on_timer=exc.code in _TRANSIENT_INPUT_ERRORS)
        except ValueError as exc:
            code = str(exc)
            capital_pending = code in {'REPORT_PORTFOLIO_PREVIOUS_DAY_PENDING','REPORT_PORTFOLIO_CAPITAL_CHANGED'}
            if not capital_pending:
                LOGGER.exception('Combination report execution rejected', extra={'job_id': job['job_id']})
            with suppress(LostReportLease):
                await self.jobs.fail(job, reason=code if capital_pending else 'REPORT_EXECUTION_FAILED',
                                     retry_on_timer=not capital_pending)
        except Exception:
            LOGGER.exception("Combination report job failed", extra={"job_id": job["job_id"]})
            with suppress(LostReportLease):
                await self.jobs.fail(job, reason="REPORT_EXECUTION_FAILED", retry_on_timer=True)
        finally:
            cancelled.set()
            self._running.pop(job["job_id"], None)
            pulse.cancel()
            work.cancel()
            await asyncio.gather(pulse, work, return_exceptions=True)

    async def _schedule_loop(self):
        while not self._stopping:
            self._wake.clear()
            # An actual session deadline is independent of planning success.
            # Only infrastructure errors receive a recovery timer; healthy idle
            # workers and business/input failures remain source-event driven.
            try:
                deadline = await self._next_session_boundary()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Combination report calendar unavailable")
                deadline = self.clock() + timedelta(minutes=1)
            try:
                await self._resume_inputs()
                await self.schedule_once()
            except asyncio.CancelledError:
                raise
            except ValueError:
                LOGGER.exception("Combination report planning inputs unavailable")
            except Exception:
                LOGGER.exception("Combination report planning failed")
                retry_at = self.clock() + timedelta(minutes=1)
                deadline = retry_at if deadline is None else min(deadline, retry_at)
            try:
                delay = None if deadline is None else max(0, (deadline-self.clock()).total_seconds())
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _worker_loop(self):
        while not self._stopping:
            changed = self._jobs_changed
            deadline = None
            try:
                job = await self.jobs.claim()
                if job is not None:
                    await self.run_claimed(job)
                    continue
                next_deadline = getattr(self.jobs, 'next_lease_deadline', None)
                if callable(next_deadline):
                    deadline = await next_deadline(exclude=tuple(self._running))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Combination report worker failed")
                deadline = self.clock() + timedelta(minutes=1)
            try:
                delay = None if deadline is None else max(0, (deadline-self.clock()).total_seconds())+.01
                await asyncio.wait_for(changed.wait(), timeout=delay)
            except TimeoutError:
                pass


