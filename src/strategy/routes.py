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
    strategy_id: str | None = Field(None, description="Unique identifier for the strategy instance")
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
        "name": config.title,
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


def _resolve_strategy_name_from_record(
    request: Request, record: StrategyRecord
) -> str:
    resources = _get_resources(request)
    if resources is not None:
        resolved = resources.get_strategy_name(record.id)
        if resolved:
            return resolved
    title = getattr(record, "title", None)
    if isinstance(title, str) and title.strip():
        return title
    return str(record.id)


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
        return await repository.get_record(strategy_id)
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
    resources: StrategyServiceResources | None = None,
) -> dict[str, Any]:
    persisted_config = config.model_copy(
        update={
            "parameters": _snapshot_parameters(strategy),
            "schedule": _snapshot_schedule(strategy),
            "enabled": strategy.enabled,
            "strategy_type": strategy.name,  # Use the actual registered name as strategy_type
        }
    )

    runner.register_config(strategy.name, persisted_config.model_dump())

    record_id: int | None = None
    if repository is not None:
        record = await repository.save(persisted_config)
        if record is not None:
            persisted_config = record.to_config()
            record_id = record.id
            if resources is not None and record_id is not None:
                resources._record_strategy_identity(strategy.name, record_id)
    elif resources is not None and persisted_config.id is not None:
        resources._record_strategy_identity(strategy.name, persisted_config.id)

    if auto_start:
        await runner.start_strategy(strategy.name, ignore_schedule=ignore_schedule)
        await scheduler.start_realtime_metrics(
            record_id if record_id is not None else strategy.name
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
    resources = _get_resources(request)
    resources = _get_resources(request)
    if repository is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy repository unavailable"
        )

    descriptions = manager.list_descriptions()
    if not descriptions:
        return {"strategies": []}

    records = await repository.list()
    records_by_name = {record.title: record for record in records}
    records_by_id = {str(record.id): record for record in records}
    resources = _get_resources(request)

    strategies: list[dict[str, Any]] = []
    for description in descriptions:
        strategy_name = description.get("name")
        if not isinstance(strategy_name, str) or not strategy_name:
            continue

        record = records_by_name.get(strategy_name)
        if record is None and resources is not None:
            identifier = resources.get_strategy_db_id(strategy_name)
            if identifier is not None:
                record = records_by_id.get(str(identifier))
                if record is None:
                    record = await _get_persisted_record(repository, identifier)
        if record is None:
            record = await _get_persisted_record(repository, strategy_name)
        if record is None:
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                f"Persisted record for strategy '{strategy_name}' unavailable",
            )

        payload = _serialize_strategy_record(record)
        payload.update(description)
        payload["name"] = _resolve_strategy_name_from_record(request, record)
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
    strategy_name = _resolve_strategy_name_from_record(request, record)
    strategy: BaseStrategy | None
    try:
        strategy = manager.get(strategy_name)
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
    runtime_payload.setdefault("name", strategy_name)

    risk_settings = None
    if risk_repository is not None and record is not None:
        risk_settings = await risk_repository.get(record.id)

    runtime_status = {
        "active": strategy.active if strategy is not None else False,
        "enabled": strategy.enabled if strategy is not None else config_model.enabled,
    }

    runtime_detail = {
        "id": record.id,
        "name": strategy_name,
        "status": runtime_status,
        "snapshot": runtime_payload,
        "trigger_count": config_model.trigger_count,
        "last_triggered_at": _isoformat(config_model.last_triggered_at),
    }

    return {
        "strategy": _describe_runtime_strategy(strategy, strategy_name, record.id),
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
    resources = _get_resources(request)
    resources = _get_resources(request)
    resources = _get_resources(request)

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
        resources=resources,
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
    resources = _get_resources(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)
    try:
        manager.get(strategy_name)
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
    if target_name != strategy_name:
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
        await runner.stop_strategy(strategy_name)
    except StrategyRegistrationError:
        pass

    try:
        await scheduler.stop_realtime_metrics(record.id)
    except StrategyRegistrationError:
        pass

    manager.unregister(strategy_name)
    runner.unregister_config(strategy_name)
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
        resources=resources,
    )


@router.post("/{strategy_id:int}/start", summary="Start a registered strategy")
async def start_strategy(
    strategy_id: int, request: Request, ignore_schedule: bool = False
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)
    try:
        strategy = manager.get(strategy_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    runner = _get_runner(request)
    await runner.start_strategy(strategy_name, ignore_schedule=ignore_schedule)

    return {"message": f"Strategy '{strategy_name}' started successfully"}


@router.post("/{strategy_id:int}/stop", summary="Stop a running strategy")
async def stop_strategy(strategy_id: int, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)
    try:
        strategy = manager.get(strategy_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    runner = _get_runner(request)
    await runner.stop_strategy(strategy_name)

    return {"message": f"Strategy '{strategy_name}' stopped successfully"}


@router.delete("/{strategy_id:int}", summary="Delete a strategy")
async def delete_strategy(strategy_id: int, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)

    # Stop the strategy if it's running
    try:
        strategy = manager.get(strategy_name)
        runner = _get_runner(request)
        await runner.stop_strategy(strategy_name)
    except StrategyRegistrationError:
        # Strategy not running, continue with deletion
        pass

    # Remove from manager
    with suppress(StrategyRegistrationError):
        manager.unregister(strategy_name)

    # Delete from database
    if repository:
        await repository.delete(strategy_id)

    return {"message": f"Strategy '{strategy_name}' deleted successfully"}


@router.post("/{strategy_id:int}/parameters", summary="Update strategy parameters")
async def update_parameters(
    strategy_id: int, request: Request, payload: ParameterUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)
    try:
        strategy = manager.get(strategy_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    applied = manager.apply_parameters(strategy_name, payload.parameters)

    # Persist parameter updates to database
    if repository:
        config = record.to_config()
        # Update the parameters in the config
        if config.parameters is None:
            config.parameters = {}
        config.parameters.update(applied)
        # Save the updated config to database
        await repository.save(config)

    return {
        "message": f"Parameters updated for strategy '{strategy_name}'",
        "parameters": applied,
    }


@router.post("/{strategy_id:int}/schedule", summary="Update strategy schedule")
async def update_schedule(
    strategy_id: int, request: Request, payload: ScheduleUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)
    try:
        manager.get(strategy_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    windows = None
    if payload.windows is not None:
        windows = [window.as_tuple() for window in payload.windows]

    manager.update_schedule(
        strategy_name,
        windows=windows,
        skip_weekends=payload.skip_weekends,
    )
    updated = manager.get(strategy_name)
    schedule_model = _snapshot_schedule(updated)

    if repository:
        config = record.to_config()
        config.schedule = schedule_model
        await repository.save(config)

    return {
        "message": f"Schedule updated for strategy '{strategy_name}'",
        "schedule": _serialize_schedule_model(schedule_model),
    }


@router.post("/{strategy_id:int}/summary", summary="Update strategy summary metadata")
async def update_strategy_summary(
    strategy_id: int, request: Request, payload: StrategySummaryUpdatePayload
) -> dict[str, Any]:
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)

    # Update the record in the database
    config = record.to_config()
    
    if payload.primary_symbol is not None:
        config.primary_symbol = payload.primary_symbol
    if payload.data_source is not None:
        config.data_source = payload.data_source
    if payload.trigger_count is not None:
        config.trigger_count = payload.trigger_count
    if payload.last_triggered_at is not None:
        config.last_triggered_at = payload.last_triggered_at
    if payload.strategy_origin is not None:
        config.strategy_origin = payload.strategy_origin

    serialized_summary: dict[str, Any] = {
        "primary_symbol": config.primary_symbol,
        "data_source": config.data_source,
        "trigger_count": config.trigger_count,
        "last_triggered_at": _isoformat(config.last_triggered_at),
        "strategy_origin": config.strategy_origin,
    }

    if repository:
        updated_record = await repository.save(config)
        serialized_config = _serialize_strategy_config(updated_record.to_config())
        summary_payload = serialized_summary | {
            "primary_symbol": serialized_config.get("primary_symbol"),
            "data_source": serialized_config.get("data_source"),
            "trigger_count": serialized_config.get("trigger_count"),
            "last_triggered_at": serialized_config.get("last_triggered_at"),
            "strategy_origin": serialized_config.get("strategy_origin"),
        }
        return {
            "message": f"Summary updated for strategy '{strategy_name}'",
            "summary": summary_payload,
            "config": serialized_config,
        }
    else:
        return {
            "message": f"Summary metadata updated for strategy '{strategy_name}' (in-memory only)",
            "summary": serialized_summary,
        }


@router.get("/{strategy_id:int}/runtime", summary="Fetch strategy runtime snapshot")
async def get_strategy_runtime(
    strategy_id: int, request: Request, refresh: bool = False
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)

    try:
        strategy = manager.get(strategy_name)
    except StrategyRegistrationError:
        strategy = None

    runtime_data = _describe_runtime_strategy(strategy, strategy_name, strategy_id)
    if runtime_data is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"Strategy '{strategy_name}' is not currently running",
        )

    runtime_data.setdefault("trigger_count", record.trigger_count)

    telemetry_service = _get_runtime_telemetry(request)
    if telemetry_service:
        try:
            telemetry_data = telemetry_service.snapshot(strategy_name)
            if telemetry_data:
                # Add refreshed_at timestamp for backward compatibility
                from datetime import datetime, timezone

                telemetry_data["refreshed_at"] = datetime.now(timezone.utc).isoformat()
                runtime_data.setdefault("telemetry", {}).update(telemetry_data)
        except Exception:
            # Telemetry fetch failed, but we can still return the runtime data
            pass

    if "telemetry" not in runtime_data:
        performance = _get_performance(request)
        snapshot_payload = await performance.get_runtime_snapshot(record.id) or {}
        if "summary" not in snapshot_payload:
            realtime = await performance.get_realtime_metrics(record.id)
            if realtime is not None:
                snapshot_payload["summary"] = dict(realtime)
        if "summary" not in snapshot_payload:
            snapshot_payload["summary"] = {
                "trigger_count": record.trigger_count,
                "primary_symbol": record.primary_symbol,
                "data_source": record.data_source,
                "last_triggered_at": _isoformat(record.last_triggered_at),
            }
        if snapshot_payload:
            runtime_data["telemetry"] = snapshot_payload

    result = {
        "strategy_id": strategy_id,
        "slug": strategy_name,
        "runtime": runtime_data,
    }

    if runtime_data and "trigger_count" in runtime_data:
        result["trigger_count"] = runtime_data["trigger_count"]

    # Add id and name fields to root level for backward compatibility
    if runtime_data and "id" in runtime_data:
        result["id"] = runtime_data["id"]
    if runtime_data and "name" in runtime_data:
        result["name"] = runtime_data["name"]
    
    # Add snapshot field to root level for backward compatibility
    if runtime_data and "telemetry" in runtime_data:
        result["snapshot"] = runtime_data["telemetry"]
    
    return result


@router.get("/{strategy_id:int}/performance", summary="Fetch strategy performance summary")
async def get_performance(
    strategy_id: int,
    request: Request,
    period: str = "day",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)

    summary = await performance.summarize(strategy_name, period)
    orders = await performance.list_orders(
        strategy_name, period, page=page, page_size=page_size
    )
    charts = await performance.get_visual_metrics(strategy_name, period)
    calendar = await performance.get_pnl_calendar(strategy_name, period)

    return {
        "strategy_id": strategy_id,
        "slug": strategy_name,
        "summary": summary,
        "orders": orders,
        "charts": charts,
        "calendar": calendar,
        "period": period,
        "page": page,
        "page_size": page_size,
    }


@router.get("/{strategy_id:int}/metrics", summary="Fetch latest realtime metrics")
async def get_realtime_metrics(strategy_id: int, request: Request) -> dict[str, Any]:
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)

    return {"strategy_id": strategy_id, "slug": strategy_name, "metrics": {}}


@router.get("/{strategy_id:int}/risk-settings", summary="Fetch strategy risk controls")
async def get_strategy_risk_settings(
    strategy_id: int, request: Request
) -> dict[str, Any]:
    repository = _get_repository(request)
    risk_repository = _get_risk_repository(request)

    record = await _require_strategy_record(repository, strategy_id)

    if risk_repository:
        settings = await risk_repository.get(strategy_id)
        return _serialize_risk_settings(settings) or {}
    else:
        return {}


@router.post("/{strategy_id:int}/risk-settings", summary="Persist strategy risk controls")
async def save_strategy_risk_settings(
    strategy_id: int, request: Request, payload: StrategyRiskSettingsPayload
) -> dict[str, Any]:
    repository = _get_repository(request)
    risk_repository = _get_risk_repository(request, required=True)

    record = await _require_strategy_record(repository, strategy_id)

    settings = payload.to_model(strategy_id)
    saved_settings = await risk_repository.save(settings)

    return _serialize_risk_settings(saved_settings) or {}


@router.get("/{strategy_id:int}/candles", summary="Retrieve aggregated candles for visualisation")
async def get_strategy_candles(
    strategy_id: int,
    request: Request,
    interval: str = Query("5m", description="Requested candle interval"),
    dom: bool = Query(False, description="Include DOM ladder data"),
    trend: bool = Query(False, description="Include derived trend series"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    resources = _get_resources(request)

    record = await _require_strategy_record(repository, strategy_id)
    strategy_name = _resolve_strategy_name_from_record(request, record)

    if not resources:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy resources service is not available",
        )

    candles = await resources.get_strategy_candles(
        strategy_name, interval=interval, include_dom=dom, include_trend=trend
    )

    return {"strategy_id": strategy_id, "slug": strategy_name, "candles": candles}


def include_routes(app) -> None:
    app.include_router(router)
