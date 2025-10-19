"""FastAPI routes for the strategy service."""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from .metrics import StrategyMetricsScheduler, StrategyPerformanceService
from .runtime import DomRuntimeTelemetryService
from .registry import StrategyConfigModel, StrategyRegistry, StrategyScheduleModel, TimeWindowModel
from .repository import (
    StrategyRecord,
    StrategyRepository,
    StrategyRiskSettingsModel,
    StrategyRiskSettingsRepository,
)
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
    file_path: str | None = Field(
        None, description="Filesystem path of the backing strategy source file",
    )
    symbol: str | None = Field(None, description="Primary trading symbol for the strategy")
    instrument: str | None = Field(
        None, description="Optional instrument identifier associated with the strategy"
    )
    strategy_origin: str | None = Field(
        None, description="Classify the strategy as internal or external",
    )
    data_source: str | None = Field(
        None, description="Preferred market data subscription source",
    )
    trigger_count: int | None = Field(
        None, description="Optional initial trigger count for the strategy",
    )
    last_triggered_at: datetime | None = Field(
        None, description="Timestamp of the last observed trigger",
    )
    enabled: bool = Field(True, description="Whether the strategy should be enabled")
    parameters: dict[str, Any] = Field(default_factory=dict, description="Initial parameter overrides")
    schedule: StrategyScheduleModel | None = Field(None, description="Trading schedule configuration")
    auto_start: bool = Field(False, description="Whether to start the strategy immediately")
    ignore_schedule: bool = Field(
        False, description="Start immediately even if outside the configured schedule"
    )

    def to_config(self) -> StrategyConfigModel:
        parameters: dict[str, Any] = dict(self.parameters)
        symbol = (self.symbol or "").strip()
        if symbol and "symbol" not in parameters:
            parameters["symbol"] = symbol
        origin = (self.strategy_origin or "internal").strip() or "internal"
        data_source = (self.data_source or None)
        trigger_count = int(self.trigger_count) if self.trigger_count is not None else 0
        return StrategyConfigModel(
            strategy_id=self.strategy_id,
            strategy_type=self.strategy_type,
            strategy_origin=origin,
            title=self.title,
            description=self.description,
            file_path=_normalise_file_path(self.file_path),
            enabled=self.enabled,
            parameters=parameters,
            schedule=self.schedule,
            primary_symbol=(symbol or None),
            data_source=data_source,
            trigger_count=trigger_count,
            last_triggered_at=self.last_triggered_at,
        )


class ParameterUpdatePayload(BaseModel):
    parameters: dict[str, Any] = Field(default_factory=dict)


class ScheduleUpdatePayload(BaseModel):
    skip_weekends: bool | None = None
    windows: list[TimeWindowModel] | None = None


class StrategySummaryUpdatePayload(BaseModel):
    primary_symbol: str | None = Field(
        None, description="Primary trading symbol configured for the strategy"
    )
    data_source: str | None = Field(
        None, description="Market data subscription source for the strategy"
    )
    trigger_count: int | None = Field(
        None, description="Total number of times the strategy has triggered"
    )
    last_triggered_at: datetime | None = Field(
        None, description="Timestamp of the last observed trigger"
    )
    strategy_origin: str | None = Field(
        None, description="Classify the strategy as internal or external"
    )


class StrategyRiskSettingsPayload(BaseModel):
    max_position: int | None = Field(
        None, description="Maximum concurrent open positions allowed"
    )
    forbid_pyramiding: bool | None = Field(
        None, description="Disallow increasing exposure on existing positions"
    )
    loss_threshold: float | None = Field(
        None, description="Loss threshold that triggers protective actions"
    )
    loss_duration_minutes: int | None = Field(
        None, description="Duration in minutes that loss must persist before triggering"
    )
    notify_on_breach: bool | None = Field(
        None, description="Emit notifications when a risk rule is breached"
    )

    def to_model(self, strategy_id: int | str) -> StrategyRiskSettingsModel:
        payload = self.model_dump()
        if payload.get("forbid_pyramiding") is None:
            payload["forbid_pyramiding"] = False
        if payload.get("notify_on_breach") is None:
            payload["notify_on_breach"] = True
        identifier = int(strategy_id)
        return StrategyRiskSettingsModel(strategy_id=identifier, **payload)


def _isoformat(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def _normalise_file_path(value: str | None) -> str | None:
    if value in (None, "", b""):
        return None
    text = str(value).strip()
    if not text:
        return None
    return text.replace("\\", "/")


def _serialize_schedule_model(
    schedule: StrategyScheduleModel | None,
) -> dict[str, Any] | None:
    if schedule is None:
        return None
    windows: list[dict[str, str]] = []
    for window in schedule.windows:
        windows.append({"start": str(window.start), "end": str(window.end)})
    return {"skip_weekends": schedule.skip_weekends, "windows": windows}


def _serialize_strategy_config(config: StrategyConfigModel) -> dict[str, Any]:
    return {
        "id": config.id,
        "name": config.strategy_id,
        "strategy_type": config.strategy_type,
        "title": config.title,
        "description": config.description,
        "file_path": config.file_path,
        "enabled": config.enabled,
        "parameters": dict(config.parameters),
        "schedule": _serialize_schedule_model(config.schedule),
        "strategy_origin": config.strategy_origin,
        "primary_symbol": config.primary_symbol,
        "data_source": config.data_source,
        "trigger_count": config.trigger_count,
        "last_triggered_at": _isoformat(config.last_triggered_at),
    }


def _serialize_strategy_record(record: StrategyRecord) -> dict[str, Any]:
    payload = _serialize_strategy_config(record.to_config())
    payload.setdefault("id", record.id)
    payload.setdefault("db_id", record.db_id)
    payload.update(
        {
            "created_at": _isoformat(record.created_at),
            "updated_at": _isoformat(record.updated_at),
        }
    )
    return payload


def _normalise_parameter_definitions(
    entries: Iterable[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Convert strategy parameter metadata into a JSON-friendly payload."""

    normalised: list[dict[str, Any]] = []
    if entries is None:
        return normalised
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        entry = dict(raw)
        name = entry.get("name")
        if not name:
            continue
        entry["name"] = str(name)
        label = entry.get("label")
        if label is not None and not isinstance(label, str):
            entry["label"] = str(label)
        param_type = entry.get("type")
        if param_type is not None and not isinstance(param_type, str):
            entry["type"] = str(param_type)
        if "default" in entry and "defaultValue" not in entry:
            entry["defaultValue"] = entry["default"]
        options = entry.get("options")
        if isinstance(options, Mapping):
            entry["options"] = [dict(options)]
        elif isinstance(options, Iterable) and not isinstance(options, (str, bytes)):
            normalised_options: list[Any] = []
            for option in options:
                if isinstance(option, Mapping):
                    normalised_options.append(dict(option))
                else:
                    normalised_options.append(option)
            entry["options"] = normalised_options
        normalised.append(entry)
    return normalised


def _resolve_parameter_definitions(
    *,
    strategy: BaseStrategy | None,
    config: StrategyConfigModel,
    registry: StrategyRegistry | None,
) -> list[dict[str, Any]]:
    if strategy is not None:
        return _normalise_parameter_definitions(strategy.describe_parameters())

    entries: Iterable[Mapping[str, Any]] | None = None
    template: BaseStrategy | None = None
    if registry is not None:
        try:
            template = registry.create_instance(config.model_copy())
        except StrategyRegistrationError:
            template = None
    if template is not None:
        entries = template.describe_parameters()
    elif config.parameters:
        entries = (
            {"name": name, "value": value} for name, value in config.parameters.items()
        )
    return _normalise_parameter_definitions(entries)


def _coerce_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    with suppress(TypeError, ValueError):
        return int(text)
    return None


def _serialize_risk_settings(
    settings: StrategyRiskSettingsModel | None,
) -> dict[str, Any] | None:
    if settings is None:
        return None
    identifier = _coerce_optional_int(settings.id) or _coerce_optional_int(settings.db_id)
    strategy_identifier = _coerce_optional_int(settings.strategy_id)
    return {
        "id": identifier,
        "strategy_id": strategy_identifier,
        "max_position": settings.max_position,
        "forbid_pyramiding": settings.forbid_pyramiding,
        "loss_threshold": settings.loss_threshold,
        "loss_duration_minutes": settings.loss_duration_minutes,
        "notify_on_breach": settings.notify_on_breach,
        "created_at": _isoformat(settings.created_at),
        "updated_at": _isoformat(settings.updated_at),
    }


def _snapshot_config_from_strategy(strategy: BaseStrategy) -> StrategyConfigModel:
    symbol = getattr(strategy, "symbol", None)
    symbol_value = None
    if isinstance(symbol, str):
        symbol_value = symbol.strip() or None
    elif symbol:
        symbol_value = str(symbol)
    data_source = getattr(strategy, "data_source", None)
    if isinstance(data_source, str):
        data_source = data_source.strip() or None
    origin = getattr(strategy, "strategy_origin", None) or "internal"
    strategy_type = getattr(strategy, "strategy_type", None) or strategy.__class__.__name__
    title = getattr(strategy, "title", None) or strategy.name
    description = getattr(strategy, "description", None)
    return StrategyConfigModel(
        strategy_id=strategy.name,
        strategy_type=strategy_type,
        title=title,
        description=description,
        enabled=strategy.enabled,
        parameters=_snapshot_parameters(strategy),
        schedule=_snapshot_schedule(strategy),
        strategy_origin=origin,
        primary_symbol=symbol_value,
        data_source=data_source,
    )


def _current_time_iso(service: StrategyPerformanceService) -> str:
    return _isoformat(service.current_time()) or datetime.now(timezone.utc).isoformat()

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


def _resolve_registry(request: Request) -> StrategyRegistry:
    resources = _get_resources(request)
    if resources is not None:
        resources.refresh_templates()
        return resources.registry
    return _get_registry(request)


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


def _get_runtime_telemetry(request: Request) -> DomRuntimeTelemetryService | None:
    return getattr(request.app.state, "strategy_runtime_telemetry", None)


def _get_repository(request: Request) -> StrategyRepository | None:
    return getattr(request.app.state, "strategy_repository", None)


def _get_risk_repository(
    request: Request, *, required: bool = False
) -> StrategyRiskSettingsRepository | None:
    repository = getattr(request.app.state, "strategy_risk_repository", None)
    if repository is None and required:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Strategy risk repository unavailable",
        )
    return repository


async def _get_persisted_record(
    repository: StrategyRepository | None, strategy_id: int | str
) -> StrategyRecord | None:
    if repository is None:
        return None
    record = await repository.get_record(strategy_id)
    if record is not None:
        return record
    if isinstance(strategy_id, str):
        return await repository.get_record_by_slug(strategy_id)
    return None


async def _require_strategy_record(
    repository: StrategyRepository | None, strategy_id: int
) -> StrategyRecord:
    record = await _get_persisted_record(repository, strategy_id)
    if record is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"Strategy '{strategy_id}' not found",
        )
    return record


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


def _describe_runtime_strategy(
    strategy: BaseStrategy | None, slug: str, identifier: int | None
) -> dict[str, Any] | None:
    if strategy is None:
        return None
    payload = dict(strategy.describe())
    payload.setdefault("name", slug)
    if identifier is not None:
        payload["id"] = identifier
    return payload


async def _persist_registered_strategy(
    manager: StrategyManager,
    runner: StrategyRunner,
    scheduler: StrategyMetricsScheduler,
    repository: StrategyRepository | None,
    strategy: BaseStrategy,
    config: StrategyConfigModel,
    *,
    auto_start: bool,
    ignore_schedule: bool,
) -> dict[str, Any]:
    persisted_config = config.model_copy(
        update={
            "parameters": _snapshot_parameters(strategy),
            "schedule": _snapshot_schedule(strategy),
            "enabled": strategy.enabled,
        }
    )

    runner.register_config(strategy.name, persisted_config.model_dump())

    record_id: int | None = None
    if repository is not None:
        record = await repository.save(persisted_config)
        if record is not None:
            persisted_config = record.to_config()
            record_id = record.id

    if auto_start:
        await runner.start_strategy(strategy.name, ignore_schedule=ignore_schedule)
        await scheduler.start_realtime_metrics(
            record_id if record_id is not None else strategy.name,
            slug=strategy.name,
        )

    runtime_strategy = manager.get(strategy.name)
    payload = _describe_runtime_strategy(runtime_strategy, strategy.name, record_id)
    if payload is None:
        fallback: dict[str, Any] = {"name": strategy.name}
        if record_id is not None:
            fallback["id"] = record_id
        payload = fallback

    return {"strategy": payload}


def _apply_optional_attributes(
    strategy: BaseStrategy,
    *,
    symbol: str | None,
    instrument: str | None,
    file_path: str | None,
) -> None:
    if symbol is not None and hasattr(strategy, "symbol"):
        setattr(strategy, "symbol", symbol)
    if instrument is not None and hasattr(strategy, "instrument"):
        setattr(strategy, "instrument", instrument)
    if file_path is not None:
        setattr(strategy, "file_path", file_path)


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
    repository = _get_repository(request)
    if repository is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy repository unavailable"
        )

    descriptions = manager.list_descriptions()
    if not descriptions:
        return {"strategies": []}

    records = await repository.list()
    records_by_slug: dict[str, StrategyRecord] = {record.slug: record for record in records}

    strategies: list[dict[str, Any]] = []
    for description in descriptions:
        slug = description.get("name")
        if not isinstance(slug, str) or not slug:
            continue

        record = records_by_slug.get(slug)
        if record is None:
            record = await _get_persisted_record(repository, slug)
        if record is None:
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                f"Persisted record for strategy '{slug}' unavailable",
            )

        payload = _serialize_strategy_record(record)
        payload.update(description)
        strategies.append(payload)

    return {"strategies": strategies}


@router.get("/{strategy_id:int}", summary="Fetch complete strategy detail")
async def get_strategy_detail(strategy_id: int, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    performance = _get_performance(request)
    risk_repository = _get_risk_repository(request)
    registry = _resolve_registry(request)

    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    strategy: BaseStrategy | None
    try:
        strategy = manager.get(slug)
    except StrategyRegistrationError:
        strategy = None

    config_model = record.to_config()
    config_payload = _serialize_strategy_record(record)

    parameter_definitions = _resolve_parameter_definitions(
        strategy=strategy,
        config=config_model,
        registry=registry,
    )
    config_payload["parameter_definitions"] = parameter_definitions

    runtime_snapshot = await performance.get_runtime_snapshot(record.id)
    runtime_payload: dict[str, Any] = dict(runtime_snapshot or {})
    if "summary" not in runtime_payload:
        realtime = await performance.get_realtime_metrics(record.id)
        if realtime is not None:
            runtime_payload["summary"] = dict(realtime)
    if "refreshed_at" not in runtime_payload:
        runtime_payload["refreshed_at"] = _current_time_iso(performance)
    runtime_payload.setdefault("id", record.id)
    runtime_payload.setdefault("name", slug)

    risk_settings = None
    if risk_repository is not None and record is not None:
        risk_settings = await risk_repository.get(record.id)

    runtime_status = {
        "active": strategy.active if strategy is not None else False,
        "enabled": strategy.enabled if strategy is not None else config_model.enabled,
    }

    runtime_detail = {
        "id": record.id,
        "name": slug,
        "status": runtime_status,
        "snapshot": runtime_payload,
        "trigger_count": config_model.trigger_count,
        "last_triggered_at": _isoformat(config_model.last_triggered_at),
    }

    return {
        "strategy": _describe_runtime_strategy(strategy, slug, record.id),
        "config": config_payload,
        "runtime": runtime_detail,
        "risk": _serialize_risk_settings(risk_settings),
    }


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create a new strategy")
async def create_strategy(request: Request, payload: StrategyCreatePayload) -> dict[str, Any]:
    manager = _get_manager(request)
    registry = _resolve_registry(request)
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    repository = _get_repository(request)

    config = payload.to_config()
    try:
        strategy = registry.create_instance(config)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _apply_optional_attributes(
        strategy,
        symbol=(payload.symbol or None),
        instrument=(payload.instrument or None),
        file_path=config.file_path,
    )

    try:
        manager.register(strategy, auto_start=False)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await _persist_registered_strategy(
        manager,
        runner,
        scheduler,
        repository,
        strategy,
        config,
        auto_start=payload.auto_start,
        ignore_schedule=payload.ignore_schedule,
    )


@router.put("/{strategy_id:int}", summary="Update an existing strategy")
async def update_strategy(
    strategy_id: int, request: Request, payload: StrategyCreatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    registry = _resolve_registry(request)
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    try:
        manager.get(slug)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    config = payload.to_config()
    try:
        strategy = registry.create_instance(config)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    _apply_optional_attributes(
        strategy,
        symbol=(payload.symbol or None),
        instrument=(payload.instrument or None),
        file_path=config.file_path,
    )

    target_name = strategy.name
    if target_name != slug:
        try:
            existing = manager.get(target_name)
        except StrategyRegistrationError:
            existing = None
        if existing is not None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Strategy '{target_name}' already registered",
            )

    try:
        await runner.stop_strategy(slug)
    except StrategyRegistrationError:
        pass

    try:
        await scheduler.stop_realtime_metrics(record.id, slug=slug)
    except StrategyRegistrationError:
        pass

    manager.unregister(slug)
    runner.unregister_config(slug)
    if repository is not None:
        # ensure the persisted record retains the existing identifier
        config.id = record.id

    try:
        manager.register(strategy, auto_start=False)
    except StrategyRegistrationError as exc:  # pragma: no cover - defensive
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await _persist_registered_strategy(
        manager,
        runner,
        scheduler,
        repository,
        strategy,
        config,
        auto_start=payload.auto_start,
        ignore_schedule=payload.ignore_schedule,
    )


@router.post("/{strategy_id:int}/start", summary="Start a registered strategy")
async def start_strategy(
    strategy_id: int, request: Request, ignore_schedule: bool = False
) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    try:
        await runner.start_strategy(slug, ignore_schedule=ignore_schedule)
    except StrategyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await scheduler.start_realtime_metrics(record.id, slug=slug)
    manager = _get_manager(request)
    payload = _describe_runtime_strategy(manager.get(slug), slug, record.id)
    return {"strategy": payload}


@router.post("/{strategy_id:int}/stop", summary="Stop a running strategy")
async def stop_strategy(strategy_id: int, request: Request) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    await runner.stop_strategy(slug)
    await scheduler.stop_realtime_metrics(record.id, slug=slug)
    manager = _get_manager(request)
    payload = _describe_runtime_strategy(manager.get(slug), slug, record.id)
    return {"strategy": payload}


@router.delete("/{strategy_id:int}", summary="Delete a strategy")
async def delete_strategy(strategy_id: int, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    runner = _get_runner(request)
    scheduler = _get_scheduler(request)
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id

    try:
        await runner.stop_strategy(slug)
    except StrategyRegistrationError:
        pass
    await scheduler.stop_realtime_metrics(record.id, slug=slug)

    try:
        manager.unregister(slug)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    runner.unregister_config(slug)
    if repository is not None:
        await repository.delete(record.id)
    risk_repository = _get_risk_repository(request)
    if risk_repository is not None:
        await risk_repository.delete(record.id)
    return {"status": "deleted"}


@router.post("/{strategy_id:int}/parameters", summary="Update strategy parameters")
async def update_parameters(
    strategy_id: int, request: Request, payload: ParameterUpdatePayload
) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    manager = _get_manager(request)
    try:
        applied = manager.apply_parameters(slug, payload.parameters)
    except StrategyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if repository is not None:
        stored = record.to_config()
        strategy = manager.get(slug)
        updated_config = stored.model_copy(
            update={
                "parameters": _snapshot_parameters(strategy),
                "schedule": _snapshot_schedule(strategy),
                "enabled": strategy.enabled,
            }
        )
        await repository.save(updated_config)
    return {"parameters": applied}


@router.post("/{strategy_id:int}/schedule", summary="Update strategy schedule")
async def update_schedule(
    strategy_id: int, request: Request, payload: ScheduleUpdatePayload
) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    manager = _get_manager(request)
    windows = None
    if payload.windows is not None:
        windows = [window.as_tuple() for window in payload.windows]
    manager.update_schedule(
        slug,
        windows=windows,
        skip_weekends=payload.skip_weekends,
    )
    strategy = manager.get(slug)
    if repository is not None:
        stored = record.to_config()
        updated_config = stored.model_copy(
            update={
                "parameters": _snapshot_parameters(strategy),
                "schedule": _snapshot_schedule(strategy),
                "enabled": strategy.enabled,
            }
        )
        await repository.save(updated_config)
    return {"strategy": _describe_runtime_strategy(strategy, slug, record.id)}


@router.post("/{strategy_id:int}/summary", summary="Update strategy summary metadata")
async def update_strategy_summary(
    strategy_id: int, request: Request, payload: StrategySummaryUpdatePayload
) -> dict[str, Any]:
    repository = _get_repository(request)
    if repository is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Strategy repository unavailable",
        )
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    stored = record.to_config()
    updates: dict[str, Any] = {}
    if payload.primary_symbol is not None:
        primary = payload.primary_symbol.strip() if isinstance(payload.primary_symbol, str) else payload.primary_symbol
        updates["primary_symbol"] = primary or None
    if payload.data_source is not None:
        data_source = payload.data_source.strip() if isinstance(payload.data_source, str) else payload.data_source
        updates["data_source"] = data_source or None
    if payload.trigger_count is not None:
        updates["trigger_count"] = payload.trigger_count
    if payload.last_triggered_at is not None:
        updates["last_triggered_at"] = payload.last_triggered_at
    if payload.strategy_origin is not None:
        updates["strategy_origin"] = payload.strategy_origin

    parameters = dict(stored.parameters)
    if "primary_symbol" in updates:
        symbol_value = updates["primary_symbol"]
        if symbol_value:
            parameters["symbol"] = symbol_value
        else:
            parameters.pop("symbol", None)

    updated_config = stored.model_copy(
        update={
            **updates,
            "parameters": parameters,
        }
    )

    saved_record = await repository.save(updated_config)

    manager = _get_manager(request)
    try:
        strategy = manager.get(slug)
    except StrategyRegistrationError:
        strategy = None

    if strategy is not None:
        if payload.primary_symbol is not None and hasattr(strategy, "symbol"):
            setattr(strategy, "symbol", updates.get("primary_symbol"))
        if payload.data_source is not None and hasattr(strategy, "data_source"):
            setattr(strategy, "data_source", updates.get("data_source"))

    return {"summary": _serialize_strategy_record(saved_record)}


@router.get("/{strategy_id:int}/runtime", summary="Fetch strategy runtime snapshot")
async def get_strategy_runtime(
    strategy_id: int, request: Request, refresh: bool = False
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    performance = _get_performance(request)
    telemetry = _get_runtime_telemetry(request)

    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    try:
        strategy = manager.get(slug)
    except StrategyRegistrationError:
        strategy = None

    config_model = record.to_config()

    telemetry_snapshot: Mapping[str, Any] | None = None
    if telemetry is not None:
        with suppress(KeyError):
            telemetry_snapshot = telemetry.snapshot(slug)

    if telemetry_snapshot is not None:
        refreshed_at = _current_time_iso(performance)
        snapshot = dict(telemetry_snapshot)
        snapshot["refreshed_at"] = refreshed_at
        await performance.publish_runtime_snapshot(record.id, snapshot)
    else:
        if refresh:
            snapshot = await performance.refresh_runtime_snapshot(record.id)
        else:
            snapshot = await performance.get_runtime_snapshot(record.id)
            if snapshot is None:
                realtime = await performance.get_realtime_metrics(record.id)
                if realtime is not None:
                    snapshot = {
                        "summary": dict(realtime),
                        "refreshed_at": _current_time_iso(performance),
                    }
                    await performance.publish_runtime_snapshot(record.id, snapshot)
                else:
                    snapshot = {
                        "summary": {},
                        "refreshed_at": _current_time_iso(performance),
                    }
                    await performance.publish_runtime_snapshot(record.id, snapshot)

    runtime_status = {
        "active": strategy.active if strategy is not None else False,
        "enabled": strategy.enabled if strategy is not None else config_model.enabled,
    }

    return {
        "strategy_id": record.id,
        "name": slug,
        "status": runtime_status,
        "snapshot": dict(snapshot),
        "trigger_count": config_model.trigger_count,
        "last_triggered_at": _isoformat(config_model.last_triggered_at),
    }


@router.get("/{strategy_id:int}/performance", summary="Fetch strategy performance summary")
async def get_performance(
    strategy_id: int,
    request: Request,
    period: str = "day",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    service = _get_performance(request)
    summary = await service.summarize(record.id, period)
    orders = await service.list_orders(record.id, period, page=page, page_size=page_size)
    realtime = await service.get_realtime_metrics(record.id)
    charts = await service.get_visual_metrics(record.id, period)
    calendar = await service.get_pnl_calendar(record.id, period)
    return {
        "summary": summary,
        "orders": orders,
        "realtime": realtime,
        "charts": charts,
        "calendar": calendar,
    }


@router.get("/{strategy_id:int}/metrics", summary="Fetch latest realtime metrics")
async def get_realtime_metrics(strategy_id: int, request: Request) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    service = _get_performance(request)
    metrics = await service.get_realtime_metrics(record.id)
    return {"metrics": metrics or {}}


@router.get("/{strategy_id:int}/risk-settings", summary="Fetch strategy risk controls")
async def get_strategy_risk_settings(
    strategy_id: int, request: Request
) -> dict[str, Any]:
    repository = _get_risk_repository(request, required=True)
    strategy_repository = _get_repository(request)
    if strategy_repository is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Strategy repository unavailable",
        )
    record = await _get_persisted_record(strategy_repository, strategy_id)
    if record is None:
        return {"risk_settings": None}
    settings = await repository.get(record.id)
    return {"risk_settings": _serialize_risk_settings(settings)}


@router.post("/{strategy_id:int}/risk-settings", summary="Persist strategy risk controls")
async def save_strategy_risk_settings(
    strategy_id: int, request: Request, payload: StrategyRiskSettingsPayload
) -> dict[str, Any]:
    repository = _get_risk_repository(request, required=True)
    strategy_repository = _get_repository(request)
    if strategy_repository is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Strategy repository unavailable",
        )
    record = await _require_strategy_record(strategy_repository, strategy_id)
    model = payload.to_model(record.id)
    record = await repository.save(model)
    return {"risk_settings": _serialize_risk_settings(record.to_model())}


@router.get("/{strategy_id:int}/candles", summary="Retrieve aggregated candles for visualisation")
async def get_strategy_candles(
    strategy_id: int,
    request: Request,
    interval: str = Query("5m", description="Requested candle interval"),
    dom: bool = Query(False, description="Include DOM ladder data"),
    trend: bool = Query(False, description="Include derived trend series"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)
    slug = record.strategy_id
    service = _get_performance(request)
    payload = await service.get_candles(
        record.id,
        interval=interval,
        include_dom=dom,
        include_trend=trend,
    )
    return payload


def include_routes(app) -> None:
    app.include_router(router)
