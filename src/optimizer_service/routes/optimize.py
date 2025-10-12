"""Routes providing backwards-compatible optimiser API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status

from ..metadata import describe_dom_storage, list_dom_symbols
from ..plan_store import OptimizerPlanStore
from ..schemas import (
    OptimizerMetadataResponse,
    OptimizerParameterGroupsResponse,
    OptimizerPlanListResponse,
    OptimizerPlanModel,
    OptimizerPlanPayload,
    OptimizerPlanReportListResponse,
    OptimizerPlanReportModel,
    OptimizerPlanResponse,
    OptimizerPlanRunResponse,
    OptimizerStrategyCreation,
    OptimizerTaskStopResponse,
    StrategyGenerationResponse,
)
from ..generation import StrategyGenerationError
from .tasks import _get_service

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/optimize", tags=["optimizer"])
compat_router = APIRouter(prefix="/api", tags=["optimizer"], include_in_schema=False)

_DEFAULT_METADATA = OptimizerMetadataResponse(
    base_metrics=["mid_price", "bid_volume", "ask_volume", "delta_volume"],
    feature_metrics=["pressure_ratio", "order_imbalance", "sweep_rate", "depth_score"],
    algorithms=["grid", "bayesian", "random"],
    defaults={"algorithm": "grid", "iterations": 250, "frequency_minutes": 0},
)


def _get_plan_store(request: Request) -> OptimizerPlanStore:
    store = getattr(request.app.state, "optimizer_plan_store", None)
    if store is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Optimizer plan store unavailable",
        )
    return store


@router.get("/metadata", response_model=OptimizerMetadataResponse)
async def get_optimizer_metadata() -> OptimizerMetadataResponse:
    """Return available metrics and optimisation defaults for the UI."""

    return _DEFAULT_METADATA


@router.get("/dom/coverage")
async def get_dom_coverage(symbol: str = Query(...), limit: int = Query(5, ge=0, le=100)) -> dict[str, object]:
    """Summarise DOM snapshot coverage for ``symbol``."""

    if not symbol:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="symbol is required")
    try:
        effective_limit = None if limit == 0 else limit
        summary = describe_dom_storage(symbol, limit=effective_limit)
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return summary


@router.get("/dom/symbols")
async def list_dom_symbol_directory() -> dict[str, object]:
    """Expose the list of symbols that have DOM snapshots on disk."""

    return {"symbols": list_dom_symbols()}


@router.get("/parameter-groups", response_model=OptimizerParameterGroupsResponse)
async def list_parameter_groups() -> OptimizerParameterGroupsResponse:
    """Return optimisation comparison groups."""

    return OptimizerParameterGroupsResponse(groups=[])


@router.get("/plans", response_model=OptimizerPlanListResponse)
async def list_plans(request: Request) -> OptimizerPlanListResponse:
    store = _get_plan_store(request)
    plans = [OptimizerPlanModel.from_domain(plan) for plan in store.list_plans()]
    return OptimizerPlanListResponse(plans=plans)


@router.post("/plans", response_model=OptimizerPlanResponse, status_code=status.HTTP_201_CREATED)
async def create_plan(payload: OptimizerPlanPayload, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    plan = store.create_plan(payload.as_dict())
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.patch("/plans/{plan_id}", response_model=OptimizerPlanResponse)
async def update_plan(plan_id: str, payload: OptimizerPlanPayload, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    try:
        plan = store.update_plan(plan_id, payload.as_dict())
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.delete("/plans/{plan_id}")
async def delete_plan(plan_id: str, request: Request) -> dict[str, bool]:
    store = _get_plan_store(request)
    if not store.delete_plan(plan_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="plan not found")
    return {"deleted": True}


@router.post("/plans/{plan_id}/start", response_model=OptimizerPlanResponse)
async def start_plan(plan_id: str, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    try:
        plan = store.set_active(plan_id, active=True)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.post("/plans/{plan_id}/stop", response_model=OptimizerPlanResponse)
async def stop_plan(plan_id: str, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    try:
        plan = store.set_active(plan_id, active=False)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.post("/plans/{plan_id}/run", response_model=OptimizerPlanRunResponse)
async def run_plan(plan_id: str, request: Request) -> OptimizerPlanRunResponse:
    store = _get_plan_store(request)
    try:
        report = store.run_plan(plan_id)
        plan = store.update_plan(plan_id, {})
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return OptimizerPlanRunResponse(
        plan=OptimizerPlanModel.from_domain(plan),
        report=OptimizerPlanReportModel.from_domain(report),
    )


@router.get("/plans/{plan_id}/reports", response_model=OptimizerPlanReportListResponse)
async def list_plan_reports(plan_id: str, request: Request) -> OptimizerPlanReportListResponse:
    store = _get_plan_store(request)
    reports = [
        OptimizerPlanReportModel.from_domain(report) for report in store.list_reports(plan_id)
    ]
    return OptimizerPlanReportListResponse(reports=reports)


@router.post("/tasks/{task_id}/stop", response_model=OptimizerTaskStopResponse)
async def stop_optimizer_task(task_id: str, request: Request) -> OptimizerTaskStopResponse:
    store = _get_plan_store(request)
    accepted = store.complete_task(task_id, state="stopped")
    return OptimizerTaskStopResponse(accepted=accepted)


@router.post("/strategies", response_model=StrategyGenerationResponse, status_code=status.HTTP_201_CREATED)
async def generate_strategy_from_report(
    payload: OptimizerStrategyCreation, request: Request
) -> StrategyGenerationResponse:
    service = _get_service(request)
    try:
        result = await service.generate_strategy(payload.to_generation_request())
    except FileExistsError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except StrategyGenerationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StrategyGenerationResponse.from_domain(result)


compat_router.include_router(router)
