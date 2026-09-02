"""Asynchronous Screener preview lifecycle and trace routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from ..preview import DraftPreviewRequest, PreviewAccepted, PreviewRequest
from ..service import ScreenersService


router = APIRouter(tags=["screeners-previews"])


def _service(request: Request) -> ScreenersService:
    service = getattr(request.app.state, "screeners_service", None)
    if not isinstance(service, ScreenersService):
        raise HTTPException(
            status_code=503, detail={"code": "screeners_service_unavailable"}
        )
    return service


def _raise_domain_error(exc: Exception) -> None:
    explicit = getattr(exc, "code", None)
    code = (
        str(explicit)
        if explicit
        else str(exc.args[0])
        if isinstance(exc, KeyError) and exc.args
        else str(exc)
    )
    if code in {"screener_preview_not_found", "screener_preview_stage_not_found"}:
        status = 404
    elif code in {
        "screener_preview_not_cancellable",
        "screener_preview_not_startable",
        "screener_revision_conflict",
    }:
        status = 409
    elif code in {
        "screeners_database_unavailable",
        "screener_preview_unavailable",
        "screeners_broker_runner_unavailable",
    }:
        status = 503
    else:
        status = 422 if code.startswith(("screener_", "screeners_")) else 500
        if status == 500:
            code = "screeners_request_failed"
    raise HTTPException(status_code=status, detail={"code": code}) from exc


@router.post("/screeners/previews", response_model=PreviewAccepted, status_code=202)
async def preview_draft(
    payload: DraftPreviewRequest,
    request: Request,
) -> PreviewAccepted:
    """Preview an unsaved logical Definition without persisting it."""
    try:
        return await _service(request).preview_draft(payload)
    except Exception as exc:  # noqa: BLE001 - stable domain error envelope
        _raise_domain_error(exc)


@router.post(
    "/screeners/definitions/{screener_id}/previews",
    response_model=PreviewAccepted,
    status_code=202,
)
async def create_preview(
    screener_id: str,
    payload: PreviewRequest,
    request: Request,
) -> PreviewAccepted:
    try:
        return await _service(request).create_preview(screener_id, payload)
    except Exception as exc:  # noqa: BLE001 - stable domain error envelope
        _raise_domain_error(exc)


@router.get("/screeners/previews/{run_id}")
async def get_preview(
    run_id: str,
    request: Request,
    wait_seconds: float = Query(default=0, ge=0, le=35),
) -> dict[str, object]:
    try:
        return await _service(request).preview(run_id, wait_seconds=wait_seconds)
    except Exception as exc:  # noqa: BLE001 - stable domain error envelope
        _raise_domain_error(exc)


@router.post("/screeners/previews/{run_id}/cancel", status_code=202)
async def cancel_preview(run_id: str, request: Request) -> dict[str, object]:
    try:
        return await _service(request).cancel_preview(run_id)
    except Exception as exc:  # noqa: BLE001 - stable domain error envelope
        _raise_domain_error(exc)


@router.get("/screeners/previews/{run_id}/stages/{stage_key}/symbols")
async def get_preview_stage_symbols(
    run_id: str,
    stage_key: str,
    request: Request,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, object]:
    try:
        return await _service(request).preview_stage_symbols(
            run_id, stage_key, offset=offset, limit=limit
        )
    except Exception as exc:  # noqa: BLE001 - stable domain error envelope
        _raise_domain_error(exc)


__all__ = ["router"]
