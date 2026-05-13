"""API routes for the Strategy Spec service."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from .schemas import (
    StrategySpecImportRequest,
    StrategySpecImportResponse,
    StrategySpecInstallUpdateRequest,
    StrategySpecInstallUpdateResponse,
    StrategySpecPackageDetailResponse,
    StrategySpecPackageListResponse,
    StrategySpecUpdateCheckRequest,
    StrategySpecUpdateCheckResponse,
    StrategySpecVersionSummary,
)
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
            "updateCheck": True,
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
    try:
        return await _get_service(request).import_bundle(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/spec/packages",
    response_model=StrategySpecPackageListResponse,
)
async def list_packages(request: Request) -> StrategySpecPackageListResponse:
    try:
        return await _get_service(request).list_packages()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/spec/packages/{package_id}",
    response_model=StrategySpecPackageDetailResponse,
)
async def get_package(
    package_id: int,
    request: Request,
) -> StrategySpecPackageDetailResponse:
    try:
        response = await _get_service(request).get_package(package_id)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    if response is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found")
    return response


@router.get(
    "/spec/versions/{version_id}",
    response_model=StrategySpecVersionSummary,
)
async def get_version(
    version_id: int,
    request: Request,
) -> StrategySpecVersionSummary:
    try:
        response = await _get_service(request).get_version(version_id)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    if response is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Version not found")
    return response


@router.post(
    "/spec/packages/check-updates",
    response_model=StrategySpecUpdateCheckResponse,
)
async def check_updates(
    request: Request,
    payload: StrategySpecUpdateCheckRequest,
) -> StrategySpecUpdateCheckResponse:
    try:
        return await _get_service(request).check_updates(payload)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/spec/packages/{package_id}/updates",
    response_model=StrategySpecUpdateCheckResponse,
)
async def get_updates_for_package(
    package_id: int,
    request: Request,
    cloud_base_url: str,
    channel: str | None = None,
) -> StrategySpecUpdateCheckResponse:
    payload = StrategySpecUpdateCheckRequest(
        packageIds=[package_id],
        cloudBaseUrl=cloud_base_url,
        channel=channel,
    )
    try:
        return await _get_service(request).check_updates(payload)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/packages/{package_id}/install-update",
    response_model=StrategySpecInstallUpdateResponse,
)
async def install_update(
    package_id: int,
    request: Request,
    payload: StrategySpecInstallUpdateRequest,
) -> StrategySpecInstallUpdateResponse:
    try:
        return await _get_service(request).install_update(package_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
