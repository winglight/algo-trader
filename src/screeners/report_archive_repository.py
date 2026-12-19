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
from .recommendations import RECOMMENDATION_ROWS_SQL


def _document(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, (str, bytes)) else dict(value)


def report_definition_identity(value: Any) -> dict[str, Any]:
    """Report semantics exclude transport routing and display/revision metadata.

    Keep every other field, including contracts, discovery/ranking, filters,
    trading sessions and execution actions. This is not an all-revisions replay.
    Stored revisions and their hashes remain immutable for provenance.
    """
    payload = _document(value)
    return {key: child for key, child in payload.items()
            if key not in {"adapterBinding", "revision", "name"}}


class ReportScanArchiveRepositoryMixin:
    """No UPDATE or DELETE path exists for archived evidence.

    The immutable day row is also the per-day transaction lock. Allocating the
    revision under this lock makes concurrent writers and process restarts safe.
    An entire revision, including every row, is one atomic JSON insert.
    """

    async def report_candidate_days(self, screener_id, *, definition_hash, after=None, limit=200, include_all_revisions=False):
        # Automatic planning discovers only dates the frozen archive reader
        # can use. Manual calculation may list all dates to explain exclusions.
        compatible = () if include_all_revisions else await self._report_compatible_revisions(screener_id, definition_hash)
        revision_filter = ""
        if compatible:
            placeholders = ",".join("?" for _ in compatible)
            revision_filter = f"AND revision.definition_hash IN ({placeholders})"
        rows = await self.fetch_all(f"""
            SELECT session_date FROM (
                SELECT run.session_date FROM screeners_runs run
                JOIN screeners_definitions definition ON definition.id=run.definition_id
                JOIN screeners_definition_revisions revision ON revision.id=run.revision_id
                WHERE definition.screener_id=? {revision_filter} AND run.mode='SESSION'
                    AND run.session_date>? AND (EXISTS (
                        SELECT 1 FROM screeners_run_stages stage
                        JOIN screeners_stage_symbol_results result ON result.stage_id=stage.id
                        WHERE stage.run_id=run.run_id AND stage.stage_key='RESULTS'
                    ) OR EXISTS (
                        SELECT 1 FROM screeners_recommendation_events event WHERE event.session_run_id=run.id
                    ))
                UNION
                SELECT day.session_date FROM screeners_report_scan_days day
                WHERE day.screener_id=? AND day.definition_hash=? AND day.session_date>?
                    AND EXISTS (SELECT 1 FROM screeners_report_scan_revisions scan WHERE scan.day_key=day.day_key)
            ) AS archived_days ORDER BY session_date LIMIT ?
        """, (screener_id, *compatible, after or date(1970, 1, 1),
              screener_id, definition_hash, after or date(1970, 1, 1), limit+1))
        days = [str(row["session_date"]) for row in rows[:limit]]
        return {"screenerId": screener_id, "definitionHash": definition_hash,
                "sessionDates": days, "nextCursor": days[-1] if len(rows)>limit else None}

    async def _report_compatible_revisions(self, screener_id, definition_hash):
        rows = await self.fetch_all("""
            SELECT revision.id,revision.definition_hash,revision.definition_json
            FROM screeners_definition_revisions revision
            JOIN screeners_definitions definition ON definition.id=revision.definition_id
            WHERE definition.screener_id=? ORDER BY revision.id
        """, (screener_id,))
        original = next((row for row in rows if row["definition_hash"] == definition_hash), None)
        if original is None:
            return (definition_hash,)
        expected = report_definition_identity(original["definition_json"])
        return tuple(dict.fromkeys(row["definition_hash"] for row in rows
                     if report_definition_identity(row["definition_json"]) == expected))

    async def report_candidate_history(self, screener_id, *, definition_hash, session_date):
        from datetime import timezone
        from ati_shared_sdk.common.screener_report_replay import CANDIDATE_ARCHIVE_VERSION, payload_hash, parse_timestamp
        # These are append-only records, not runtime_candidates' latest projection.
        # Keep every status revision so no later enrichment leaks into earlier checks.
        compatible = await self._report_compatible_revisions(screener_id, definition_hash)
        placeholders = ",".join("?" for _ in compatible)
        observations_sql = RECOMMENDATION_ROWS_SQL.format(date_filter="run.session_date=?")
        observation_params = (screener_id, session_date, screener_id, session_date)
        rows = await self.fetch_all(f"""
            SELECT result.id,result.symbol_key,result.status,result.input_json,result.output_json,result.created_at,
                   result.recommendation_source,
                   revision.id AS source_revision_id,revision.definition_hash AS source_definition_hash
            FROM ({observations_sql}) result
            JOIN screeners_runs run ON run.run_id=result.run_id
            JOIN screeners_definition_revisions revision ON revision.id=run.revision_id
            WHERE revision.definition_hash IN ({placeholders})
            ORDER BY result.created_at,result.recommendation_source,result.id
        """, (*observation_params, *compatible))
        if not rows:
            # The independent whole-scan archive can outlive the runtime trace.
            # Serve the original, exact-definition scans with their own coverage
            # and eligibility semantics. Never turn partial scans into candidates.
            try:
                archive = await self.report_scan_archive(
                    screener_id, definition_hash=definition_hash, session_date=session_date)
            except ValueError as exc:
                if str(exc) != "screener_report_scan_plan_missing":
                    raise
            else:
                if archive["scans"]:
                    return archive
            # Distinguish a changed definition from genuinely missing history.
            # Never substitute another revision's membership into frozen PnL.
            other = await self.fetch_all(
                f"SELECT id FROM ({observations_sql}) result LIMIT 1", observation_params)
            if other:
                raise ValueError("screener_report_definition_changed")
            raise ValueError("screener_report_scan_plan_missing")
        events = []
        for row in rows:
            if row["recommendation_source"] and row["status"] == "REPORT_WRITE_GAP":
                raise ScanEvidenceError("SCAN_COVERAGE_GAP")
            inp, out = _document(row["input_json"]), _document(row["output_json"])
            if not inp.get("cycleId") or not inp.get("cycleAt"):
                continue
            stamp = row["created_at"]
            if isinstance(stamp, str):
                from datetime import datetime
                stamp = datetime.fromisoformat(stamp)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            event = {"eventId": int(row["id"]), "cycleId": inp["cycleId"], "cycleAt": inp["cycleAt"],
                "recordedAt": stamp.astimezone(timezone.utc).isoformat(),
                "availableAt": max(stamp.astimezone(timezone.utc), parse_timestamp(inp["cycleAt"])).isoformat(), "instrumentId": row["symbol_key"],
                "symbol": out.get("symbol") or row["symbol_key"], "rank": int(inp["rank"]),
                "summaryVisible": inp.get("summaryVisible", True), "status": row["status"],
                "fields": out.get("fields") or {}, "contract": out.get("contract") or {}}
            if row["source_definition_hash"] != definition_hash:
                event["sourceRevisionId"] = row["source_revision_id"]
                event["sourceDefinitionHash"] = row["source_definition_hash"]
            if row["recommendation_source"]:
                event["source"] = "recommendation"
            event["contentHash"] = payload_hash(event)
            events.append(event)
        # Instrument terms already captured in primary candidate events are
        # independent evidence too. A later enrichment timeout must not erase
        # earlier real terms or make the optional whole-scan archive mandatory.
        specs = [{"instrumentId": event["instrumentId"], "availableAt": event["availableAt"],
                  "spec": event["fields"]["reportInstrumentSpec"]}
                 for event in events if event["fields"].get("reportInstrumentSpec")]
        # Whole-scan archives supply instrument metadata only. Their completeness
        # must not veto the independently persisted primary candidate history.
        archived = await self.fetch_all(f"""
            SELECT scan.scan_json FROM screeners_report_scan_days day
            JOIN screeners_report_scan_revisions scan USING(day_key)
            WHERE day.screener_id=? AND day.definition_hash IN ({placeholders}) AND day.session_date=?
            ORDER BY scan.available_at
        """, (screener_id, *compatible, session_date))
        seen = set()
        for record in archived:
            scan = _document(record["scan_json"])
            if scan["status"] == "COMPLETE_EMPTY" and not scan["rows"]:
                # Empty scans replace the list too, even though the old UI trace
                # had no per-symbol result to write for them.
                empty = {"eventId": -int(scan["contentHash"][:14], 16), "cycleId": "empty:"+scan["contentHash"],
                    "cycleAt": scan["sourceObservedAt"], "availableAt": scan["availableAt"],
                    "instrumentId": "empty-scan", "symbol": "", "rank": 1, "summaryVisible": False,
                    "status": "COMPLETE_EMPTY", "fields": {}, "contract": {}}
                empty["contentHash"] = payload_hash(empty)
                events.append(empty)
            for row in scan["rows"]:
                spec = row["fields"].get("reportInstrumentSpec")
                if spec:
                    key = payload_hash(spec)
                    if key not in seen:
                        specs.append({"instrumentId": row["instrumentId"], "availableAt": scan["availableAt"], "spec": spec})
                        seen.add(key)
        return {"archiveVersion": CANDIDATE_ARCHIVE_VERSION, "screenerId": screener_id,
                "definitionHash": definition_hash, "sessionDate": session_date.isoformat(),
                "definitionScope": "frozen",
                "compatibleDefinitionHashes": list(compatible),
                "planHash": payload_hash([CANDIDATE_ARCHIVE_VERSION, screener_id, definition_hash, str(session_date), list(compatible)]),
                "events": events, "instrumentSpecs": specs}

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

