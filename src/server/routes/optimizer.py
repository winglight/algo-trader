from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from ..optimizer import (
    OptimizerDomCoveragePayload,
    OptimizerJobListResponse,
    OptimizerJobResponse,
    OptimizerJobResultResponse,
    OptimizerServiceClient,
    OptimizerServiceResponseError,
    OptimizerServiceUnavailable,
)
from ..security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/optimizer", tags=["optimizer"])
compat_router = APIRouter(prefix="/api", tags=["optimizer"], include_in_schema=False)


class OptimizerJobSubmissionRequest(BaseModel):
    """Payload accepted when submitting optimizer jobs through the proxy."""

    model_config = ConfigDict(extra="allow")

    strategy_id: str = Field(..., description="Strategy identifier to optimise")
    parameter_space: dict[str, list[Any]] = Field(
        default_factory=dict,
        description="Parameter ranges keyed by field name",
    )
    objective: str = Field(
        default="sharpe",
        description="Optimisation objective key understood by the downstream service",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary metadata attached to the job",
    )
    job_id: str | None = Field(
        None,
        description="Optional client-specified identifier to use downstream",
    )

    def to_payload(self) -> dict[str, Any]:
        space: dict[str, list[Any]] = {}
        for key, values in self.parameter_space.items():
            if isinstance(values, (list, tuple)):
                space[str(key)] = list(values)
            else:
                space[str(key)] = [values]
        return {
            "strategy_id": self.strategy_id,
            "parameter_space": space,
            "objective": self.objective,
            "metadata": dict(self.metadata),
            "job_id": self.job_id,
        }


def _get_optimizer_client(request: Request) -> OptimizerServiceClient:
    client = getattr(request.app.state, "optimizer_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Optimizer service client is not configured",
        )
    return client


def _handle_response_error(exc: OptimizerServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


class OptimizerDomCoverageResponse(BaseModel):
    """Response payload wrapping DOM coverage snapshots."""

    items: list[OptimizerDomCoveragePayload] = Field(
        default_factory=list,
        description="Coverage snapshots returned by the downstream optimizer service",
    )


@router.post(
    "/tasks",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=OptimizerJobResponse,
    summary="Submit a new optimizer job",
)
async def submit_optimizer_job(
    request: Request,
    payload: OptimizerJobSubmissionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerJobResponse:
    client = _get_optimizer_client(request)
    try:
        job = await client.submit_job(payload.to_payload())
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OptimizerJobResponse(job=job)


@router.get(
    "/dom/coverage",
    response_model=OptimizerDomCoverageResponse,
    summary="Get DOM coverage summary for a symbol",
)
async def get_dom_coverage(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Target symbol to query"),
    limit: int | None = Query(
        None, ge=1, le=1000, description="Maximum number of coverage snapshots to return"
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerDomCoverageResponse:
    client = _get_optimizer_client(request)
    try:
        items = await client.get_dom_coverage(symbol, limit=limit)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OptimizerDomCoverageResponse(items=items)


@router.get(
    "/tasks",
    response_model=OptimizerJobListResponse,
    summary="List optimizer jobs",
)
async def list_optimizer_jobs(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerJobListResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.list_jobs()
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/tasks/{job_id}",
    response_model=OptimizerJobResponse,
    summary="Get optimizer job details",
)
async def get_optimizer_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerJobResponse:
    client = _get_optimizer_client(request)
    try:
        job = await client.get_job(job_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OptimizerJobResponse(job=job)


@router.get(
    "/tasks/{job_id}/result",
    response_model=OptimizerJobResultResponse,
    summary="Get optimizer job result",
)
async def get_optimizer_job_result(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerJobResultResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.get_job_result(job_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


compat_router.include_router(router)
