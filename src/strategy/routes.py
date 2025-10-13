"""FastAPI routes for the strategy service."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from .metrics import StrategyMetricsScheduler, StrategyPerformanceService
from .registry import StrategyConfigModel, StrategyRegistry, StrategyScheduleModel, TimeWindowModel
from .repository import StrategyRepository
from .runner import StrategyRunner
from .base import BaseStrategy, StrategyError, StrategyManager, StrategyRegistrationError
from .resources import StrategyServiceResources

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


def _get_resources(request: Request) -> StrategyServiceResources | None:
    return getattr(request.app.state, "strategy_resources", None)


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


def _get_repository(request: Request) -> StrategyRepository | None:
    return getattr(request.app.state, "strategy_repository", None)


def _get_settings(request: Request):
    settings = getattr(request.app.state, "strategy_settings", None)
    if settings is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy settings unavailable")
    return settings


def _resolve_strategy_root(settings) -> Path:
    base_dir = Path(__file__).resolve().parents[2]
    raw_dir = getattr(settings, "strategy_source_dir", "src/strategies")
    root = Path(raw_dir)
    if not root.is_absolute():
        root = (base_dir / root).resolve()
    return root


def _normalise_strategy_files(root: Path, package: str) -> list[dict[str, Any]]:
    if not root.exists():
        return []
    package = package.rstrip(".")
    files: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*.py")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        if any(part.startswith(".") for part in path.parts):
            continue
        relative = path.relative_to(root)
        module_parts = [part for part in relative.with_suffix("").parts if part]
        module = ".".join([part for part in (package, *module_parts) if part])
        files.append(
            {
                "path": relative.as_posix(),
                "name": relative.stem,
                "module": module,
            }
        )
    return files


def _snapshot_parameters(strategy: BaseStrategy) -> dict[str, Any]:
    parameters: dict[str, Any] = {}
    for entry in strategy.describe_parameters():
        name = entry.get("name")
        if not name:
            continue
        parameters[name] = entry.get("value")
    return parameters


def _snapshot_schedule(strategy: BaseStrategy) -> StrategyScheduleModel:
    schedule = strategy.runtime_config.schedule
    windows = [
        TimeWindowModel(
            start=window.start.strftime("%H:%M:%S"),
            end=window.end.strftime("%H:%M:%S"),
        )
        for window in schedule.windows
    ]
    return StrategyScheduleModel(skip_weekends=schedule.skip_weekends, windows=windows)


def _get_scheduler(request: Request) -> StrategyMetricsScheduler:
    scheduler = getattr(request.app.state, "strategy_metrics_scheduler", None)
    if scheduler is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Metrics scheduler unavailable")
    return scheduler


@router.get("/templates", summary="List available strategy templates")
async def list_templates(request: Request) -> dict[str, Any]:
    resources = _get_resources(request)
    if resources is not None:
        resources.refresh_templates()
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


@router.get("/files", summary="List available local strategy files")
async def list_strategy_files(request: Request) -> dict[str, Any]:
    settings = _get_settings(request)
    root = _resolve_strategy_root(settings)
    package = getattr(settings, "strategy_package", "src.strategies")
    files = _normalise_strategy_files(root, package)
    return {"files": files}


@router.get("", summary="List registered strategies")
async def list_strategies(request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    return {"strategies": manager.list_descriptions()}


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create a new strategy")
async def create_strategy(request: Request, payload: StrategyCreatePayload) -> dict[str, Any]:
    manager = _get_manager(request)
    resources = _get_resources(request)
    if resources is not None:
        resources.refresh_templates()
        registry = resources.registry
    else:
        registry = _get_registry(request)
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    repository = _get_repository(request)

    config = payload.to_config()
    try:
        strategy = registry.create_instance(config)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        manager.register(strategy, auto_start=False)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    persisted_config = config.model_copy(
        update={
            "parameters": _snapshot_parameters(strategy),
            "schedule": _snapshot_schedule(strategy),
            "enabled": strategy.enabled,
        }
    )

    runner.register_config(strategy.name, persisted_config.model_dump())

    if repository is not None:
        await repository.save(persisted_config)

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
    repository = _get_repository(request)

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
    if repository is not None:
        await repository.delete(strategy_id)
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
    repository = _get_repository(request)
    if repository is not None:
        stored = await repository.get(strategy_id)
        if stored is not None:
            strategy = manager.get(strategy_id)
            updated_config = stored.model_copy(
                update={
                    "parameters": _snapshot_parameters(strategy),
                    "schedule": _snapshot_schedule(strategy),
                    "enabled": strategy.enabled,
                }
            )
            await repository.save(updated_config)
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
    repository = _get_repository(request)
    strategy = manager.get(strategy_id)
    if repository is not None:
        stored = await repository.get(strategy_id)
        if stored is not None:
            updated_config = stored.model_copy(
                update={
                    "parameters": _snapshot_parameters(strategy),
                    "schedule": _snapshot_schedule(strategy),
                    "enabled": strategy.enabled,
                }
            )
            await repository.save(updated_config)
    return {"strategy": strategy.describe()}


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
