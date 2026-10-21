"""Transactional immutable plan and whole-revision persistence owned by Screeners."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
import json
from typing import Any

from ati_shared_sdk.common.screener_report_replay import ScanEvidenceError, ScanRevision

from .report_archive import (
    ReportScanPlan, archive_response, canonical_json, scan_event_hash,
    scan_from_payload, scan_to_payload, validate_scan_plan,
)


def _document(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, (str, bytes)) else dict(value)


class ReportScanArchiveRepositoryMixin:
    """No UPDATE or DELETE path exists for archived evidence.

    The immutable day row is also the per-day transaction lock. Allocating the
    revision under this lock makes concurrent writers and process restarts safe.
    An entire revision, including every row, is one atomic JSON insert.
    """

    async def report_scan_days(self, screener_id: str, *, definition_hash: str,
                               after: date | None = None, limit: int = 200) -> dict[str, Any]:
        """Discover frozen evidence, including incomplete days, without inventing scans."""
        rows = await self.fetch_all(
            """SELECT session_date FROM screeners_report_scan_days
               WHERE screener_id=? AND definition_hash=? AND session_date>?
               ORDER BY session_date LIMIT ?""",
            (screener_id, definition_hash, after or date(1970, 1, 1), limit + 1))
        days = [str(row["session_date"]) for row in rows[:limit]]
        return {"screenerId": screener_id, "definitionHash": definition_hash,
                "sessionDates": days, "nextCursor": days[-1] if len(rows) > limit else None}

    async def save_report_scan_plan(self, plan: ReportScanPlan) -> None:
        async with self.session_factory() as session:
            # An exact retry must not overwrite an earlier frozen plan. Read-back
            # checks both immutable identity and content, including after a race.
            await session.execute(
                """INSERT IGNORE INTO screeners_report_scan_days
                   (day_key, screener_id, definition_hash, session_date, plan_hash, plan_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (plan.day_key, plan.screener_id, plan.definition_hash, plan.session_date,
                 plan.content_hash, canonical_json(plan.to_payload())),
            )
            result = await session.execute(
                """SELECT plan_hash, plan_json FROM screeners_report_scan_days
                   WHERE day_key = ? FOR UPDATE""", (plan.day_key,))
            rows = await self._consume(result, many=False)
            if not rows or rows[0]["plan_hash"] != plan.content_hash or (
                    ReportScanPlan.from_payload(_document(rows[0]["plan_json"])).content_hash
                    != plan.content_hash):
                raise ScanEvidenceError("SCAN_PLAN_IMMUTABILITY_CONFLICT")
            await session.commit()

    async def append_report_scan_revision(self, plan: ReportScanPlan,
                                          scan: ScanRevision) -> ScanRevision:
        """Assign a monotone revision, or return an exact previously committed retry."""
        validate_scan_plan(plan, scan)
        event_hash = scan_event_hash(scan)
        async with self.session_factory() as session:
            result = await session.execute(
                """SELECT plan_hash FROM screeners_report_scan_days
                   WHERE day_key = ? FOR UPDATE""", (plan.day_key,))
            rows = await self._consume(result, many=False)
            if not rows or rows[0]["plan_hash"] != plan.content_hash:
                raise ScanEvidenceError("SCAN_PLAN_IMMUTABILITY_CONFLICT")
            result = await session.execute(
                """SELECT scan_json FROM screeners_report_scan_revisions
                   WHERE day_key = ? AND logical_scan_id = ? AND event_hash = ?""",
                (plan.day_key, scan.logical_scan_id, event_hash))
            retry = await self._consume(result, many=False)
            if retry:
                return scan_from_payload(_document(retry[0]["scan_json"]))
            result = await session.execute(
                """SELECT scan_json FROM screeners_report_scan_revisions
                   WHERE day_key = ? AND logical_scan_id = ?
                   ORDER BY revision DESC LIMIT 1""", (plan.day_key, scan.logical_scan_id))
            prior_rows = await self._consume(result, many=False)
            prior = scan_from_payload(_document(prior_rows[0]["scan_json"])) if prior_rows else None
            if prior is not None and scan.available_at <= prior.available_at:
                raise ScanEvidenceError("SCAN_REVISION_CLOCK_INVALID")
            if prior is not None and scan.observed_at < prior.observed_at:
                # Late enrichment from an earlier runtime cycle in this slot
                # cannot roll back membership from a newer complete replace.
                raise ScanEvidenceError("SCAN_OBSERVATION_SUPERSEDED")
            sealed = replace(scan, revision=prior.revision + 1 if prior else 1)
            await session.execute(
                """INSERT INTO screeners_report_scan_revisions
                   (day_key, logical_scan_id, revision, scheduled_at, available_at,
                    status, content_hash, event_hash, scan_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (plan.day_key, sealed.logical_scan_id, sealed.revision,
                 sealed.scheduled_at.replace(tzinfo=None), sealed.available_at.replace(tzinfo=None),
                 sealed.status, sealed.content_hash, event_hash, canonical_json(scan_to_payload(sealed))))
            await session.commit()
            signals = getattr(self, 'report_signals', None)
            if signals is not None:
                signals.notify('screeners.report.archive', plan.screener_id)
            return sealed

    async def report_scan_archive(self, screener_id: str, *, definition_hash: str,
                                  session_date: date) -> dict[str, Any]:
        record = await self.fetch_one(
            """SELECT day_key, plan_hash, plan_json FROM screeners_report_scan_days
               WHERE screener_id = ? AND definition_hash = ? AND session_date = ?""",
            (screener_id, definition_hash, session_date))
        if record is None:
            raise ValueError("screener_report_scan_plan_missing")
        plan = ReportScanPlan.from_payload(_document(record["plan_json"]))
        if (record["plan_hash"] != plan.content_hash or record["day_key"] != plan.day_key
                or plan.screener_id != screener_id or plan.definition_hash != definition_hash
                or plan.session_date != session_date):
            raise ScanEvidenceError("SCAN_PLAN_IMMUTABILITY_CONFLICT")
        records = await self.fetch_all(
            """SELECT content_hash, scan_json FROM screeners_report_scan_revisions
               WHERE day_key = ? ORDER BY scheduled_at, revision""", (plan.day_key,))
        scans = []
        for record in records:
            scan = scan_from_payload(_document(record["scan_json"]))
            validate_scan_plan(plan, scan)
            if record["content_hash"] != scan.content_hash:
                raise ScanEvidenceError("SCAN_IMMUTABILITY_CONFLICT")
            scans.append(scan)
        return archive_response(plan, scans)
