"""Routes exposing service monitoring and restart controls."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from ..services import (
    RestartError,
    RestartResult,
    ServiceController,
    ServiceHealthChecker,
    ServiceNotFoundError,
)

router = APIRouter(prefix="/services", tags=["services"])


def _get_health_checker(request: Request) -> ServiceHealthChecker:
    checker = getattr(request.app.state, "service_health_checker", None)
    if checker is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service health checker not configured",
        )
    return checker


def _get_controller(request: Request) -> ServiceController:
    controller = getattr(request.app.state, "service_controller", None)
    if controller is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service controller not configured",
        )
    return controller


@router.get("", summary="List managed services and their health status")
async def list_service_statuses(request: Request) -> dict[str, object]:
    checker = _get_health_checker(request)
    statuses = await checker.check_all()
    return {"services": [status.to_dict() for status in statuses]}


def _restart_result_to_dict(result: RestartResult) -> dict[str, object]:
    payload = result.to_dict()
    payload.setdefault("status", "completed")
    return payload


@router.post(
    "/{service_name}/restart",
    summary="Restart a managed service",
    status_code=status.HTTP_202_ACCEPTED,
)
async def restart_service(request: Request, service_name: str) -> dict[str, object]:
    controller = _get_controller(request)
    try:
        result = await controller.restart_service(service_name)
    except ServiceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Service '{service_name}' is not registered",
        ) from exc
    except RestartError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    payload = _restart_result_to_dict(result)
    payload["status"] = "completed" if result.return_code == 0 else "failed"
    return payload


@router.post("/restart-all", summary="Restart all managed services with commands defined")
async def restart_all_services(request: Request) -> dict[str, object]:
    controller = _get_controller(request)
    results = await controller.restart_all()
    payloads = [_restart_result_to_dict(result) for result in results]
    for entry, result in zip(payloads, results):
        entry["status"] = "completed" if result.return_code == 0 else "failed"
    return {"results": payloads}
