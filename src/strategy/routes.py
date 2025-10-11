"""FastAPI routes for the strategy service."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from .metrics import StrategyMetricsScheduler, StrategyPerformanceService
from .registry import StrategyConfigModel, StrategyRegistry, StrategyScheduleModel, TimeWindowModel
from .runner import StrategyRunner
from .base import StrategyError, StrategyManager, StrategyRegistrationError

__all__ = ["router", "include_routes"]


router = APIRouter(prefix="/strategies", tags=["strategies"])


class StrategyCreatePayload(BaseModel):
    strategy_id: str = Field(..., description="Unique identifier for the strategy instance")
    strategy_type: str = Field(..., description="Registered strategy template identifier")
    title: str = Field(..., description="Human readable name for the strategy")
    description: str | None = Field(None, description="Optional description for the strategy")
    enabled: bool = Field(True, description="Whether the strategy should be enabled")
    parameters: dict[str, Any] = Field(default_factory=dict, description="Initial parameter overrides")
    schedule: StrategyScheduleModel | None = Field(None, description="Trading schedule configuration")
    auto_start: bool = Field(False, description="Whether to start the strategy immediately")
    ignore_schedule: bool = Field(
        False, description="Start immediately even if outside the configured schedule"
    )

    def to_config(self) -> StrategyConfigModel:
        return StrategyConfigModel(
            strategy_id=self.strategy_id,
            strategy_type=self.strategy_type,
            title=self.title,
            description=self.description,
            enabled=self.enabled,
            parameters=self.parameters,
            schedule=self.schedule,
        )


class ParameterUpdatePayload(BaseModel):
    parameters: dict[str, Any] = Field(default_factory=dict)


class ScheduleUpdatePayload(BaseModel):
    skip_weekends: bool | None = None
    windows: list[TimeWindowModel] | None = None


def _get_manager(request: Request) -> StrategyManager:
    manager = getattr(request.app.state, "strategy_manager", None)
    if manager is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy manager unavailable")
    return manager


def _get_registry(request: Request) -> StrategyRegistry:
    registry = getattr(request.app.state, "strategy_registry", None)
    if registry is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy registry unavailable")
    return registry


def _get_runner(request: Request) -> StrategyRunner:
    runner = getattr(request.app.state, "strategy_runner", None)
    if runner is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy runner unavailable")
    return runner


def _get_performance(request: Request) -> StrategyPerformanceService:
    service = getattr(request.app.state, "strategy_performance", None)
    if service is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Performance service unavailable")
    return service


def _get_scheduler(request: Request) -> StrategyMetricsScheduler:
    scheduler = getattr(request.app.state, "strategy_metrics_scheduler", None)
    if scheduler is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Metrics scheduler unavailable")
    return scheduler


@router.get("/templates", summary="List available strategy templates")
async def list_templates(request: Request) -> dict[str, Any]:
    registry = _get_registry(request)
    templates = [
        {
            "identifier": info.identifier,
            "name": info.name,
            "description": info.description,
            "parameters": info.parameters,
        }
        for info in registry.list_templates()
    ]
    return {"templates": templates}


@router.get("", summary="List registered strategies")
async def list_strategies(request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    return {"strategies": manager.list_descriptions()}


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create a new strategy")
async def create_strategy(request: Request, payload: StrategyCreatePayload) -> dict[str, Any]:
    manager = _get_manager(request)
    registry = _get_registry(request)
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)

    config = payload.to_config()
    try:
        strategy = registry.create_instance(config)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        manager.register(strategy, auto_start=False)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    runner.register_config(strategy.name, config.model_dump())

    if payload.auto_start:
        await runner.start_strategy(strategy.name, ignore_schedule=payload.ignore_schedule)
        await scheduler.start_realtime_metrics(strategy.name)

    return {"strategy": manager.get(strategy.name).describe()}


@router.post("/{strategy_id}/start", summary="Start a registered strategy")
async def start_strategy(
    strategy_id: str, request: Request, ignore_schedule: bool = False
) -> dict[str, Any]:
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    await runner.start_strategy(strategy_id, ignore_schedule=ignore_schedule)
    await scheduler.start_realtime_metrics(strategy_id)
    manager = _get_manager(request)
    return {"strategy": manager.get(strategy_id).describe()}


@router.post("/{strategy_id}/stop", summary="Stop a running strategy")
async def stop_strategy(strategy_id: str, request: Request) -> dict[str, Any]:
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    await runner.stop_strategy(strategy_id)
    await scheduler.stop_realtime_metrics(strategy_id)
    manager = _get_manager(request)
    return {"strategy": manager.get(strategy_id).describe()}


@router.delete("/{strategy_id}", summary="Delete a strategy")
async def delete_strategy(strategy_id: str, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)

    try:
        await runner.stop_strategy(strategy_id)
    except StrategyRegistrationError:
        pass
    await scheduler.stop_realtime_metrics(strategy_id)

    try:
        manager.unregister(strategy_id)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    runner.unregister_config(strategy_id)
    return {"status": "deleted"}


@router.post("/{strategy_id}/parameters", summary="Update strategy parameters")
async def update_parameters(
    strategy_id: str, request: Request, payload: ParameterUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    try:
        applied = manager.apply_parameters(strategy_id, payload.parameters)
    except StrategyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"parameters": applied}


@router.post("/{strategy_id}/schedule", summary="Update strategy schedule")
async def update_schedule(
    strategy_id: str, request: Request, payload: ScheduleUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    windows = None
    if payload.windows is not None:
        windows = [window.as_tuple() for window in payload.windows]
    manager.update_schedule(
        strategy_id,
        windows=windows,
        skip_weekends=payload.skip_weekends,
    )
    return {"strategy": manager.get(strategy_id).describe()}


@router.get("/{strategy_id}/performance", summary="Fetch strategy performance summary")
async def get_performance(
    strategy_id: str,
    request: Request,
    period: str = "day",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    service = _get_performance(request)
    summary = await service.summarize(strategy_id, period)
    orders = await service.list_orders(strategy_id, period, page=page, page_size=page_size)
    realtime = await service.get_realtime_metrics(strategy_id)
    return {
        "summary": summary,
        "orders": orders,
        "realtime": realtime,
    }


@router.get("/{strategy_id}/metrics", summary="Fetch latest realtime metrics")
async def get_realtime_metrics(strategy_id: str, request: Request) -> dict[str, Any]:
    service = _get_performance(request)
    metrics = await service.get_realtime_metrics(strategy_id)
    return {"metrics": metrics or {}}


def include_routes(app) -> None:
    app.include_router(router)
