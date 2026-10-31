"""Coverage of primary historical candidates, independent of optional enrichment."""
from datetime import datetime
from ati_shared_sdk.common.screener_report_replay import CANDIDATE_ARCHIVE_VERSION, CONFIRMED_SELECTION_VERSION

from ati_shared_sdk.common.screener_report_replay import payload_hash

def scan_coverage(archive, session):
    if archive.get("archiveVersion") == CANDIDATE_ARCHIVE_VERSION:
        latest = {}
        for event in archive["events"]:
            if datetime.fromisoformat(event["availableAt"]) < session.session_close:
                latest[(event["cycleId"], event["instrumentId"])] = event
        pending = sum(event["status"] in {"PENDING_FIELDS", "PENDING", "PARTIAL_DATA", "ERROR"} for event in latest.values())
        return {"scope": CONFIRMED_SELECTION_VERSION, "archiveVersion": CANDIDATE_ARCHIVE_VERSION,
                "archivedScans": len({e["cycleId"] for e in latest.values()}),
                "missingScans": 0, "partialScans": 0, "unknownRows": 0, "complete": True,
                "optionalEnrichmentPendingRows": pending}
    latest = {}
    for scan in archive["scans"]:
        if datetime.fromisoformat(scan["availableAt"]) >= session.session_close:
            continue
        key = scan["logicalScanId"]
        if key not in latest or scan["revision"] > latest[key]["revision"]:
            latest[key] = scan
    missing = len(archive.get("coverage", {}).get("missingSlots", []))
    partial = sum(scan["status"] not in {"COMPLETE", "COMPLETE_EMPTY"} for scan in latest.values())
    unknown = sum(row["eligible"] is None for scan in latest.values() for row in scan["rows"])
    return {"scope": CONFIRMED_SELECTION_VERSION, "archiveVersion": archive.get("archiveVersion"),
            "archivedScans": len(latest),
            "missingScans": missing, "partialScans": partial, "unknownRows": unknown,
            "complete": not (missing or partial or unknown)}


def normalize_candidate_coverage(coverage, *, manifest=None, snapshot_hash=None, screener_id=None, definition_hash=None, session_date=None):
    """Normalize only explicitly attested candidate-history coverage.

    Legacy coverage reused the same scope string for whole scans. Absence of an
    archiveVersion alone is ambiguous; only the existing candidate-specific plan
    hash plus frozen result identity can establish old candidate provenance.
    """
    if not isinstance(coverage, dict):
        return coverage
    candidate = coverage.get('archiveVersion') == CANDIDATE_ARCHIVE_VERSION
    # Old result jobs already persist this archive-kind-specific hash and frozen
    # snapshot identity. Verify both without a network read or economic replay.
    if not candidate and not coverage.get('archiveVersion') and isinstance(manifest, dict):
        candidate = bool(snapshot_hash and screener_id and definition_hash and session_date
            and manifest.get('snapshotHash') == snapshot_hash
            and manifest.get('sessionDate') == str(session_date)
            and manifest.get('selectionPolicy') == CONFIRMED_SELECTION_VERSION
            and manifest.get('scanPlanHash') == payload_hash([
                CANDIDATE_ARCHIVE_VERSION, screener_id, definition_hash, str(session_date)]))
    if not candidate:
        return coverage
    # Legacy whole-scan gaps remain genuine diagnostics, never optional fields.
    if coverage.get('missingScans', 0) or coverage.get('partialScans', 0):
        return coverage
    return {**coverage,
            'optionalEnrichmentPendingRows': coverage.get('optionalEnrichmentPendingRows', coverage.get('unknownRows', 0)),
            'unknownRows': 0,
            'complete': not (coverage.get('missingScans', 0) or coverage.get('partialScans', 0))}
