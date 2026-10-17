"""Append-only whole-scan evidence for reports, separate from live projections.

No broker requests, strategy execution, scheduling or historical reconstruction
happens here. The cadence validity policy is a conservative maximum age, not a
claim that an unchanged cache is a newly observed provider snapshot.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
import json
import math
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.screener_report_replay import (
    ARCHIVE_VERSION, ScanRevision, ScanRow,
    ReportScanPlan, canonical_json, payload_hash, validate_scan_plan,
    archive_scan_revision, scan_revision_to_payload as scan_to_payload,
    scan_revision_from_payload as scan_from_payload,
)


def scan_event_hash(scan: ScanRevision) -> str:
    """A retry is identical regardless of the repository-assigned revision."""
    value = scan_to_payload(scan)
    value.pop("revision")
    value.pop("contentHash")
    return payload_hash(value)



@dataclass
class ReportScanCycle:
    """Frozen primary membership plus copied, causal supplemental observations."""
    plan: ReportScanPlan
    scheduled_at: datetime
    observed_at: datetime
    source_snapshot_id: str
    source_observed_at: datetime
    source_valid_until: datetime | None
    primary_rows: tuple[dict[str, Any], ...]
    complete_replace: bool
    reason: str | None = None
    secondary_sort_pending: bool = False
    ready: bool = False
    projections: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    order: tuple[str, ...] | None = None

    def update(self, *, symbol_key: str, status: str, fields: Mapping[str, Any]) -> None:
        if any(row["symbolKey"] == symbol_key for row in self.primary_rows):
            # A deep JSON copy prevents later live field mutation changing old revisions.
            self.projections[symbol_key] = (status, json.loads(canonical_json(fields)))

    def seal(self, available_at: datetime, *, failure_code: str | None = None) -> ScanRevision:
        ordered = {row["symbolKey"]: row for row in self.primary_rows}
        keys = self.order if self.order is not None else tuple(ordered)
        secondary_sort = json.loads(self.plan.definition_json).get("secondarySort")
        sort_unproven = False
        if secondary_sort is not None and keys:
            values = {key: self.projections.get(key, ("PENDING_FIELDS", {}))[1].get(
                secondary_sort["fieldKey"]) for key in keys}
            sort_unproven = any(not isinstance(value, (int, float)) or isinstance(value, bool)
                                or not math.isfinite(value) for value in values.values())
            if not sort_unproven:
                primary_order = {key: index for index, key in enumerate(ordered)}
                direction = -1 if secondary_sort["direction"] == "DESC" else 1
                keys = tuple(sorted(keys, key=lambda key: (direction * values[key], primary_order[key])))
        rows = []
        for rank, key in enumerate(keys, start=1):
            base = ordered[key]
            status, fields = self.projections.get(key, ("PENDING_FIELDS", {}))
            eligible = {"WATCHING": True, "FILTERED": False}.get(status)
            rows.append(ScanRow.from_values(instrument_id=key, symbol=base["symbol"], rank=rank,
                        eligible=eligible, fields=fields, contract=base["contract"]))
        result = archive_scan_revision(
            complete_replace=self.complete_replace, failure_code=failure_code,
            screener_id=self.plan.screener_id, definition_hash=self.plan.definition_hash,
            logical_scan_id=self.plan.logical_scan_id(self.scheduled_at), revision=1,
            scheduled_at=self.scheduled_at, observed_at=self.observed_at, available_at=available_at,
            source_snapshot_id=self.source_snapshot_id, source_observed_at=self.source_observed_at,
            source_valid_until=self.source_valid_until, expected_row_count=len(self.primary_rows), rows=rows)
        reason = self.reason
        if self.secondary_sort_pending:
            reason = reason or "SCAN_SECONDARY_SORT_PENDING"
        elif sort_unproven:
            reason = reason or "SCAN_SECONDARY_SORT_UNPROVEN"
        if self.source_valid_until is None:
            reason = reason or "SCAN_SOURCE_VALIDITY_UNPROVEN"
        elif self.source_valid_until < self.observed_at:
            reason = reason or "SCAN_SOURCE_STALE"
        if reason and result.status != "FAILED":
            result = replace(result, status="PARTIAL", reason=reason)
        return result


def archive_response(plan: ReportScanPlan, scans: Sequence[ScanRevision]) -> dict[str, Any]:
    slots = plan.schedule.required_slots(plan.schedule.covered_until)
    observed = {scan.scheduled_at for scan in scans}
    return {"archiveVersion": ARCHIVE_VERSION, "screenerId": plan.screener_id,
            "definitionHash": plan.definition_hash, "sessionDate": plan.session_date.isoformat(),
            "plan": plan.to_payload(), "planHash": plan.content_hash,
            "scans": [scan_to_payload(scan) for scan in scans],
            "coverage": {"expectedSlots": len(slots), "archivedSlots": len(observed),
                         "missingSlots": [slot.isoformat() for slot in slots if slot not in observed]}}


__all__ = [
    "ReportScanPlan", "ReportScanCycle", "archive_response", "canonical_json", "payload_hash",
    "scan_to_payload", "scan_from_payload", "scan_event_hash", "validate_scan_plan",
]


def report_instrument_spec(
    details: Sequence[Any], *, contract: Mapping[str, Any], observed_at: datetime,
) -> dict[str, Any] | None:
    """Extract report-only instrument evidence from an already fetched response.

    Unlike display classification, this must never fall back to the first
    unrelated contract. Missing/invalid ticks remain unavailable; no 0.01 or
    futures multiplier is inferred. Both HTTP dictionaries and native DTO-shaped
    objects are accepted, but no attributes are changed.
    """
    from datetime import timezone

    def value(item: Any, key: str) -> Any:
        return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)

    def con_id(raw: Any) -> int | None:
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw if raw > 0 else None
        if isinstance(raw, str) and raw.strip().isdigit():
            parsed = int(raw.strip())
            return parsed if parsed > 0 else None
        return None

    def text(raw: Any) -> str | None:
        return raw.strip() or None if isinstance(raw, str) else None

    identity = con_id(contract.get("conId"))
    if identity is None or observed_at.tzinfo is None or observed_at.utcoffset() is None:
        return None
    matches = [item for item in details if con_id(value(value(item, "contract"), "conId")) == identity]
    # Multiple conflicting contract specifications cannot establish one contract.
    candidates = []
    for item in matches:
        detail_contract = value(item, "contract")
        tick = value(item, "minTick")
        if isinstance(tick, bool) or not isinstance(tick, (int, float)) or not math.isfinite(tick) or tick <= 0:
            return None
        sec_type = text(value(detail_contract, "secType"))
        candidates.append({
            "instrumentId": f"conid:{identity}", "conId": identity,
            "symbol": text(value(detail_contract, "symbol")), "secType": sec_type,
            "currency": text(value(detail_contract, "currency")),
            "primaryExchange": text(value(detail_contract, "primaryExchange")),
            "tickSize": float(tick), "pointValue": 1 if sec_type == "STK" else None,
            "source": "broker-contract-details", "observedAt": observed_at.astimezone(timezone.utc).isoformat(),
        })
    if not candidates or any(item != candidates[0] for item in candidates[1:]):
        return None
    return candidates[0]
