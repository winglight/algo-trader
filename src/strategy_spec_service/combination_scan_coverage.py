"""Coverage of primary historical candidates, independent of optional enrichment."""
from datetime import datetime
from ati_shared_sdk.common.screener_report_replay import CANDIDATE_ARCHIVE_VERSION, CONFIRMED_SELECTION_VERSION

def scan_coverage(archive, session):
    if archive.get("archiveVersion") == CANDIDATE_ARCHIVE_VERSION:
        latest = {}
        for event in archive["events"]:
            if datetime.fromisoformat(event["availableAt"]) < session.session_close:
                latest[(event["cycleId"], event["instrumentId"])] = event
        pending = sum(event["status"] in {"PENDING_FIELDS", "PENDING", "PARTIAL_DATA", "ERROR"} for event in latest.values())
        return {"scope": CONFIRMED_SELECTION_VERSION, "archivedScans": len({e["cycleId"] for e in latest.values()}),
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
    return {"scope": CONFIRMED_SELECTION_VERSION, "archivedScans": len(latest),
            "missingScans": missing, "partialScans": partial, "unknownRows": unknown,
            "complete": not (missing or partial or unknown)}


def normalize_candidate_coverage(coverage):
    """Read old candidate results without labeling optional fields as PnL gaps."""
    if not isinstance(coverage, dict) or coverage.get('scope') != CONFIRMED_SELECTION_VERSION:
        return coverage
    # Legacy whole-scan gaps remain genuine diagnostics, never optional fields.
    if coverage.get('missingScans', 0) or coverage.get('partialScans', 0):
        return coverage
    return {**coverage,
            'optionalEnrichmentPendingRows': coverage.get('optionalEnrichmentPendingRows', coverage.get('unknownRows', 0)),
            'unknownRows': 0,
            'complete': not (coverage.get('missingScans', 0) or coverage.get('partialScans', 0))}
