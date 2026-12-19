"""Durable, fenced combination report jobs; no broker or order writes.

Only a completely verified day can replace an active report revision. A lease
belongs to one database job; cancelling/expiring/reclaiming it fences old work.
The application supplies the historical runner and immutable input manifests.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import wraps
import hashlib
import json
import logging
from typing import Any, Mapping
from uuid import uuid4

from sqlalchemy.exc import OperationalError

from ati_shared_sdk.database import BaseRepository

_UNSET_HEAD = object()

COMPLETE_STATES = frozenset({"COMPLETE", "COMPLETE_NO_SELECTION", "COMPLETE_NO_TRADES"})
TRANSIENT_INPUT_ERRORS = frozenset({
    "REPORT_SCREENERS_UNAVAILABLE", "REPORT_SCAN_DISCOVERY_UNAVAILABLE",
    "REPORT_HISTORY_UNAVAILABLE", "REPORT_HISTORY_PROVIDER_UNAVAILABLE", "REPORT_INPUT_PREPARATION_FAILED",
    "REPORT_INSTRUMENT_REFERENCE_UNAVAILABLE",
})


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


def input_digest(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def calculation_configuration(row):
    """Freeze user-controlled inputs, separately from background result revisions."""
    start = row.get('history_start')
    return {'snapshotHash': row['snapshot_hash'], 'historyStart': str(start) if start is not None else None,
            'instrumentSpecPolicy': row.get('instrument_spec_policy', 'historical-only'),
            'autoUpdate': bool(row.get('auto_update', False))}


def utc_sql(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("REPORT_CLOCK_INVALID")
    return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


class LostReportLease(RuntimeError):
    pass


def _retry_deadlocked_transaction(operation):
    @wraps(operation)
    async def retry(self, *args, **kwargs):
        # MariaDB rolls back the whole transaction on 1213. An interrupted
        # connection can leave the commit outcome unknown and is not retried.
        for delay in (*self._retry_policy.delays()[:-1], None):
            try:
                return await operation(self, *args, **kwargs)
            except OperationalError as error:
                if delay is None or getattr(error.orig, 'args', ())[:1] != (1213,):
                    raise
                await asyncio.sleep(delay)
    return retry


@dataclass(frozen=True)
class ReportDayResult:
    state: str
    net_pnl: Decimal
    trade_count: int
    evidence: Mapping[str, Any]
    gross_pnl: Decimal | None = None
    fees: Decimal | None = None
    price_view: str | None = None

    def __post_init__(self):
        if self.state not in COMPLETE_STATES:
            raise ValueError("REPORT_DAY_INCOMPLETE")
        if not isinstance(self.net_pnl, Decimal) or not self.net_pnl.is_finite():
            raise ValueError("REPORT_PNL_INVALID")
        if (not isinstance(self.gross_pnl, Decimal) or not self.gross_pnl.is_finite()
                or not isinstance(self.fees, Decimal) or not self.fees.is_finite() or self.fees < 0):
            raise ValueError("REPORT_GROSS_FEE_EVIDENCE_MISSING")
        if abs(self.gross_pnl - self.fees - self.net_pnl) > Decimal("0.000001"):
            raise ValueError("REPORT_ACCOUNTING_MISMATCH")
        if self.price_view not in {None, "provider-unspecified"}:
            raise ValueError("REPORT_PRICE_VIEW_UNSUPPORTED")
        if type(self.trade_count) is not int or self.trade_count < 0:
            raise ValueError("REPORT_TRADE_COUNT_INVALID")
        if self.state in {"COMPLETE_NO_SELECTION", "COMPLETE_NO_TRADES"} and (self.net_pnl != 0 or self.trade_count):
            raise ValueError("REPORT_ZERO_RESULT_INVALID")
        if not self.evidence.get("inputHash") or not self.evidence.get("engineDigest"):
            raise ValueError("REPORT_RESULT_PROVENANCE_MISSING")
        # Freeze a JSON deep copy; caller mutation cannot change a committed result.
        object.__setattr__(self, "evidence", json.loads(canonical(self.evidence)))


class CombinationJobRepository(BaseRepository):
    def __init__(self, session_factory, *, on_updated=None):
        super().__init__(session_factory)
        self.on_updated = on_updated

    async def _notify(self, combo_id):
        if self.on_updated is not None:
            try:
                await self.on_updated(combo_id, "combination")
            except Exception:
                # Publication follows the commit. A notification outage must
                # neither rollback results nor turn a completed job into failure.
                logging.getLogger(__name__).exception("Report change notification failed")

    async def set_auto_update(self, combo_id: str, enabled: bool, expected_revision: int) -> None:
        """Pause new scheduling; already submitted work keeps its lease (design §3)."""
        async with self.session_factory() as session:
            combo = (await session.execute(
                "SELECT revision FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (combo_id,),
            )).mappings().first()
            if combo is None:
                raise KeyError("Combination not found")
            if combo["revision"] != expected_revision:
                raise ValueError("OPERATION_CONFLICT")
            await session.execute("""
                UPDATE report_combinations SET auto_update=?,revision=revision+1,updated_at=UTC_TIMESTAMP(6)
                WHERE combo_id=? AND local_scope='local'
            """, (enabled, combo_id))
        await self._notify(combo_id)

    async def current_inputs(self, combo_id: str) -> dict[str, dict[str, Any]]:
        rows = await self.fetch_all("""
            SELECT j.* FROM report_combination_job_heads h
            JOIN report_combination_jobs j ON j.job_id=h.desired_job_id WHERE h.combo_id=?
        """, (combo_id,))
        return {str(row["session_date"]): dict(row) for row in rows}

    async def request_result(self, combo_id: str, request_id: str):
        return await self.fetch_one(
            "SELECT * FROM report_combination_jobs WHERE combo_id=? AND request_id=?", (combo_id, request_id),
        )

    async def published_day_input(self, combo_id, session_date, snapshot_hash):
        """Read immutable inputs accepted by a published replay for this session."""
        row = await self.fetch_one("""
            SELECT j.job_id,j.input_hash,j.input_json FROM report_combination_day_results r
            JOIN report_combination_jobs j ON j.job_id=r.job_id AND j.combo_id=r.combo_id
                AND j.session_date=r.session_date AND j.input_hash=r.input_hash
            WHERE r.combo_id=? AND r.session_date=? AND j.snapshot_hash=?
            ORDER BY r.revision DESC LIMIT 1
        """, (combo_id, session_date, snapshot_hash))
        if row is None:
            return {}
        manifest = json.loads(row["input_json"])
        if input_digest(manifest) != row["input_hash"]:
            return {}
        # Capital changes can invalidate the old PnL without changing the
        # contract and market data evidence recorded by that run.
        return {**manifest, "publishedJobId": row["job_id"]}

    async def latest_feature_checkpoints(self, combo_id, before_date, snapshot_hash, engine_digest):
        """Use only a prior published revision of this local frozen combination.

        Checkpoints are derived accelerators inside the already fenced result;
        incomplete, failed or unpublished jobs never become continuation state.
        The SDK additionally verifies the full source prefix before adopting one.
        """
        row = await self.fetch_one("""
            SELECT r.evidence_json FROM report_combination_day_results r
            JOIN report_combination_days d ON d.combo_id=r.combo_id
                AND d.session_date=r.session_date AND d.active_revision=r.revision
            JOIN report_combination_jobs j ON j.job_id=r.job_id
            JOIN report_combinations c ON c.combo_id=r.combo_id AND c.local_scope='local'
            WHERE r.combo_id=? AND r.session_date<? AND j.snapshot_hash=?
                AND j.state='COMPLETE'
            ORDER BY r.session_date DESC LIMIT 1
        """, (combo_id, before_date, snapshot_hash))
        if row is None:
            return {}
        evidence = json.loads(row["evidence_json"])
        if evidence.get("engineDigest") != engine_digest:
            return {}
        return {
            instance["inputManifest"]["instrument"]["instrumentId"]: instance["featureCheckpoint"]
            for instance in evidence.get("instances", [])
            if instance.get("featureCheckpoint") is not None
        }

    async def ensure_schema(self):
        await self.execute("""
            CREATE TABLE IF NOT EXISTS report_combination_input_queue (
                queue_id INT PRIMARY KEY
            )
        """)
        # A duplicate INSERT takes a record lock in InnoDB. Avoid blocking a
        # replica's startup behind an already-running (potentially slow) fetch.
        if await self.fetch_one("SELECT queue_id FROM report_combination_input_queue WHERE queue_id=1") is None:
            await self.execute("INSERT IGNORE INTO report_combination_input_queue(queue_id) VALUES (1)")
        await self.execute("""
            CREATE TABLE IF NOT EXISTS report_combination_calculations (
                combo_id VARCHAR(64) NOT NULL, request_id VARCHAR(64) NOT NULL,
                result_json LONGTEXT NOT NULL,
                PRIMARY KEY(combo_id,request_id)
            )
        """)
        await self.execute("""
            CREATE TABLE IF NOT EXISTS report_combination_jobs (
                job_id VARCHAR(64) PRIMARY KEY, combo_id VARCHAR(64) NOT NULL,
                session_date DATE NOT NULL, snapshot_hash VARCHAR(64) NOT NULL,
                input_hash VARCHAR(64) NOT NULL, input_json LONGTEXT NOT NULL,
                generation BIGINT NOT NULL,
                request_id VARCHAR(64) NULL,
                state VARCHAR(40) NOT NULL, attempt INT NOT NULL DEFAULT 0,
                lease_token VARCHAR(64) NULL, lease_until DATETIME(6) NULL,
                next_retry_at DATETIME(6) NULL, reason VARCHAR(191) NULL,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                UNIQUE KEY uq_report_day_generation(combo_id, session_date, generation),
                UNIQUE KEY uq_report_manual_request(combo_id,request_id),
                KEY ix_report_jobs_due(state, next_retry_at, lease_until)
            )
        """)
        await self.execute("""
            CREATE TABLE IF NOT EXISTS report_combination_job_heads (
                combo_id VARCHAR(64) NOT NULL, session_date DATE NOT NULL,
                desired_job_id VARCHAR(64) NOT NULL, generation BIGINT NOT NULL,
                PRIMARY KEY(combo_id,session_date)
            )
        """)
        await self.execute("""
            CREATE TABLE IF NOT EXISTS report_combination_day_results (
                job_id VARCHAR(64) PRIMARY KEY, combo_id VARCHAR(64) NOT NULL,
                session_date DATE NOT NULL, revision BIGINT NOT NULL,
                input_hash VARCHAR(64) NOT NULL, state VARCHAR(40) NOT NULL,
                net_pnl DECIMAL(28,10) NOT NULL, trade_count INT NOT NULL,
                gross_pnl DECIMAL(28,10) NOT NULL, fees DECIMAL(28,10) NOT NULL,
                price_view VARCHAR(64) NULL,
                evidence_json LONGTEXT NOT NULL,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                UNIQUE KEY uq_report_day_revision(combo_id, session_date, revision)
            )
        """)

    async def enqueue(self, *, combo_id: str, session_date: date, snapshot_hash: str,
                      manifest: Mapping[str, Any], continuation_job: Mapping[str, Any] | None = None,
                      expected_head_job_id: Any = _UNSET_HEAD,
                      manual_request_id: str | None = None, expected_revision: int | None = None) -> dict[str, Any]:
        digest = input_digest(manifest)
        identity = f"rjob-{uuid4().hex}"
        async with self.session_factory() as session:
            combo = (await session.execute(
                "SELECT snapshot_hash,auto_update,revision FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (combo_id,),
            )).mappings().first()
            if combo is None:
                raise KeyError("Combination not found")
            if combo["snapshot_hash"] != snapshot_hash:
                raise ValueError("REPORT_SNAPSHOT_CHANGED")
            if manual_request_id is not None:
                if (not 16 <= len(manual_request_id) <= 64
                        or any(not (char.isalnum() or char == '-') for char in manual_request_id)
                        or expected_revision is None):
                    raise ValueError("REPORT_REPLAN_REQUEST_INVALID")
                prior = (await session.execute(
                    "SELECT * FROM report_combination_jobs WHERE combo_id=? AND request_id=?",
                    (combo_id, manual_request_id),
                )).mappings().first()
                if prior:
                    if str(prior["session_date"]) != session_date.isoformat():
                        raise ValueError("REPORT_REPLAN_REQUEST_CONFLICT")
                    return {**dict(prior), "reused": True}
                if combo["revision"] != expected_revision:
                    raise ValueError("OPERATION_CONFLICT")
                target = (await session.execute(
                    "SELECT combo_id FROM report_combination_days WHERE combo_id=? AND session_date=?",
                    (combo_id, session_date.isoformat()),
                )).mappings().first()
                if target is None:
                    raise KeyError("Report target day not found")
            if not combo["auto_update"] and continuation_job is None and manual_request_id is None:
                raise ValueError("REPORT_AUTO_UPDATE_DISABLED")
            await session.execute("""
                INSERT INTO report_combination_days(combo_id, session_date, state)
                VALUES (?, ?, 'QUEUED') ON DUPLICATE KEY UPDATE combo_id=combo_id
            """, (combo_id, session_date.isoformat()))
            await session.execute(
                "SELECT combo_id FROM report_combination_days WHERE combo_id=? AND session_date=? FOR UPDATE",
                (combo_id, session_date.isoformat()),
            )
            head = (await session.execute(
                "SELECT * FROM report_combination_job_heads WHERE combo_id=? AND session_date=? FOR UPDATE",
                (combo_id, session_date.isoformat()),
            )).mappings().first()
            if continuation_job is not None:
                continuing = (await session.execute("""
                    SELECT job_id FROM report_combination_jobs WHERE job_id=? AND combo_id=? AND session_date=?
                        AND state='RUNNING' AND lease_token=? AND lease_until>UTC_TIMESTAMP(6) FOR UPDATE
                """, (continuation_job["job_id"], combo_id, session_date.isoformat(),
                      continuation_job["lease_token"]))).mappings().first()
                if continuing is None or head is None or head["desired_job_id"] != continuation_job["job_id"]:
                    raise LostReportLease("REPORT_CONTINUATION_LEASE_LOST")
            generation = int(head["generation"]) + 1 if head else 1
            if head:
                existing = (await session.execute(
                    "SELECT * FROM report_combination_jobs WHERE job_id=?",
                    (head["desired_job_id"],),
                )).mappings().first()
                recovered_archive = (existing and existing["state"] == "FAILED"
                                     and existing["reason"] == "REPORT_SCAN_ARCHIVE_UNAVAILABLE"
                                     and expected_head_job_id == existing["job_id"]
                                     and manifest.get("phase") == "SCHEDULED")
                if (existing and existing["input_hash"] == digest and existing["state"] != "CANCELLED"
                        and not recovered_archive):
                    return {**dict(existing), "reused": True}
            if (expected_head_job_id is not _UNSET_HEAD
                    and expected_head_job_id != (head["desired_job_id"] if head else None)):
                raise LostReportLease("REPORT_PLAN_CHANGED")
            # Supersede obsolete input, including a running lease. Old results
            # remain in the immutable revision table but stop contributing to
            # trusted metrics until the corrected complete input is published.
            await session.execute("""
                UPDATE report_combination_jobs SET state='SUPERSEDED', lease_token=NULL,
                    lease_until=NULL, updated_at=UTC_TIMESTAMP(6)
                WHERE combo_id=? AND session_date=? AND state IN ('QUEUED','RUNNING','WAITING_DATA')
            """, (combo_id, session_date.isoformat()))
            await session.execute("""
                INSERT INTO report_combination_jobs(job_id,combo_id,session_date,snapshot_hash,
                    input_hash,input_json,generation,request_id,state) VALUES (?,?,?,?,?,?,?,?,'QUEUED')
            """, (identity, combo_id, session_date.isoformat(), snapshot_hash, digest, canonical(manifest), generation,
                  manual_request_id))
            if head:
                await session.execute("""
                    UPDATE report_combination_job_heads SET desired_job_id=?,generation=?
                    WHERE combo_id=? AND session_date=?
                """, (identity, generation, combo_id, session_date.isoformat()))
            else:
                await session.execute("""
                    INSERT INTO report_combination_job_heads(combo_id,session_date,desired_job_id,generation)
                    VALUES (?,?,?,?)
                """, (combo_id, session_date.isoformat(), identity, generation))
            await session.execute("""
                UPDATE report_combination_days SET state='QUEUED',reason='REPORT_NEW_INPUT'
                WHERE combo_id=? AND session_date=?
            """, (combo_id, session_date.isoformat()))
            await session.execute("""
                UPDATE report_combinations SET revision=revision+1,updated_at=UTC_TIMESTAMP(6)
                WHERE combo_id=? AND local_scope='local'
            """, (combo_id,))
        await self._notify(combo_id)
        return {"job_id": identity, "combo_id": combo_id, "session_date": session_date,
                "snapshot_hash": snapshot_hash, "input_hash": digest,
                "input_json": canonical(manifest), "generation": generation,
                "state": "QUEUED", "reused": False}

    async def calculation_result(self, combo_id, request_id):
        row = await self.fetch_one(
            "SELECT result_json FROM report_combination_calculations WHERE combo_id=? AND request_id=?",
            (combo_id, request_id))
        return {**json.loads(row["result_json"]), "reused": True} if row else None

    async def enqueue_calculation(self, *, combo_id, snapshot_hash, manifests, skipped,
                                  expected_revision, request_id, history_anchor, expected_configuration=None):
        """One atomic user intent. Preserve origin and reuse unchanged day generations."""
        async with self.session_factory() as session:
            combo = (await session.execute(
                "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (combo_id,))).mappings().first()
            if combo is None:
                raise KeyError("Combination not found")
            prior = (await session.execute(
                "SELECT result_json FROM report_combination_calculations WHERE combo_id=? AND request_id=?",
                (combo_id, request_id))).mappings().first()
            if prior:
                return {**json.loads(prior["result_json"]), "reused": True}
            if (calculation_configuration(combo) != expected_configuration if expected_configuration is not None
                    else combo["revision"] != expected_revision):
                raise ValueError("OPERATION_CONFLICT")
            if combo["snapshot_hash"] != snapshot_hash:
                raise ValueError("REPORT_SNAPSHOT_CHANGED")
            jobs = []
            for supplied in manifests:
                manifest = {**supplied, "phase": "CALCULATE_REQUEST",
                            "historyAnchorDate": history_anchor, "requestId": request_id}
                day = manifest["sessionDate"]
                existing = (await session.execute("""
                    SELECT j.* FROM report_combination_job_heads h
                    JOIN report_combination_jobs j ON j.job_id=h.desired_job_id
                    WHERE h.combo_id=? AND h.session_date=?
                """, (combo_id, day))).mappings().first()
                if existing:
                    old = json.loads(existing["input_json"])
                    keys = ("engineDigest", "scanPlanHash", "consumedScanHashes", "selectionPolicy",
                            "instrumentSpecPolicy", "instrumentReferenceRequest", "capitalDependencyRevisions")
                    if (existing["state"] not in {"FAILED", "CANCELLED", "WAITING_DATA", "SUPERSEDED"}
                            and all(old.get(k) == manifest.get(k) for k in keys)):
                        # This new intent has just verified the archive. Reuse
                        # the job, but release an obsolete outage backoff.
                        if existing["state"] == "QUEUED" and existing["reason"] in TRANSIENT_INPUT_ERRORS:
                            await session.execute("""
                                UPDATE report_combination_jobs SET next_retry_at=NULL,reason=NULL,
                                    updated_at=UTC_TIMESTAMP(6) WHERE job_id=? AND state='QUEUED'
                            """, (existing["job_id"],))
                            await session.execute("""
                                UPDATE report_combination_days SET reason=NULL
                                WHERE combo_id=? AND session_date=? AND state='QUEUED'
                            """, (combo_id, day))
                            existing = {**existing, "reason": None, "next_retry_at": None}
                        jobs.append(self._public_job(existing))
                        continue
                generation = int(existing["generation"]) + 1 if existing else 1
                identity = f"rjob-{uuid4().hex}"
                await session.execute("""
                    INSERT INTO report_combination_days(combo_id,session_date,state)
                    VALUES (?,?,'QUEUED') ON DUPLICATE KEY UPDATE combo_id=combo_id
                """, (combo_id, day))
                await session.execute("""
                    UPDATE report_combination_jobs SET state='SUPERSEDED',lease_token=NULL,lease_until=NULL
                    WHERE combo_id=? AND session_date=? AND state IN ('QUEUED','RUNNING','WAITING_DATA')
                """, (combo_id, day))
                await session.execute("""
                    INSERT INTO report_combination_jobs(job_id,combo_id,session_date,snapshot_hash,
                        input_hash,input_json,generation,state) VALUES (?,?,?,?,?,?,?,'QUEUED')
                """, (identity, combo_id, day, snapshot_hash, input_digest(manifest), canonical(manifest), generation))
                if existing:
                    await session.execute("""
                        UPDATE report_combination_job_heads SET desired_job_id=?,generation=?
                        WHERE combo_id=? AND session_date=?
                    """, (identity, generation, combo_id, day))
                else:
                    await session.execute("""
                        INSERT INTO report_combination_job_heads(combo_id,session_date,desired_job_id,generation)
                        VALUES (?,?,?,?)
                    """, (combo_id, day, identity, generation))
                await session.execute("""
                    UPDATE report_combination_days SET state='QUEUED',reason='REPORT_NEW_INPUT'
                    WHERE combo_id=? AND session_date=?
                """, (combo_id, day))
                jobs.append({"jobId": identity, "sessionDate": day, "state": "QUEUED", "reason": None})
            # Expose unavailable dates without replacing any existing result or
            # manufacturing a zero-PnL day. Discovery is not replay eligibility.
            for exclusion in skipped:
                await session.execute("""
                    INSERT INTO report_combination_days(combo_id,session_date,state,reason)
                    VALUES (?,?,'WAITING_DATA',?) ON DUPLICATE KEY UPDATE combo_id=combo_id
                """, (combo_id, exclusion["sessionDate"], exclusion["reason"]))
            # No eligible input never freezes an origin.
            if manifests or skipped:
                await session.execute("""
                    UPDATE report_combinations SET history_start=COALESCE(history_start,?),
                        revision=revision+1,updated_at=UTC_TIMESTAMP(6)
                    WHERE combo_id=? AND local_scope='local'
                """, (history_anchor if manifests else None, combo_id))
            result = {"comboId": combo_id, "reused": False, "jobs": jobs,
                      "eligibleDays": len(manifests), "skipped": skipped,
                      "historyStart": history_anchor if manifests else
                          (str(combo["history_start"]) if combo.get("history_start") else None)}
            await session.execute("""
                INSERT INTO report_combination_calculations(combo_id,request_id,result_json) VALUES (?,?,?)
            """, (combo_id, request_id, canonical(result)))
        await self._notify(combo_id)
        return result

    async def initial_history_result(self, combo_id: str, start_date: date, end_date: date):
        rows = await self.fetch_all("""
            SELECT j.* FROM report_combination_jobs j
            JOIN report_combinations c ON c.combo_id=j.combo_id AND c.local_scope='local'
            WHERE j.combo_id=? AND j.generation=1 ORDER BY j.session_date
        """, (combo_id,))
        initial = next((json.loads(row["input_json"]) for row in rows
                        if json.loads(row["input_json"]).get("phase") == "INITIAL_HISTORY_REQUEST"), None)
        if initial is None:
            return None
        bounds = {"startDate": start_date.isoformat(), "endDate": end_date.isoformat()}
        if initial.get("historyRange") != bounds:
            raise ValueError("REPORT_HISTORY_ALREADY_INITIALIZED")
        current = await self.current_inputs(combo_id)
        return {"comboId": combo_id, **bounds, "reused": True,
                "jobs": [self._public_job(current[day]) for day in sorted(current)
                         if bounds["startDate"] <= day <= bounds["endDate"]]}

    async def enqueue_initial_history(self, *, combo_id: str, start_date: date, end_date: date,
                                      snapshot_hash: str, manifests: list[Mapping[str, Any]],
                                      expected_revision: int, request_id: str) -> dict[str, Any]:
        """Atomically freeze the initial anchor and submit bounded jobs, even while paused.

        This is deliberately separate from replan: it can only initialize an empty
        combination. Existing history, runtime state origins and results never move.
        Range metadata remains in immutable job inputs after worker continuation.
        """
        if (not 16 <= len(request_id) <= 64
                or any(not (c.isascii() and (c.isalnum() or c == '-')) for c in request_id)):
            raise ValueError("REPORT_BACKFILL_REQUEST_INVALID")
        if not 0 <= (end_date - start_date).days < 366 or not manifests:
            raise ValueError("REPORT_BACKFILL_RANGE_INVALID")
        bounds = {"startDate": start_date.isoformat(), "endDate": end_date.isoformat()}
        async with self.session_factory() as session:
            combo = (await session.execute(
                "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (combo_id,),
            )).mappings().first()
            if combo is None:
                raise KeyError("Combination not found")
            if combo["snapshot_hash"] != snapshot_hash:
                raise ValueError("REPORT_SNAPSHOT_CHANGED")
            existing = (await session.execute(
                "SELECT * FROM report_combination_jobs WHERE combo_id=? ORDER BY generation,session_date",
                (combo_id,),
            )).mappings().all()
            initial = [row for row in existing
                       if json.loads(row["input_json"]).get("phase") == "INITIAL_HISTORY_REQUEST"]
            if initial:
                frozen = json.loads(initial[0]["input_json"])
                if frozen.get("historyRange") != bounds:
                    raise ValueError("REPORT_HISTORY_ALREADY_INITIALIZED")
                # A new browser intent for the same initial range is also harmless.
                rows = (await session.execute("""
                    SELECT j.* FROM report_combination_job_heads h
                    JOIN report_combination_jobs j ON j.job_id=h.desired_job_id
                    WHERE h.combo_id=? AND h.session_date>=? AND h.session_date<=?
                    ORDER BY h.session_date
                """, (combo_id, bounds["startDate"], bounds["endDate"]))).mappings().all()
                return {"comboId": combo_id, **bounds, "reused": True,
                        "jobs": [self._public_job(row) for row in rows]}
            target = (await session.execute(
                "SELECT combo_id FROM report_combination_days WHERE combo_id=? LIMIT 1", (combo_id,),
            )).mappings().first()
            if target is not None or combo["history_start"] is not None or existing:
                raise ValueError("REPORT_HISTORY_ALREADY_INITIALIZED")
            if combo["revision"] != expected_revision:
                raise ValueError("OPERATION_CONFLICT")
            jobs = []
            for supplied in manifests:
                manifest = {**supplied, "phase": "INITIAL_HISTORY_REQUEST", "historyRange": bounds,
                            "requestId": request_id, "historyAnchorDate": bounds["startDate"]}
                day = date.fromisoformat(manifest["sessionDate"])
                if (not start_date <= day <= end_date or manifest.get("comboId") != combo_id
                        or manifest.get("snapshotHash") != snapshot_hash):
                    raise ValueError("REPORT_BACKFILL_RANGE_INVALID")
                identity = f"rjob-{uuid4().hex}"
                per_day_request = input_digest({"backfillRequest": request_id, "day": day.isoformat()})
                await session.execute("""
                    INSERT INTO report_combination_days(combo_id,session_date,state)
                    VALUES (?,?,'QUEUED')
                """, (combo_id, day.isoformat()))
                await session.execute("""
                    INSERT INTO report_combination_jobs(job_id,combo_id,session_date,snapshot_hash,
                        input_hash,input_json,generation,request_id,state) VALUES (?,?,?,?,?,?,1,?,'QUEUED')
                """, (identity, combo_id, day.isoformat(), snapshot_hash, input_digest(manifest),
                      canonical(manifest), per_day_request))
                await session.execute("""
                    INSERT INTO report_combination_job_heads(combo_id,session_date,desired_job_id,generation)
                    VALUES (?,?,?,1)
                """, (combo_id, day.isoformat(), identity))
                jobs.append({"jobId": identity, "sessionDate": day.isoformat(), "state": "QUEUED", "reason": None})
            await session.execute("""
                UPDATE report_combinations SET history_start=?,revision=revision+1,updated_at=UTC_TIMESTAMP(6)
                WHERE combo_id=? AND local_scope='local'
            """, (bounds["startDate"], combo_id))
        await self._notify(combo_id)
        return {"comboId": combo_id, **bounds, "reused": False, "jobs": jobs}

    @staticmethod
    def _public_job(row):
        return {"jobId": row["job_id"], "sessionDate": str(row["session_date"]),
                "state": row["state"], "reason": row.get("reason")}

    @_retry_deadlocked_transaction
    async def claim(self, *, lease_seconds: int = 120) -> dict[str, Any] | None:
        if not 10 <= lease_seconds <= 3600:
            raise ValueError("REPORT_LEASE_INVALID")
        # Read candidates without holding a transaction during input execution.
        candidates = await self.fetch_all("""
            SELECT job_id,combo_id,session_date FROM report_combination_jobs
            WHERE (state='QUEUED' AND
                   (next_retry_at IS NULL OR next_retry_at<=UTC_TIMESTAMP(6)))
               OR (state='RUNNING' AND lease_until<=UTC_TIMESTAMP(6))
            ORDER BY created_at,session_date,job_id LIMIT 20
        """)
        for candidate in candidates:
            token = uuid4().hex
            async with self.session_factory() as session:
                await session.execute(
                    "SELECT combo_id FROM report_combinations WHERE combo_id=? FOR UPDATE",
                    (candidate["combo_id"],),
                )
                await session.execute(
                    "SELECT combo_id FROM report_combination_days WHERE combo_id=? AND session_date=? FOR UPDATE",
                    (candidate["combo_id"], candidate["session_date"]),
                )
                result = await session.execute("""
                    UPDATE report_combination_jobs SET state='RUNNING',lease_token=?,
                        lease_until=TIMESTAMPADD(SECOND,?,UTC_TIMESTAMP(6)),attempt=attempt+1,
                        reason=NULL,updated_at=UTC_TIMESTAMP(6)
                    WHERE job_id=? AND ((state='QUEUED' AND
                          (next_retry_at IS NULL OR next_retry_at<=UTC_TIMESTAMP(6)))
                          OR (state='RUNNING' AND lease_until<=UTC_TIMESTAMP(6)))
                """, (token, lease_seconds, candidate["job_id"]))
                if result.rowcount != 1:
                    continue
                job = (await session.execute(
                    "SELECT * FROM report_combination_jobs WHERE job_id=?", (candidate["job_id"],),
                )).mappings().first()
                await session.execute("""
                    UPDATE report_combination_days SET state='RUNNING',reason=NULL
                    WHERE combo_id=? AND session_date=?
                """, (candidate["combo_id"], candidate["session_date"]))
                await session.execute("""
                    UPDATE report_combinations SET revision=revision+1,updated_at=UTC_TIMESTAMP(6) WHERE combo_id=?
                """, (candidate["combo_id"],))
            await self._notify(candidate["combo_id"])
            return dict(job)
        return None

    async def resume_waiting_inputs(self):
        """Source recovery releases waiting inputs and obsolete outage backoffs."""
        # A market.history hint can be emitted by another report's successful
        # capture. It does not prove coverage for this failed range. Preserve
        # its existing deadline so unrelated reports cannot drive an error loop.
        codes = tuple(sorted(TRANSIENT_INPUT_ERRORS - {"REPORT_HISTORY_UNAVAILABLE"}))
        placeholders = ','.join('?' for _ in codes)
        await self._resume_current_jobs("""
            (j.state='WAITING_DATA' AND COALESCE(j.reason,'') NOT IN
                    ('REPORT_PORTFOLIO_PREVIOUS_DAY_PENDING','REPORT_PORTFOLIO_CAPITAL_CHANGED',
                     'REPORT_SCAN_REQUEST_INVALID','REPORT_SCREENERS_ACCESS_DENIED')) OR
                   (j.state='QUEUED' AND j.next_retry_at IS NOT NULL AND j.reason IN (
            """ + placeholders + "))", codes)

    async def resume_portfolio_dependencies(self):
        # A completed predecessor is the event that releases the next day.
        # Missing or failed market evidence remains a blocker, never zero PnL.
        # MariaDB can compare JSON scalar wrappers from different columns as
        # unequal even for identical bytes. Compare the extracted hash text.
        await self._resume_current_jobs("""
            j.state='WAITING_DATA' AND j.reason IN
                ('REPORT_PORTFOLIO_PREVIOUS_DAY_PENDING','REPORT_PORTFOLIO_CAPITAL_CHANGED')
            AND NOT EXISTS (SELECT 1 FROM report_combination_days d
                LEFT JOIN report_combination_day_results r ON r.combo_id=d.combo_id
                    AND r.session_date=d.session_date AND r.revision=d.active_revision
                WHERE d.combo_id=j.combo_id AND d.session_date<j.session_date
                AND (d.state NOT IN ('COMPLETE','COMPLETE_NO_SELECTION','COMPLETE_NO_TRADES')
                    OR r.evidence_json IS NULL OR JSON_EXTRACT(r.evidence_json,'$.engineDigest') IS NULL
                    OR JSON_UNQUOTE(JSON_EXTRACT(r.evidence_json,'$.engineDigest'))<>JSON_UNQUOTE(JSON_EXTRACT(j.input_json,'$.engineDigest')))
                AND COALESCE(d.reason,'') NOT LIKE 'SCAN_%'
                AND COALESCE(d.reason,'') NOT IN ('REPORT_SCAN_ARCHIVE_UNAVAILABLE',
                    'REPORT_SCREENER_REVISION_CHANGED','REPORT_BEFORE_FROZEN_ORIGIN'))""")

    async def _resume_current_jobs(self, eligibility_sql, params=()):
        candidates = await self.fetch_all("""
            SELECT DISTINCT j.combo_id FROM report_combination_jobs j
            JOIN report_combination_job_heads h ON h.combo_id=j.combo_id AND h.desired_job_id=j.job_id
            WHERE (""" + eligibility_sql + ") ORDER BY j.combo_id", params)
        for candidate in candidates:
            await self._resume_combination_jobs(candidate['combo_id'], eligibility_sql, params)

    @_retry_deadlocked_transaction
    async def _resume_combination_jobs(self, combo_id, eligibility_sql, params):
        async with self.session_factory() as session:
            # Use the same first lock as claim and completion. Recheck the
            # head and inputs after taking it, because the candidate read was unlocked.
            locked = await session.execute(
                "SELECT combo_id FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (combo_id,),
            )
            if locked.mappings().first() is None:
                return
            await session.execute("""
                UPDATE report_combination_jobs AS j
                SET state='QUEUED',next_retry_at=NULL,updated_at=UTC_TIMESTAMP(6)
                WHERE j.combo_id=? AND (""" + eligibility_sql + """)
                AND j.job_id IN (SELECT desired_job_id FROM report_combination_job_heads WHERE combo_id=?)
            """, (combo_id, *params, combo_id))

    async def next_lease_deadline(self, *, exclude=()):
        placeholders = ','.join('?' for _ in exclude)
        predicate = ' AND j.job_id NOT IN ('+placeholders+')' if exclude else ''
        row = await self.fetch_one("""
            SELECT MIN(CASE WHEN j.state='RUNNING' THEN j.lease_until
                            ELSE j.next_retry_at END) AS deadline
            FROM report_combination_jobs j
            JOIN report_combination_job_heads h ON h.desired_job_id=j.job_id
            WHERE (j.state='RUNNING' OR (j.state='QUEUED' AND j.next_retry_at IS NOT NULL))
            """+predicate, tuple(exclude))
        value = row.get('deadline') if row else None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value

    async def heartbeat(self, job_id: str, token: str, *, lease_seconds: int = 120) -> None:
        result = await self.execute("""
            UPDATE report_combination_jobs SET lease_until=TIMESTAMPADD(SECOND,?,UTC_TIMESTAMP(6)),
                updated_at=UTC_TIMESTAMP(6)
            WHERE job_id=? AND state='RUNNING' AND lease_token=? AND lease_until>UTC_TIMESTAMP(6)
        """, (lease_seconds, job_id, token))
        if result.rowcount != 1:
            raise LostReportLease("REPORT_LEASE_LOST")

    @_retry_deadlocked_transaction
    async def complete(self, job: Mapping[str, Any], result: ReportDayResult) -> None:
        if result.evidence["inputHash"] != job["input_hash"]:
            raise ValueError("REPORT_RESULT_INPUT_MISMATCH")
        async with self.session_factory() as session:
            # Same lock order as enqueue: combo, day, then job.
            combo = (await session.execute(
                "SELECT snapshot_hash,auto_update FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (job["combo_id"],),
            )).mappings().first()
            if combo is None or combo["snapshot_hash"] != job["snapshot_hash"]:
                raise ValueError("REPORT_SNAPSHOT_CHANGED")
            manifest = result.evidence.get('manifest', {})
            portfolio = manifest.get('executionScope') == 'SCREENER_PORTFOLIO'
            if portfolio:
                from .combination_capital import CAPITAL_QUERY, capital_carry
                prior = (await session.execute(CAPITAL_QUERY, (job['combo_id'], job['session_date']))).mappings().all()
                expected = manifest['capitalCarry']
                actual = capital_carry(prior, expected['initialCash'], result.evidence['engineDigest'])
                if actual != expected:
                    raise ValueError('REPORT_PORTFOLIO_CAPITAL_CHANGED')
            day = (await session.execute(
                "SELECT active_revision FROM report_combination_days WHERE combo_id=? AND session_date=? FOR UPDATE",
                (job["combo_id"], job["session_date"]),
            )).mappings().first()
            updated = await session.execute("""
                UPDATE report_combination_jobs SET state='COMPLETE',lease_token=NULL,
                    lease_until=NULL,updated_at=UTC_TIMESTAMP(6)
                WHERE job_id=? AND state='RUNNING' AND lease_token=? AND lease_until>UTC_TIMESTAMP(6)
            """, (job["job_id"], job["lease_token"]))
            if updated.rowcount != 1:
                raise LostReportLease("REPORT_LEASE_LOST")
            revision = int(day["active_revision"]) + 1
            await session.execute("""
                INSERT INTO report_combination_day_results(job_id,combo_id,session_date,revision,
                    input_hash,state,net_pnl,trade_count,evidence_json,gross_pnl,fees,price_view) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, (job["job_id"], job["combo_id"], job["session_date"], revision,
                  job["input_hash"], result.state, str(result.net_pnl), result.trade_count,
                  canonical(result.evidence), str(result.gross_pnl), str(result.fees), result.price_view))
            await session.execute("""
                UPDATE report_combination_days SET state=?,reason=NULL,net_pnl=?,trade_count=?,active_revision=?
                WHERE combo_id=? AND session_date=?
            """, (result.state, str(result.net_pnl), result.trade_count, revision,
                  job["combo_id"], job["session_date"]))
            await session.execute("""
                UPDATE report_combinations SET revision=revision+1,updated_at=UTC_TIMESTAMP(6)
                WHERE combo_id=? AND local_scope='local'
            """, (job["combo_id"],))
            if portfolio:
                # Old later revisions remain archived, but cannot contribute
                # trusted performance after their capital predecessor changes.
                await session.execute("""UPDATE report_combination_jobs SET state='WAITING_DATA',
                    reason='REPORT_PORTFOLIO_CAPITAL_CHANGED',lease_token=NULL,lease_until=NULL,next_retry_at=NULL
                    WHERE combo_id=? AND session_date>? AND job_id IN (
                        SELECT h.desired_job_id FROM report_combination_job_heads h
                        JOIN report_combination_days d ON d.combo_id=h.combo_id AND d.session_date=h.session_date
                        WHERE h.combo_id=? AND h.session_date>?
                        AND COALESCE(d.reason,'') NOT LIKE 'SCAN_%'
                        AND COALESCE(d.reason,'') NOT IN ('REPORT_SCAN_ARCHIVE_UNAVAILABLE','REPORT_SCREENER_REVISION_CHANGED'))
                    AND state IN ('COMPLETE','QUEUED','RUNNING','WAITING_DATA')""",
                    (job['combo_id'], job['session_date'], job['combo_id'], job['session_date']))
                await session.execute("""UPDATE report_combination_days SET state='WAITING_DATA',
                    reason='REPORT_PORTFOLIO_CAPITAL_CHANGED' WHERE combo_id=? AND session_date>?
                    AND state IN ('COMPLETE','COMPLETE_NO_TRADES','COMPLETE_NO_SELECTION','QUEUED','RUNNING','WAITING_DATA')
                    AND COALESCE(reason,'') NOT LIKE 'SCAN_%'
                    AND COALESCE(reason,'') NOT IN ('REPORT_SCAN_ARCHIVE_UNAVAILABLE','REPORT_SCREENER_REVISION_CHANGED')""",
                    (job['combo_id'],job['session_date']))
        await self._notify(job["combo_id"])

    @_retry_deadlocked_transaction
    async def fail(self, job: Mapping[str, Any], *, reason: str, retryable: bool = True,
                   retry_on_timer: bool = False) -> None:
        # Store bounded machine codes, never raw broker errors or credentials.
        if not reason or len(reason) > 191 or any(not (c.isalnum() or c == '_') for c in reason):
            reason = "REPORT_EXECUTION_FAILED"
        delay = min(3600, 300 * 2 ** min(4, max(0, int(job.get("attempt", 1)) - 1)))
        timed_retry = retryable and retry_on_timer
        state = "QUEUED" if timed_retry else "WAITING_DATA" if retryable else "FAILED"
        async with self.session_factory() as session:
            await session.execute(
                "SELECT combo_id FROM report_combinations WHERE combo_id=? FOR UPDATE",
                (job["combo_id"],),
            )
            await session.execute(
                "SELECT combo_id FROM report_combination_days WHERE combo_id=? AND session_date=? FOR UPDATE",
                (job["combo_id"], job["session_date"]),
            )
            result = await session.execute("""
                UPDATE report_combination_jobs SET state=?,reason=?,lease_token=NULL,lease_until=NULL,
                    next_retry_at=CASE WHEN ?=1 THEN TIMESTAMPADD(SECOND,?,UTC_TIMESTAMP(6)) ELSE NULL END,
                    updated_at=UTC_TIMESTAMP(6)
                WHERE job_id=? AND state='RUNNING' AND lease_token=? AND lease_until>UTC_TIMESTAMP(6)
            """, (state, reason, int(timed_retry), delay, job["job_id"], job["lease_token"]))
            if result.rowcount != 1:
                raise LostReportLease("REPORT_LEASE_LOST")
            await session.execute("""
                UPDATE report_combination_days SET state=?,reason=? WHERE combo_id=? AND session_date=?
            """, (state, reason, job["combo_id"], job["session_date"]))
            await session.execute("""
                UPDATE report_combinations SET revision=revision+1,updated_at=UTC_TIMESTAMP(6) WHERE combo_id=?
            """, (job["combo_id"],))
        await self._notify(job["combo_id"])

    async def cancel(self, job_id: str) -> bool:
        job = await self.fetch_one("SELECT * FROM report_combination_jobs WHERE job_id=?", (job_id,))
        if job is None:
            return False
        async with self.session_factory() as session:
            await session.execute(
                "SELECT combo_id FROM report_combinations WHERE combo_id=? FOR UPDATE",
                (job["combo_id"],),
            )
            await session.execute(
                "SELECT combo_id FROM report_combination_days WHERE combo_id=? AND session_date=? FOR UPDATE",
                (job["combo_id"], job["session_date"]),
            )
            result = await session.execute("""
                UPDATE report_combination_jobs SET state='CANCELLED',lease_token=NULL,
                    lease_until=NULL,updated_at=UTC_TIMESTAMP(6)
                WHERE job_id=? AND state IN ('QUEUED','RUNNING','WAITING_DATA')
            """, (job_id,))
            if result.rowcount != 1:
                return False
            await session.execute("""
                UPDATE report_combination_days SET state='CANCELLED',reason='REPORT_CANCELLED'
                WHERE combo_id=? AND session_date=?
            """, (job["combo_id"], job["session_date"]))
            await session.execute("""
                UPDATE report_combinations SET revision=revision+1,updated_at=UTC_TIMESTAMP(6)
                WHERE combo_id=? AND local_scope='local'
            """, (job["combo_id"],))
        await self._notify(job["combo_id"])
        return True


