"""API routes for the Strategy Spec service."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from .schemas import StrategySpecImportRequest, StrategySpecImportResponse
from .service import StrategySpecService

router = APIRouter(tags=["strategy-spec"])


def _get_service(request: Request) -> StrategySpecService:
    service = getattr(request.app.state, "strategy_spec_service", None)
    if not isinstance(service, StrategySpecService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Spec service unavailable",
        )
    return service


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz() -> dict[str, str]:
    return {"status": "ready"}


@router.get("/service-info")
async def service_info(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    return {
        "service": "strategy-spec-service",
        "version": settings.version,
        "schemaVersion": "spec.v2",
        "capabilities": {
            "import": True,
            "updateCheck": False,
            "deployment": False,
            "runtime": False,
            "performance": False,
        },
    }


@router.post(
    "/spec/packages/import",
    response_model=StrategySpecImportResponse,
)
async def import_package(
    request: Request,
    payload: StrategySpecImportRequest,
) -> StrategySpecImportResponse:
    return _get_service(request).validate_import(payload)
