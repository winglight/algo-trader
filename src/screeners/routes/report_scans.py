"""Read-only causal report scan archive; never substitutes latest candidates."""
from __future__ import annotations

from datetime import date
import logging
import re
from uuid import uuid4
from fastapi import APIRouter, HTTPException, Query, Request
from ati_shared_sdk.common.screener_report_replay import ScanEvidenceError

from .definitions import _raise_domain_error, _service
from ..report_archive_schema import is_schema_unavailable, mysql_error_code

LOGGER = logging.getLogger(__name__)

router = APIRouter(tags=["screeners-report-scans"])


@router.get("/screeners/definitions/{screener_id}/report-scan-days")
async def get_report_scan_days(
    screener_id: str, request: Request,
    definition_hash: str = Query(alias="definitionHash", pattern=r"^[a-f0-9]{64}$"),
    after: date | None = Query(None), limit: int = Query(200, ge=1, le=500),
) -> dict[str, object]:
    try:
        return await _service(request).report_scan_days(
            screener_id, definition_hash=definition_hash, after=after, limit=limit)
    except Exception as exc:
        if is_schema_unavailable(exc) or mysql_error_code(exc) is not None:
            diagnostic_id = uuid4().hex
            LOGGER.error("Report scan day discovery unavailable", extra={"diagnostic_id": diagnostic_id,
                         "database_error_code": mysql_error_code(exc)})
            raise HTTPException(503, detail={"code": "screeners_report_archive_unavailable",
                                          "diagnosticId": diagnostic_id}) from exc
        _raise_domain_error(exc)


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
    except HTTPException:
        raise
    except ScanEvidenceError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code}) from exc
    except Exception as exc:
        if str(exc) == "screener_report_scan_plan_missing":
            raise HTTPException(status_code=404, detail={"code": str(exc)}) from exc
        db_code = mysql_error_code(exc)
        if is_schema_unavailable(exc) or db_code is not None:
            code = ("screeners_report_schema_unavailable" if is_schema_unavailable(exc)
                    else "screeners_report_archive_unavailable")
            diagnostic_id = uuid4().hex
            raw_id = getattr(request.state, "request_id", None)
            request_id = raw_id if isinstance(raw_id, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", raw_id) else None
            LOGGER.error("Report scan archive storage unavailable", extra={
                "diagnostic_id": diagnostic_id, "archive_failure_code": code,
                "archive_request_id": request_id, "database_error_code": db_code,
                "original_error_type": type(exc).__name__,
            })
            raise HTTPException(status_code=503, detail={
                "code": code, "diagnosticId": diagnostic_id, "requestId": request_id,
            }) from exc
        _raise_domain_error(exc)


@router.get("/screeners/definitions/{screener_id}/report-candidate-days")
async def get_report_candidate_days(
    screener_id: str, request: Request,
    definition_hash: str = Query(alias="definitionHash", pattern=r"^[a-f0-9]{64}$"),
    include_all_revisions: bool = Query(False, alias="includeAllRevisions"),
    after: date | None = Query(None), limit: int = Query(200, ge=1, le=500),
):
    service = _service(request)
    await service.definition(screener_id)
    return await service.repository.report_candidate_days(screener_id, definition_hash=definition_hash, after=after, limit=limit, include_all_revisions=include_all_revisions)


@router.get("/screeners/definitions/{screener_id}/report-candidates")
async def get_report_candidates(
    screener_id: str, request: Request,
    session_date: date = Query(alias="sessionDate"),
    definition_hash: str = Query(alias="definitionHash", pattern=r"^[a-f0-9]{64}$"),
):
    service = _service(request)
    await service.definition(screener_id)
    try:
        return await service.repository.report_candidate_history(screener_id, definition_hash=definition_hash, session_date=session_date)
    except ScanEvidenceError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code}) from exc
    except ValueError as exc:
        if str(exc) == "screener_report_definition_changed":
            raise HTTPException(409, detail={"code": str(exc)}) from exc
        if str(exc) == "screener_report_scan_plan_missing":
            raise HTTPException(404, detail={"code": str(exc)}) from exc
        raise

