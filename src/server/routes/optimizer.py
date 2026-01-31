from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.server.optimizer import (
    OptimizerDomCoveragePayload,
    OptimizerMetadataResponse,
    OptimizerJobListResponse,
    OptimizerJobResponse,
    OptimizerJobResultResponse,
    OptimizerParameterSpacePayload,
    OptimizerParameterGroupsResponse,
    OptimizerPlanDataRangePayload,
    OptimizerPlanListResponse,
    OptimizerPlanReportListResponse,
    OptimizerPlanResponse,
    OptimizerPlanRunResponse,
    OptimizerPlanCombinationListResponse,
    OptimizerTaskStopResponse,
    OptimizerServiceClient,
    OptimizerServiceResponseError,
    OptimizerServiceUnavailable,
)
from src.server.security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/optimizer", tags=["optimizer"])
compat_router = APIRouter(prefix="/api", tags=["optimizer"], include_in_schema=False)


class OptimizerJobSubmissionRequest(BaseModel):
    """Payload accepted when submitting optimizer jobs through the proxy."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    strategy_id: str = Field(..., description="Strategy identifier to optimise")
    parameter_space: OptimizerParameterSpacePayload = Field(
        default_factory=OptimizerParameterSpacePayload,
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
    plan_id: str | None = Field(
        None,
        description="Optional optimizer plan identifier to persist with the job",
    )
    id: str | None = Field(
        None,
        description=(
            "Optional client-specified identifier recognised by the downstream service"
        ),
    )
    job_id: str | None = Field(
        None,
        alias="job_id",
        description="(deprecated) Legacy client-specified identifier",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalise_identifier(cls, value: Any) -> Any:
        if isinstance(value, cls):  # pragma: no cover - defensive
            return value
        if not isinstance(value, dict):
            return value
        data = dict(value)
        identifier = data.get("id")
        legacy_identifier = data.get("job_id")
        if identifier is None and isinstance(legacy_identifier, str):
            data["id"] = legacy_identifier
        elif isinstance(identifier, str) and "job_id" not in data:
            data["job_id"] = identifier
        return data

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "strategy_id": self.strategy_id,
            "parameter_space": self.parameter_space.to_serializable(),
            "objective": self.objective,
            "metadata": dict(self.metadata),
        }
        if self.plan_id is not None:
            payload["plan_id"] = self.plan_id
        job_identifier = self.id or self.job_id
        if job_identifier:
            payload["job_id"] = job_identifier
        return payload


class OptimizerPlanMutationRequest(BaseModel):
    """Payload accepted when creating or updating optimiser plans."""

    model_config = ConfigDict(extra="allow")

    name: str | None = Field(None, description="Display name of the plan")
    symbol: str | None = Field(None, description="Primary trading symbol")
    algorithm: str | None = Field(None, description="Optimisation algorithm")
    base_metrics: list[str] | None = Field(None, description="Base metrics to evaluate")
    feature_metrics: list[str] | None = Field(
        None, description="Feature metrics to evaluate"
    )
    parameters: dict[str, Any] | None = Field(
        None, description="Additional optimiser parameters"
    )
    start_date: str | None = Field(None, description="Optional start date in YYYY-MM-DD")
    end_date: str | None = Field(None, description="Optional end date in YYYY-MM-DD")
    frequency_minutes: int | None = Field(
        None, description="Execution interval in minutes"
    )
    iterations: int | None = Field(None, description="Maximum optimisation iterations")

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for field_name, value in self.model_dump(exclude_none=True).items():
            payload[field_name] = value
        return payload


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


class OptimizerPlanDataRangeResponse(OptimizerPlanDataRangePayload):
    """Response payload wrapping available market data bounds for a symbol."""


@router.get(
    "/parameter-groups",
    response_model=OptimizerParameterGroupsResponse,
    summary="List optimizer parameter comparison groups",
)
async def list_optimizer_parameter_groups(
    request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> OptimizerParameterGroupsResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.list_parameter_groups()
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@compat_router.get(
    "/parameter-groups",
    response_model=OptimizerParameterGroupsResponse,
    summary="List optimizer parameter comparison groups",
)
async def list_optimizer_parameter_groups_compat(
    request: Request, user: AuthenticatedUser = Depends(get_current_user)
) -> OptimizerParameterGroupsResponse:
    return await list_optimizer_parameter_groups(request, user)


@router.get(
    "/metadata",
    response_model=OptimizerMetadataResponse,
    summary="Get optimizer service metadata",
)
async def get_optimizer_metadata(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerMetadataResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.get_metadata()
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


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
    "/plans/data-range",
    response_model=OptimizerPlanDataRangeResponse,
    summary="Get available market data range for a symbol",
)
async def get_optimizer_plan_data_range(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol to inspect"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanDataRangeResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.get_plan_data_range(symbol)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/plans",
    response_model=OptimizerPlanListResponse,
    summary="List optimisation plans",
)
async def list_optimizer_plans(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanListResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.list_plans()
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/plans",
    status_code=status.HTTP_201_CREATED,
    response_model=OptimizerPlanResponse,
    summary="Create a new optimisation plan",
)
async def create_optimizer_plan(
    request: Request,
    payload: OptimizerPlanMutationRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanResponse:
    client = _get_optimizer_client(request)
    try:
        plan = await client.create_plan(payload.to_payload())
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OptimizerPlanResponse(plan=plan)


@router.patch(
    "/plans/{plan_id}",
    response_model=OptimizerPlanResponse,
    summary="Update an existing optimisation plan",
)
async def update_optimizer_plan(
    plan_id: str,
    request: Request,
    payload: OptimizerPlanMutationRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanResponse:
    client = _get_optimizer_client(request)
    try:
        plan = await client.update_plan(plan_id, payload.to_payload())
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OptimizerPlanResponse(plan=plan)


@router.delete(
    "/plans/{plan_id}",
    summary="Delete an optimisation plan",
)
async def delete_optimizer_plan(
    plan_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, bool]:
    client = _get_optimizer_client(request)
    try:
        deleted = await client.delete_plan(plan_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return {"deleted": deleted}


@router.post(
    "/plans/{plan_id}/start",
    response_model=OptimizerPlanResponse,
    summary="Activate an optimisation plan",
)
async def start_optimizer_plan(
    plan_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanResponse:
    client = _get_optimizer_client(request)
    try:
        plan = await client.start_plan(plan_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OptimizerPlanResponse(plan=plan)


@router.post(
    "/plans/{plan_id}/stop",
    response_model=OptimizerPlanResponse,
    summary="Deactivate an optimisation plan",
)
async def stop_optimizer_plan(
    plan_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanResponse:
    client = _get_optimizer_client(request)
    try:
        plan = await client.stop_plan(plan_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OptimizerPlanResponse(plan=plan)


@router.post(
    "/plans/{plan_id}/run",
    response_model=OptimizerPlanRunResponse,
    summary="Trigger an optimisation plan execution",
)
async def run_optimizer_plan(
    plan_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanRunResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.run_plan(plan_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/plans/{plan_id}/reports",
    response_model=OptimizerPlanReportListResponse,
    summary="List execution reports for a plan",
)
async def list_optimizer_plan_reports(
    plan_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanReportListResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.list_plan_reports(plan_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/plans/{plan_id}/combinations",
    response_model=OptimizerPlanCombinationListResponse,
    summary="List persisted plan combinations",
)
async def list_optimizer_plan_combinations(
    plan_id: str,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    sort: str = Query("score"),
    order: Literal["asc", "desc"] = Query("desc"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerPlanCombinationListResponse:
    sort_override = request.query_params.get("sortBy")
    order_override = request.query_params.get("sortOrder")
    sort_param = sort_override or sort
    order_param = order_override if order_override in {"asc", "desc"} else order

    client = _get_optimizer_client(request)
    try:
        return await client.list_plan_combinations(
            plan_id,
            offset=offset,
            limit=limit,
            sort=sort_param,
            order=order_param,
            sort_by=sort_override,
            sort_order=order_override if order_override in {"asc", "desc"} else None,
        )
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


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


@router.delete(
    "/tasks/{job_id}",
    summary="Delete an optimizer job",
)
async def delete_optimizer_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, bool]:
    client = _get_optimizer_client(request)
    try:
        deleted = await client.delete_job(job_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return {"deleted": deleted}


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


@router.post(
    "/tasks/{job_id}/stop",
    response_model=OptimizerTaskStopResponse,
    summary="Request termination of an optimizer job",
)
async def stop_optimizer_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OptimizerTaskStopResponse:
    client = _get_optimizer_client(request)
    try:
        return await client.stop_job(job_id)
    except OptimizerServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OptimizerServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


compat_router.include_router(router)
