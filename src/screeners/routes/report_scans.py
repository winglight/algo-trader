"""Read-only causal report scan archive; never substitutes latest candidates."""
from __future__ import annotations

from datetime import date
from fastapi import APIRouter, HTTPException, Query, Request
from ati_shared_sdk.common.screener_report_replay import ScanEvidenceError

from .definitions import _raise_domain_error, _service

router = APIRouter(tags=["screeners-report-scans"])


@router.get("/screeners/definitions/{screener_id}/report-scans")
async def get_report_scan_archive(
    screener_id: str,
    request: Request,
    session_date: date = Query(alias="sessionDate"),
    definition_hash: str = Query(alias="definitionHash", pattern=r"^[a-f0-9]{64}$"),
) -> dict[str, object]:
    try:
        return await _service(request).report_scan_archive(
            screener_id, definition_hash=definition_hash, session_date=session_date,
        )
    except ScanEvidenceError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code}) from exc
    except Exception as exc:
        if str(exc) == "screener_report_scan_plan_missing":
            raise HTTPException(status_code=404, detail={"code": str(exc)}) from exc
        _raise_domain_error(exc)
