"""Liveness, readiness, capabilities, and retention diagnostics."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ..schemas import RetentionResponse, ServiceCapabilitiesResponse
from ..capabilities import ScreenerCapabilityProfile
from ..service import ScreenersService


router = APIRouter(tags=["screeners-system"])


def _service(request: Request) -> ScreenersService:
    service = getattr(request.app.state, "screeners_service", None)
    if not isinstance(service, ScreenersService):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "screeners_service_unavailable",
                "message": "Screeners service is not initialized",
            },
        )
    return service


@router.get("/healthz", summary="Screeners liveness probe")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "screeners"}


@router.get("/readyz", summary="Screeners readiness probe")
async def readyz(request: Request) -> JSONResponse:
    readiness = await _service(request).readiness()
    return JSONResponse(
        status_code=200 if readiness.status == "ready" else 503,
        content=readiness.model_dump(mode="json"),
    )


@router.get(
    "/capabilities",
    response_model=ServiceCapabilitiesResponse,
    summary="Screeners service contract capabilities",
)
async def capabilities(request: Request) -> ServiceCapabilitiesResponse:
    service = _service(request)
    return ServiceCapabilitiesResponse(
        serviceVersion=service.settings.version,
        traceRetentionDays=service.settings.retention_days,
    )


@router.get(
    "/screeners/adapters/current/capability",
    response_model=ScreenerCapabilityProfile,
    summary="Project the active Broker Runner adapter into the unified Screener profile",
)
async def adapter_capability(request: Request) -> ScreenerCapabilityProfile:
    try:
        return await _service(request).adapter_capability()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": str(exc), "message": "Broker Runner is unavailable"},
        ) from exc


@router.get(
    "/internal/retention/plan",
    response_model=RetentionResponse,
    summary="Dry-run the seven-day trace retention cleanup",
)
async def retention_plan(request: Request) -> RetentionResponse:
    try:
        return await _service(request).retention(dry_run=True)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": str(exc), "message": "Screeners database is unavailable"},
        ) from exc
