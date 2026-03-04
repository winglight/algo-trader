"""Proxy routes that aggregate the standalone Simulation service."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from src.server.security import AuthenticatedUser, get_current_user
from src.server.simulation import (
    SimEstimateRequest,
    SimEstimateResponse,
    SimRunCreateRequest,
    SimRunDetailResponse,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
    SimulationServiceClient,
    SimulationServiceResponseError,
    SimulationServiceUnavailable,
)

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/sim", tags=["simulation"])
compat_router = APIRouter(prefix="/api", tags=["simulation"], include_in_schema=False)


def _get_simulation_client(request: Request) -> SimulationServiceClient:
    client = getattr(request.app.state, "simulation_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Simulation service client is not configured",
        )
    return client


def _handle_response_error(exc: SimulationServiceResponseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Simulation service returned an error",
    )


@router.post(
    "/estimate",
    response_model=SimEstimateResponse,
    summary="Run a synchronous simulation estimate",
)
async def estimate(
    payload: SimEstimateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimEstimateResponse:
    client = _get_simulation_client(request)
    try:
        return await client.estimate(payload)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/runs",
    response_model=SimRunStatusResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an asynchronous simulation run",
)
async def create_run(
    payload: SimRunCreateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunStatusResponse:
    client = _get_simulation_client(request)
    try:
        return await client.create_run(payload)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/runs",
    response_model=list[SimRunStatusResponse],
    summary="List recent simulation runs",
)
async def list_runs(
    request: Request,
    limit: int = 20,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[SimRunStatusResponse]:
    client = _get_simulation_client(request)
    try:
        return await client.list_runs(limit=limit)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/runs/detailed",
    response_model=list[SimRunDetailResponse],
    summary="List recent simulation runs with result payloads",
)
async def list_run_details(
    request: Request,
    limit: int = 20,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[SimRunDetailResponse]:
    client = _get_simulation_client(request)
    try:
        return await client.list_run_details(limit=limit)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/runs/{sim_run_id}",
    response_model=SimRunStatusResponse,
    summary="Get simulation run status",
)
async def get_run(
    sim_run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunStatusResponse:
    client = _get_simulation_client(request)
    try:
        return await client.get_run(sim_run_id)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/runs/{sim_run_id}/result",
    response_model=SimRunResultResponse,
    summary="Get simulation run result",
)
async def get_run_result(
    sim_run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunResultResponse:
    client = _get_simulation_client(request)
    try:
        return await client.get_run_result(sim_run_id)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/runs/{sim_run_id}/cancel",
    response_model=SimRunStatusResponse,
    summary="Cancel a simulation run",
)
async def cancel_run(
    sim_run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunStatusResponse:
    client = _get_simulation_client(request)
    try:
        return await client.cancel_run(sim_run_id)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/templates",
    response_model=list[SimTemplatePayload],
    summary="List simulation templates",
)
async def list_templates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[SimTemplatePayload]:
    client = _get_simulation_client(request)
    try:
        return await client.list_templates()
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/templates",
    response_model=SimTemplatePayload,
    summary="Upsert a simulation template",
)
async def upsert_template(
    payload: SimTemplatePayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimTemplatePayload:
    client = _get_simulation_client(request)
    try:
        return await client.upsert_template(payload)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.delete(
    "/templates/{template_id}",
    summary="Delete a simulation template",
)
async def delete_template(
    template_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, bool]:
    client = _get_simulation_client(request)
    try:
        await client.delete_template(template_id)
        return {"deleted": True}
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


compat_router.include_router(router)
