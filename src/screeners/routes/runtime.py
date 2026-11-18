"""Live Screener runtime control, summary, candidate, and event routes."""

from __future__ import annotations

import logging
from typing import Literal
from datetime import date
from time import perf_counter

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from ..service import ScreenersService


router = APIRouter(tags=["screeners-runtime"])
LOGGER = logging.getLogger(__name__)


class RuntimeControlResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    screenerId: str
    state: str
    enabled: bool
    eventChannel: str
    summaryChannel: str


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
    if code in {
        "screener_definition_not_found",
        "screener_runtime_not_found",
    }:
        status = 404
    elif code in {
        "screener_runtime_already_active",
        "screener_runtime_already_paused",
        "screener_runtime_active_limit_exceeded",
        "screener_runtime_not_active",
        "screener_runtime_not_paused",
        "screener_runtime_state_conflict",
        "screener_revision_conflict",
    }:
        status = 409
    elif code in {
        "screeners_database_unavailable",
        "screeners_broker_runner_unavailable",
        "screener_runtime_unavailable",
        "screener_actions_unavailable",
        "screeners_strategy_spec_unavailable",
    }:
        status = 503
    else:
        status = 422 if code.startswith(("screener_", "screeners_")) else 500
        if status == 500:
            LOGGER.exception(
                "Unexpected Screener runtime request failure",
                extra={"original_error_type": type(exc).__name__},
            )
            code = "screeners_request_failed"
    raise HTTPException(status_code=status, detail={"code": code}) from exc


@router.post(
    "/screeners/definitions/{screener_id}/runtime/start",
    response_model=RuntimeControlResponse,
    status_code=202,
)
async def start_runtime(
    screener_id: str, request: Request
) -> RuntimeControlResponse:
    try:
        return RuntimeControlResponse.model_validate(
            await _service(request).start_runtime(screener_id)
        )
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.post(
    "/screeners/definitions/{screener_id}/runtime/pause",
    response_model=RuntimeControlResponse,
    status_code=202,
)
async def pause_runtime(
    screener_id: str, request: Request
) -> RuntimeControlResponse:
    try:
        return RuntimeControlResponse.model_validate(
            await _service(request).pause_runtime(screener_id)
        )
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.post(
    "/screeners/definitions/{screener_id}/runtime/resume",
    response_model=RuntimeControlResponse,
    status_code=202,
)
async def resume_runtime(
    screener_id: str, request: Request
) -> RuntimeControlResponse:
    try:
        return RuntimeControlResponse.model_validate(
            await _service(request).resume_runtime(screener_id)
        )
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.post(
    "/screeners/definitions/{screener_id}/runtime/stop",
    response_model=RuntimeControlResponse,
    status_code=202,
)
async def stop_runtime(
    screener_id: str, request: Request
) -> RuntimeControlResponse:
    try:
        return RuntimeControlResponse.model_validate(
            await _service(request).stop_runtime(screener_id)
        )
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.get("/screeners/definitions/{screener_id}/runtime")
async def get_runtime(screener_id: str, request: Request) -> dict[str, object]:
    try:
        return await _service(request).runtime_state(screener_id)
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.get("/screeners/definitions/{screener_id}/runtime/dashboard")
async def get_dashboard_snapshot(screener_id: str, request: Request, response: Response) -> dict[str, object]:
    """One-screener recovery for incomplete/missed dashboard pushes."""
    try:
        started = perf_counter()
        snapshot = await _service(request).dashboard_snapshot(screener_id)
        response.headers["Server-Timing"] = f"screener_dashboard;dur={(perf_counter() - started) * 1000:.2f}"
        return snapshot
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.get("/screeners/definitions/{screener_id}/runtime/candidates")
async def get_runtime_candidates(
    screener_id: str,
    request: Request,
    lifecycle: str | None = Query(default=None, max_length=64),
    session_date: date | None = Query(default=None),
    cycle_id: str | None = Query(default=None, min_length=1, max_length=255),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    view: Literal["full", "mobile"] = Query(default="full"),
) -> dict[str, object]:
    try:
        page = await _service(request).runtime_candidates(
            screener_id,
            lifecycle=lifecycle,
            session_date=session_date,
            cycle_id=cycle_id,
            offset=offset,
            limit=limit,
        )
        if view == "mobile":
            return mobile_candidate_page(page)
        return page
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


def mobile_candidate_page(page: dict[str, object]) -> dict[str, object]:
    """Display projection only; do not alter selection, enrichment or pagination."""
    keys = {"total", "offset", "limit", "candidateCount", "cycleId", "cycleAt", "hasMore", "timezone", "sessionDate"}
    projected = {key: value for key, value in page.items() if key in keys}
    rows = []
    for item in page.get("items", []):
        row = {key: value for key, value in item.items() if key in {
            "symbol", "symbol_key", "lifecycle", "status", "cycle_id", "cycle_at", "score",
        }}
        fields = item.get("fields")
        row["fields"] = {key: value for key, value in fields.items() if key in {"price", "change_pct", "score"}} if isinstance(fields, dict) else {}
        rows.append(row)
    projected["items"] = rows
    return projected


@router.get("/screeners/definitions/{screener_id}/runtime/candidate-calendar")
async def get_runtime_candidate_calendar(
    screener_id: str,
    request: Request,
    month: date = Query(),
) -> dict[str, object]:
    try:
        return await _service(request).runtime_candidate_calendar(
            screener_id,
            month=month,
        )
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.get("/screeners/definitions/{screener_id}/runtime/events")
async def get_runtime_events(
    screener_id: str,
    request: Request,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, object]:
    try:
        return await _service(request).runtime_events(
            screener_id, offset=offset, limit=limit
        )
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.get("/screeners/definitions/{screener_id}/runtime/logs")
async def get_runtime_logs(
    screener_id: str,
    request: Request,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, object]:
    try:
        return await _service(request).runtime_logs(
            screener_id, offset=offset, limit=limit
        )
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.get("/screeners/events/{event_id}/actions")
async def get_event_actions(event_id: str, request: Request) -> dict[str, object]:
    try:
        return {"items": await _service(request).event_actions(event_id)}
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.post("/screeners/events/{event_id}/notifications/retry", status_code=202)
async def retry_event_notifications(
    event_id: str, request: Request
) -> dict[str, object]:
    try:
        return {"items": await _service(request).retry_event_notifications(event_id)}
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


@router.post("/screeners/events/{event_id}/deployments")
async def create_event_deployment(
    event_id: str,
    request: Request,
    actor: str = Header(default="platform-admin", alias="X-ATI-Actor"),
) -> dict[str, object]:
    try:
        return await _service(request).create_event_deployment(event_id, actor=actor)
    except Exception as exc:  # noqa: BLE001 - stable domain envelope
        _raise_domain_error(exc)


__all__ = ["RuntimeControlResponse", "router"]
