"""FastAPI routes for the strategy service."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
from importlib import import_module
from pathlib import Path
import time
from types import ModuleType
from typing import Any, Iterable, Mapping, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ConfigDict

from .metrics import StrategyMetricsScheduler, StrategyPerformanceService
from .runtime import DomRuntimeTelemetryService
from .registry import StrategyConfigModel, StrategyRegistry, StrategyScheduleModel, TimeWindowModel
from .schedule import DEFAULT_TIMEZONE
from .repository import (
    StrategyRecord,
    StrategyRepository,
    StrategyRiskSettingsModel,
    StrategyRiskSettingsRepository,
)
from .runner import StrategyRunner
from .base import BaseStrategy, StrategyError, StrategyManager, StrategyRegistrationError
from .resources import StrategyServiceResources, _record_to_risk_config, _resolve_strategy_streams
from .scanner.controller import ChildStrategyController
from .scanner.engine import ScannerMetadataUnavailable
from .scanner.hierarchy import StrategyHierarchy, StrategyOwnerContext
from .scanner.models import (
    ScannerScheduleConfig,
    ScannerSelection,
    ScannerSubscriptionSpec,
)
from .types import normalize_strategy_identifier
from ..server.market_data import (
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
)
from ..server.logs import LogReader, LogEntry
from src.strategies.candle import CandleSubscriptionStrategy
from src.strategies.dom import DOMSubscriptionStrategy
from src.strategy.scanner.strategy import ScannerStrategy as BaseScannerStrategy
from .scanner.metadata_fallback import load_fallback_metadata

__all__ = ["router", "include_routes"]


LOGGER = logging.getLogger(__name__)

_DEFAULT_RISK_LOG_PAGE_SIZE = 20
_MAX_RISK_LOG_PAGE_SIZE = 100
_RISK_EVENT_NAMES = {
    "strategy.order.blocked",
    "strategy.risk.evaluated",
    "strategy.signal.risk_blocked",
}
_RISK_EVENT_PREFIXES = ("strategy.protective_stop.",)

SCANNER_METADATA_FALLBACK: dict[str, Any] = load_fallback_metadata()
_SCANNER_SNAPSHOT_MAX_AGE = timedelta(minutes=5)

_CANDLE_BASE_NAME = CandleSubscriptionStrategy.__name__
_CANDLE_BASE_PATH = (
    f"{CandleSubscriptionStrategy.__module__}.{CandleSubscriptionStrategy.__name__}"
)
_DOM_BASE_NAME = DOMSubscriptionStrategy.__name__
_DOM_BASE_PATH = f"{DOMSubscriptionStrategy.__module__}.{DOMSubscriptionStrategy.__name__}"
_SCANNER_BASE_NAME = BaseScannerStrategy.__name__
_SCANNER_BASE_PATH = (
    f"{BaseScannerStrategy.__module__}.{BaseScannerStrategy.__name__}"
)

_PARAMETER_DEFINITION_CACHE: dict[tuple[int, str], list[dict[str, Any]]] = {}
_SCANNER_DEFINITION_CACHE: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
_REGISTRY_REFRESH_INTERVAL_SECONDS = 60.0
_REGISTRY_REFRESHED_AT: float | None = None
_RUNTIME_FETCH_TIMEOUT_SECONDS = 2.5


def _is_metadata_serializable(metadata: Mapping[str, Any]) -> bool:
    try:
        json.dumps(metadata)
    except (TypeError, ValueError):
        return False
    return True


def _coerce_metadata_strings(values: object) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        iterator: Iterable[Any] = [values]
    elif isinstance(values, Iterable) and not isinstance(values, (str, bytes)):
        iterator = values
    else:
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in iterator:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    cleaned.sort()
    return cleaned


def _coerce_metadata_filters(values: object) -> list[dict[str, Any]]:
    if values is None:
        return []

    def _coerce_iterable(candidate: object) -> Iterable[Any] | None:
        if isinstance(candidate, Mapping):
            return candidate.values()
        if isinstance(candidate, Iterable) and not isinstance(candidate, (str, bytes)):
            return candidate
        return None

    entries = _coerce_iterable(values)
    if entries is None:
        return []

    sanitised: list[dict[str, Any]] = []
    seen: set[str] = set()

    for candidate in entries:
        if not isinstance(candidate, Mapping):
            continue
        raw_key = candidate.get("key")
        if not isinstance(raw_key, str):
            continue
        key = raw_key.strip()
        if not key or key in seen:
            continue
        payload: dict[str, Any] = {"key": key}

        def _copy_string(target: str, *sources: str, lower: bool = False) -> None:
            for source in sources or (target,):
                value = candidate.get(source)
                if isinstance(value, str):
                    text = value.strip()
                    if not text:
                        continue
                    payload[target] = text.lower() if lower else text
                    return

        def _copy_value(target: str, *sources: str) -> None:
            for source in sources or (target,):
                if source not in candidate:
                    continue
                value = candidate.get(source)
                if value is None:
                    continue
                if _is_metadata_serializable(value):
                    payload[target] = value
                    return

        def _copy_bool(target: str, *sources: str) -> None:
            for source in sources or (target,):
                value = candidate.get(source)
                if isinstance(value, bool):
                    payload[target] = value
                    return

        def _copy_number(target: str, *sources: str) -> None:
            for source in sources or (target,):
                value = candidate.get(source)
                if isinstance(value, (int, float)):
                    payload[target] = value
                    return

        _copy_string("label", "label")
        _copy_string("type", "type", lower=True)
        _copy_string("description", "description")
        _copy_string("placeholder", "placeholder")
        _copy_value("defaultValue", "defaultValue", "default_value")
        _copy_number("min", "min")
        _copy_number("max", "max")
        _copy_number("step", "step")
        _copy_bool("required", "required")

        options_raw = _coerce_iterable(candidate.get("options"))
        if options_raw is not None:
            options: list[dict[str, Any]] = []
            for option in options_raw:
                if not isinstance(option, Mapping):
                    continue
                option_payload: dict[str, Any] = {}
                label = option.get("label")
                if isinstance(label, str):
                    text = label.strip()
                    if text:
                        option_payload["label"] = text
                elif label is not None and _is_metadata_serializable(label):
                    option_payload["label"] = label
                value = option.get("value")
                if value is not None and _is_metadata_serializable(value):
                    option_payload["value"] = value
                if "value" not in option_payload:
                    continue
                if option_payload and _is_metadata_serializable(option_payload):
                    options.append(option_payload)
            if options:
                payload["options"] = options

        if not _is_metadata_serializable(payload):
            continue

        sanitised.append(payload)
        seen.add(key)

    return sanitised


async def _await_with_timeout(
    label: str, coroutine: Any, timeout_seconds: float
) -> Any | None:
    try:
        return await asyncio.wait_for(coroutine, timeout=timeout_seconds)
    except asyncio.TimeoutError:
        LOGGER.warning(
            "Timed out while fetching %s (timeout=%.2fs)",
            label,
            timeout_seconds,
            extra={"event": "strategy.runtime.fetch_timeout", "label": label},
        )
    except Exception:
        LOGGER.exception(
            "Failed while fetching %s",
            label,
            extra={"event": "strategy.runtime.fetch_failed", "label": label},
        )
    return None


def _build_scanner_metadata_payload(
    metadata: Mapping[str, Any] | None,
    fallback_payload: Mapping[str, Any] | None,
) -> dict[str, Any]:
    source_payload = metadata if isinstance(metadata, Mapping) else {}
    fallback = fallback_payload if isinstance(fallback_payload, Mapping) else {}

    def _with_fallback(key: str) -> list[str]:
        primary = _coerce_metadata_strings(source_payload.get(key))
        if primary:
            return primary
        return _coerce_metadata_strings(fallback.get(key))

    instruments = _with_fallback("instruments")
    locations = _with_fallback("locations")
    scan_codes = _with_fallback("scanCodes")

    filters = _coerce_metadata_filters(source_payload.get("filterDefinitions"))
    if not filters:
        filters = _coerce_metadata_filters(fallback.get("filterDefinitions"))

    return {
        "instruments": instruments,
        "locations": locations,
        "scanCodes": scan_codes,
        "filterDefinitions": filters,
    }


def _safe_import_module(name: str) -> ModuleType | None:
    try:
        return import_module(name)
    except Exception:  # pragma: no cover - defensive logging
        LOGGER.exception("Failed to import strategy module '%s'", name)
        return None


def _instantiate_strategy_class(cls: type[BaseStrategy]) -> BaseStrategy | None:
    try:
        return cls()  # type: ignore[call-arg]
    except TypeError:
        try:
            return cls(name=getattr(cls, "name", cls.__name__))  # type: ignore[call-arg]
        except Exception:
            LOGGER.exception("Failed to instantiate strategy %s", cls.__qualname__)
            return None
    except Exception:
        LOGGER.exception("Failed to instantiate strategy %s", cls.__qualname__)
        return None


def _resolve_base_metadata(cls: type[BaseStrategy]) -> tuple[str, str] | None:
    if issubclass(cls, CandleSubscriptionStrategy):
        return _CANDLE_BASE_NAME, _CANDLE_BASE_PATH
    if issubclass(cls, DOMSubscriptionStrategy):
        return _DOM_BASE_NAME, _DOM_BASE_PATH
    if issubclass(cls, BaseScannerStrategy):
        return _SCANNER_BASE_NAME, _SCANNER_BASE_PATH
    return None


def _normalise_schedule_metadata(schedule: Any) -> dict[str, Any] | None:
    if schedule is None:
        return None
    skip_weekends = getattr(schedule, "skip_weekends", None)
    describe = getattr(schedule, "describe", None)
    windows: list[dict[str, Any]] = []
    if callable(describe):
        try:
            windows = list(describe())
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to describe strategy schedule")
            windows = []
    return {
        "skip_weekends": bool(skip_weekends) if skip_weekends is not None else None,
        "windows": windows,
    }


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    candidate = text
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    with suppress(ValueError):
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _is_scanner_snapshot_recent(scanner: Mapping[str, Any], now: datetime) -> bool:
    last_run = scanner.get("last_run")
    last_run_dt = _parse_iso_timestamp(last_run)
    if last_run_dt is None:
        return False
    current = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return current - last_run_dt <= _SCANNER_SNAPSHOT_MAX_AGE


def _as_serializable_mapping(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    if is_dataclass(value):
        return asdict(value)
    describe = getattr(value, "describe", None)
    if callable(describe):
        try:
            described = describe()
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to describe mapping payload")
            described = None
        if isinstance(described, Mapping):
            return dict(described)
    to_payload = getattr(value, "to_ib_payload", None)
    if callable(to_payload):
        try:
            payload = to_payload()
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to convert scanner payload")
            payload = None
        if isinstance(payload, Mapping):
            return dict(payload)
    return None


def _strategy_metadata_for_module(
    module: ModuleType, relative_path: str, package: str
) -> dict[str, Any] | None:
    expected_suffix = relative_path.replace("\\", "/")
    module_prefix = package.rstrip(".")
    expected_full = expected_suffix
    if module_prefix:
        expected_full = f"{module_prefix.replace('.', '/')}/{expected_suffix}"

    candidates: list[tuple[int, dict[str, Any]]] = []

    for _, cls in inspect.getmembers(module, inspect.isclass):
        if cls is BaseStrategy or not issubclass(cls, BaseStrategy):
            continue
        if cls.__module__ != module.__name__:
            continue
        base_info = _resolve_base_metadata(cls)
        if base_info is None:
            continue

        metadata: dict[str, Any] = {
            "class_name": cls.__name__,
            "qualified_name": f"{cls.__module__}.{cls.__name__}",
            "base_class": base_info[0],
            "base_class_path": base_info[1],
            "strategy_type": getattr(cls, "strategy_type", None),
            "strategy_name": getattr(cls, "name", None),
            "file_path": None,
            "description": None,
            "parameters": [],
            "schedule": None,
            "summary_points": None,
        }

        score = 0
        instance = _instantiate_strategy_class(cls)
        if instance is not None:
            metadata["strategy_name"] = getattr(instance, "name", metadata["strategy_name"])
            metadata["description"] = getattr(instance, "description", None)
            strategy_type = getattr(instance, "strategy_type", None)
            if strategy_type:
                metadata["strategy_type"] = strategy_type
            file_path = getattr(instance, "file_path", None)
            if isinstance(file_path, str):
                normalised = file_path.replace("\\", "/")
                metadata["file_path"] = normalised
                if normalised == expected_full:
                    score += 6
                elif normalised.endswith(expected_suffix):
                    score += 4
            try:
                parameters = instance.describe_parameters()
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("Failed to describe parameters for %s", cls.__qualname__)
                parameters = []
            metadata["parameters"] = parameters or []
            schedule = getattr(getattr(instance, "runtime_config", None), "schedule", None)
            normalised_schedule = _normalise_schedule_metadata(schedule)
            if normalised_schedule:
                metadata["schedule"] = normalised_schedule
            summary_points = getattr(instance, "summary_points", None)
            if summary_points:
                try:
                    metadata["summary_points"] = list(summary_points)
                except TypeError:
                    metadata["summary_points"] = None
        else:
            description = getattr(cls, "description", None)
            if isinstance(description, str) and description.strip():
                metadata["description"] = description

        if metadata["description"]:
            score += 2

        class_hint = cls.__name__.lower()
        if expected_suffix.endswith(".py") and expected_suffix[:-3].endswith(class_hint):
            score += 1
        if metadata["parameters"]:
            score += 1

        if not _is_metadata_serializable(metadata):
            continue

        candidates.append((score, metadata))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _resolve_strategy_file_metadata(
    module: str, relative: Path, package: str
) -> dict[str, Any] | None:
    module_obj = _safe_import_module(module)
    if module_obj is None:
        return None
    metadata = _strategy_metadata_for_module(module_obj, relative.as_posix(), package)
    if metadata is None:
        return None
    return metadata


def _module_name_from_relative(relative: Path, package: str) -> str:
    package = package.rstrip(".")
    module_parts = [part for part in relative.with_suffix("").parts if part]
    if package and module_parts:
        return ".".join((package, *module_parts))
    if package and not module_parts:
        return package
    return ".".join(module_parts)


system_router = APIRouter(tags=["system"])


@system_router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    resources = _get_resources(request)

    redis_ready = True
    if resources and resources.redis_manager is not None:
        redis_ready = getattr(request.app.state, "redis_client", None) is not None

    dependencies: dict[str, bool] = {"redis": redis_ready}
    status = "ok" if all(dependencies.values()) else "degraded"

    return {
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
    }


@system_router.get(
    "/strategy/scanner/metadata",
    summary="Fetch available IB scanner enumerations",
)
async def get_scanner_metadata(request: Request) -> dict[str, Any]:
    resources = _get_resources(request)
    client = getattr(resources, "ib_scanner_client", None)
    if client is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scanner client unavailable",
        )

    cached_payload: dict[str, Any] | None = None
    getter = getattr(client, "get_cached_scanner_metadata", None)
    if callable(getter):
        try:
            cached_value = getter()
        except Exception:  # pragma: no cover - defensive cache path
            LOGGER.debug("Failed to obtain cached scanner metadata", exc_info=True)
        else:
            if isinstance(cached_value, Mapping):
                filter_definitions: list[Any] = []
                raw_filters = cached_value.get("filterDefinitions", [])
                if isinstance(raw_filters, Mapping):
                    filter_definitions = [
                        entry for entry in raw_filters.values() if isinstance(entry, Mapping)
                    ]
                elif isinstance(raw_filters, Iterable) and not isinstance(raw_filters, (str, bytes)):
                    filter_definitions = [
                        entry for entry in raw_filters if isinstance(entry, Mapping)
                    ]
                cached_payload = {
                    "instruments": list(cached_value.get("instruments", [])),
                    "locations": list(cached_value.get("locations", [])),
                    "scanCodes": list(cached_value.get("scanCodes", [])),
                    "filterDefinitions": filter_definitions,
                }

    fallback_payload: Mapping[str, Any] = cached_payload or load_fallback_metadata()
    source: Literal["live", "cache"] = "live"
    try:
        metadata = await client.fetch_scanner_metadata()
    except asyncio.CancelledError:
        LOGGER.warning("strategy.scanner.metadata.cancelled_using_fallback")
        metadata = fallback_payload
        source = "cache"
    except ScannerMetadataUnavailable as exc:
        LOGGER.warning(
            "strategy.scanner.metadata.unavailable_using_fallback error=%s", exc
        )
        metadata = fallback_payload
        source = "cache"
    except asyncio.TimeoutError as exc:
        LOGGER.warning(
            "strategy.scanner.metadata.timeout_using_fallback error=%s", exc
        )
        metadata = fallback_payload
        source = "cache"
    except (TimeoutError, ConnectionError, OSError) as exc:
        LOGGER.warning(
            "strategy.scanner.metadata.connection_failed_using_fallback error=%s",
            exc,
        )
        metadata = fallback_payload
        source = "cache"
    except Exception as exc:  # pragma: no cover - defensive logging
        LOGGER.exception("Failed to fetch scanner metadata")
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail="Failed to fetch scanner metadata",
        ) from exc

    timestamp = datetime.now(timezone.utc)
    payload = _build_scanner_metadata_payload(metadata, fallback_payload)
    payload["source"] = source
    payload["fetchedAt"] = timestamp
    return payload


@system_router.post(
    "/strategy/scanner/metadata/refresh",
    summary="Force refresh of the scanner metadata cache",
)
async def refresh_scanner_metadata(request: Request) -> dict[str, Any]:
    resources = _get_resources(request)
    metadata = await resources.refresh_scanner_metadata_snapshot()
    if metadata is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scanner metadata refresh failed",
        )

    timestamp = datetime.now(timezone.utc)
    fallback_payload = load_fallback_metadata()
    payload = _build_scanner_metadata_payload(metadata, fallback_payload)
    payload["source"] = "live"
    payload["fetchedAt"] = timestamp
    return payload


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
    timezone: str | None = Field(None, description="IANA timezone identifier for the schedule")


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
        return StrategyRiskSettingsModel(strategy_ref_id=identifier, **payload)


class ScannerChildSelectionPayload(BaseModel):
    """Payload describing a scanner selection used to spawn a child strategy."""

    model_config = ConfigDict(extra="allow")

    symbol: str = Field(..., description="Symbol selected by the scanner")
    rank: int = Field(..., ge=0, description="Rank assigned by the scanner feed")
    score: float | None = Field(
        None, description="Optional score returned by the scanner feed"
    )
    contract_id: int | None = Field(
        None, description="Optional contract identifier returned by the scanner"
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description="Additional metadata associated with the selection",
    )

    def to_selection(self) -> ScannerSelection:
        symbol = (self.symbol or "").strip().upper()
        if not symbol:
            raise ValueError("symbol must be provided for scanner selections")
        details = dict(self.details or {})
        extra = getattr(self, "model_extra", None) or {}
        for key, value in extra.items():
            details[key] = value
        return ScannerSelection(
            symbol=symbol,
            rank=int(self.rank),
            score=self.score,
            contract_id=self.contract_id,
            details=details,
        )


class ScannerChildrenUpdatePayload(BaseModel):
    """Payload accepted when synchronising scanner child strategies."""

    selections: list[ScannerChildSelectionPayload] = Field(
        default_factory=list,
        description="Ordered collection of selections to activate",
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Optional metadata applied to the parent hierarchy entry",
    )


class ScannerChildStatusPayload(BaseModel):
    """Representation of a scanner-managed child strategy."""

    model_config = ConfigDict(extra="ignore")

    key: str = Field(..., description="Runtime key used to identify the child strategy")
    strategy_id: str | None = Field(
        None, description="Normalised strategy identifier used for metrics aggregation"
    )
    parent_key: str | None = Field(
        None, description="Identifier of the parent strategy within the hierarchy"
    )
    parent_id: str | None = Field(
        None, description="Normalised identifier of the parent strategy"
    )
    symbol: str | None = Field(
        None, description="Symbol associated with the child strategy"
    )
    name: str | None = Field(
        None, description="Runtime name reported by the child strategy"
    )
    title: str | None = Field(
        None, description="Optional descriptive title for the child strategy"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional metadata captured for the child",
    )
    metrics_owner_id: str | None = Field(
        None, description="Identifier used when aggregating metrics for the child"
    )
    status: dict[str, Any] | None = Field(
        default=None, description="Runtime status flags for the child strategy"
    )


class ScannerChildrenResponse(BaseModel):
    """Envelope returned when listing scanner child strategies."""

    strategy_id: int = Field(..., description="Identifier of the parent strategy")
    name: str | None = Field(
        None, description="Runtime name of the parent strategy"
    )
    parent: dict[str, Any] | None = Field(
        default=None,
        description="Metadata describing the parent strategy",
    )
    refreshed_at: str = Field(
        ..., description="Timestamp when the response payload was generated"
    )
    children: list[ScannerChildStatusPayload] = Field(
        default_factory=list,
        description="Current set of active child strategies",
    )
    total: int = Field(0, description="Total number of tracked child strategies")


class ScannerSummaryResponse(BaseModel):
    """Response payload exposing the latest scanner execution snapshot."""

    strategy_id: int = Field(..., description="Identifier of the parent strategy")
    name: str | None = Field(
        None, description="Runtime name of the parent strategy"
    )
    refreshed_at: str | None = Field(
        None, description="Timestamp of the latest scanner snapshot"
    )
    scanner: dict[str, Any] | None = Field(
        default=None,
        description="Latest scanner execution metadata returned by the runtime",
    )


class ScannerProfileUpdatePayload(BaseModel):
    """Payload accepted when updating a scanner subscription profile."""

    model_config = ConfigDict(extra="allow")

    instrument: str | None = Field(
        default=None, description="Instrument type requested from the scanner"
    )
    location_code: str | None = Field(
        default=None, description="Scanner location code to query"
    )
    scan_code: str | None = Field(
        default=None, description="Scanner query code to execute"
    )
    number_of_rows: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of rows to request from the scanner",
    )
    filters: dict[str, Any] | None = Field(
        default=None,
        description="Optional filter overrides applied to the scanner request",
    )
    tag_filters: dict[str, Any] | None = Field(
        default=None,
        description="Explicit tag filter mapping persisted alongside the profile",
    )


class ScannerScheduleUpdatePayload(BaseModel):
    """Payload accepted when updating the scanner execution schedule."""

    model_config = ConfigDict(extra="allow")

    frequency: str | None = Field(
        default=None, description="Schedule frequency (daily, weekly, monthly)",
    )
    time_of_day: str | None = Field(
        default=None, description="Time of day when the scanner should run",
    )
    timezone: str | None = Field(
        default=None, description="Timezone identifier associated with the schedule",
    )
    weekdays: list[int | str] | None = Field(
        default=None,
        description="Weekday values applied when the schedule runs weekly",
    )
    day_of_month: int | None = Field(
        default=None, description="Day of month used for monthly schedules",
    )
    offset_seconds: int | None = Field(
        default=None,
        description="Offset in seconds applied to the scheduled trigger",
    )

    def to_updates(self) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        extra = getattr(self, "model_extra", None) or {}
        if extra:
            payload.update(extra)
        return payload


class ScannerTemplateUpdatePayload(BaseModel):
    """Payload accepted when mutating scanner child template configuration."""

    child_strategy_type: str | None = Field(
        default=None,
        description="Template identifier applied when spawning child strategies",
    )
    child_parameters: dict[str, Any] | None = Field(
        default=None,
        description="Partial parameter overrides applied to child strategies",
    )
    max_children: int | None = Field(
        default=None,
        description="Maximum number of concurrently running child strategies",
    )
    selection_limit: int | None = Field(
        default=None,
        description="Limit on the number of selections activated per scan",
    )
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
    return {
        "skip_weekends": schedule.skip_weekends,
        "windows": windows,
        "timezone": schedule.timezone or DEFAULT_TIMEZONE,
        "timezone_notice": schedule.timezone_notice,
    }


def _inject_template_metadata(
    payload: dict[str, Any], strategy_type: str | None, registry: StrategyRegistry | None
) -> None:
    if registry is None or not isinstance(strategy_type, str) or not strategy_type:
        return

    template = registry.get_template(strategy_type)
    if template is None:
        return

    if issubclass(template, CandleSubscriptionStrategy):
        is_kline = getattr(template, "is_kline_strategy", None)
        if is_kline is not None:
            payload["is_kline_strategy"] = is_kline
        data_feed_mode = getattr(template, "data_feed_mode", None)
        if data_feed_mode is not None:
            payload["data_feed_mode"] = data_feed_mode


def _serialize_strategy_config(
    config: StrategyConfigModel, registry: StrategyRegistry | None = None
) -> dict[str, Any]:
    payload = {
        "id": config.id,
        "name": config.title,
        "strategy_type": config.strategy_type,
        "title": config.title,
        "description": config.description,
        "file_path": config.file_path,
        "enabled": config.enabled,
        "parameters": dict(config.parameters),
        "schedule": _serialize_schedule_model(config.schedule),
        "scanner_profile": dict(config.scanner_profile)
        if config.scanner_profile is not None
        else None,
        "scanner_schedule": dict(config.scanner_schedule)
        if config.scanner_schedule is not None
        else None,
        "scanner_filter_definitions": dict(config.scanner_filter_definitions)
        if config.scanner_filter_definitions is not None
        else None,
        "scanner_tag_filters": dict(config.scanner_tag_filters)
        if config.scanner_tag_filters is not None
        else None,
        "child_strategy_type": config.child_strategy_type,
        "child_parameters": dict(config.child_parameters),
        "max_children": config.max_children,
        "selection_limit": config.selection_limit,
        "strategy_origin": config.strategy_origin,
        "primary_symbol": config.primary_symbol,
        "data_source": config.data_source,
        "trigger_count": config.trigger_count,
        "last_triggered_at": _isoformat(config.last_triggered_at),
    }

    _inject_template_metadata(payload, config.strategy_type, registry)
    return payload


def _serialize_strategy_record(
    record: StrategyRecord, registry: StrategyRegistry | None = None
) -> dict[str, Any]:
    payload = _serialize_strategy_config(record.to_config(), registry)
    payload.setdefault("id", record.id)
    payload.setdefault("db_id", record.db_id)
    payload.update(
        {
            "created_at": _isoformat(record.created_at),
            "updated_at": _isoformat(record.updated_at),
        }
    )
    return payload


def _parent_candidate_keys(
    record: StrategyRecord, strategy: BaseStrategy | None
) -> list[Any]:
    candidates: list[Any] = []
    if strategy is not None:
        identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
        if identifier is not None:
            candidates.append(identifier)
        name = getattr(strategy, "name", None)
        if isinstance(name, str) and name:
            candidates.append(name)
    identifier = normalize_strategy_identifier(record.id)
    if identifier is not None:
        candidates.append(identifier)
    if record.name:
        candidates.append(record.name)
    return [candidate for candidate in candidates if candidate not in (None, "")]


def _resolve_children_for_parent(
    hierarchy: StrategyHierarchy,
    record: StrategyRecord,
    strategy: BaseStrategy | None,
) -> tuple[Any | None, tuple[StrategyOwnerContext, ...]]:
    candidates = _parent_candidate_keys(record, strategy)
    if not candidates:
        return None, ()
    for candidate in candidates:
        contexts = hierarchy.children_of(candidate)
        if contexts:
            return candidate, contexts
    return candidates[0], ()


def _parent_metadata(
    hierarchy: StrategyHierarchy | None, parent_key: Any
) -> dict[str, Any]:
    if hierarchy is None or parent_key is None:
        return {}
    try:
        context = hierarchy.resolve_owner(parent_key)
    except Exception:  # pragma: no cover - defensive lookup
        context = None
    if context is None:
        return {}
    metadata = _as_serializable_mapping(context.metadata)
    return metadata or {}


def _build_parent_payload(
    record: StrategyRecord,
    strategy: BaseStrategy | None,
    parent_key: Any,
    hierarchy: StrategyHierarchy | None,
) -> dict[str, Any]:
    identifier = None
    if strategy is not None:
        identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
    if identifier is None:
        identifier = normalize_strategy_identifier(record.id)
    payload: dict[str, Any] = {
        "id": identifier if identifier is not None else str(record.id),
        "key": str(parent_key) if parent_key is not None else record.name,
        "name": getattr(strategy, "name", record.name),
        "title": getattr(strategy, "title", record.title if hasattr(record, "title") else record.name),
        "strategy_type": getattr(strategy, "strategy_type", None) or record.strategy_type,
    }
    description = getattr(strategy, "description", None)
    if not description:
        description = record.description
    if description:
        payload["description"] = description
    metadata = _parent_metadata(hierarchy, parent_key)
    if metadata:
        payload["metadata"] = metadata
    return {key: value for key, value in payload.items() if value not in (None, "")}


def _child_metadata(context: StrategyOwnerContext) -> dict[str, Any]:
    metadata = _as_serializable_mapping(context.metadata)
    return metadata or {}


def _serialize_child_context(
    context: StrategyOwnerContext, manager: StrategyManager
) -> ScannerChildStatusPayload:
    metadata = _child_metadata(context)
    # Coerce identifiers to strings for Pydantic schema compatibility
    _strategy_id = normalize_strategy_identifier(context.strategy_id)
    _parent_id = normalize_strategy_identifier(context.parent_id)
    _metrics_owner_id = normalize_strategy_identifier(context.metrics_owner_id)
    strategy_id: str | None = None if _strategy_id is None else str(_strategy_id)
    parent_id: str | None = None if _parent_id is None else str(_parent_id)
    metrics_owner_id: str | None = None if _metrics_owner_id is None else str(_metrics_owner_id)
    status: dict[str, Any] | None = None
    name: str | None = None
    title: str | None = None
    try:
        strategy = manager.get(context.key)
    except StrategyRegistrationError:
        strategy = None
    if strategy is not None:
        name = getattr(strategy, "name", context.key)
        title = getattr(strategy, "title", None)
        status = {"active": bool(strategy.active), "enabled": bool(strategy.enabled)}
        selection = getattr(strategy, "scanner_selection", None)
        if isinstance(selection, Mapping):
            metadata.setdefault("selection", dict(selection))
        elif hasattr(selection, "serialize") and callable(selection.serialize):
            try:
                metadata.setdefault("selection", selection.serialize())
            except Exception:  # pragma: no cover - defensive metadata copy
                pass
    else:
        status = {"active": False, "enabled": False}
    payload = {
        "key": str(context.key),
        "strategy_id": strategy_id,
        "parent_key": None if context.parent_key is None else str(context.parent_key),
        "parent_id": parent_id,
        "symbol": context.symbol,
        "name": name,
        "title": title,
        "metadata": metadata,
        "metrics_owner_id": metrics_owner_id,
        "status": status,
    }
    return ScannerChildStatusPayload.model_validate(payload)


def _build_children_response(
    *,
    manager: StrategyManager,
    hierarchy: StrategyHierarchy,
    performance: StrategyPerformanceService | None,
    record: StrategyRecord,
    strategy: BaseStrategy | None,
) -> ScannerChildrenResponse:
    parent_key, contexts = _resolve_children_for_parent(hierarchy, record, strategy)
    children = [
        _serialize_child_context(context, manager)
        for context in contexts
    ]
    parent_payload = _build_parent_payload(record, strategy, parent_key, hierarchy)
    refreshed_at = _current_time_iso(performance)
    return ScannerChildrenResponse(
        strategy_id=record.id,
        name=record.name,
        parent=parent_payload or None,
        refreshed_at=refreshed_at,
        children=children,
        total=len(children),
    )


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
    cache_key: tuple[int, str] | None = None,
) -> list[dict[str, Any]]:
    if cache_key is not None and strategy is None:
        cached = _PARAMETER_DEFINITION_CACHE.get(cache_key)
        if cached is not None:
            return [dict(entry) for entry in cached]

    if strategy is not None:
        return _normalise_parameter_definitions(strategy.describe_parameters())

    entries: Iterable[Mapping[str, Any]] | None = None
    template: BaseStrategy | None = None
    if registry is not None:
        try:
            template = registry.create_instance(config.model_copy())
        except StrategyRegistrationError:
            template = None
        except StrategyError:
            LOGGER.warning(
                "Failed to instantiate strategy '%s' for parameter definitions",
                config.strategy_type,
                exc_info=True,
            )
            template = None
    if template is not None:
        entries = list(template.describe_parameters())
        if config.parameters:
            existing = {
                str(entry.get("name"))
                for entry in entries
                if isinstance(entry, Mapping) and "name" in entry
            }
            extras: list[dict[str, Any]] = []
            for name, value in config.parameters.items():
                if name in existing:
                    continue
                extras.append({"name": name, "value": value})
            if extras:
                entries.extend(extras)
    elif config.parameters:
        entries = (
            {"name": name, "value": value} for name, value in config.parameters.items()
        )
    resolved = _normalise_parameter_definitions(entries)
    if cache_key is not None and strategy is None:
        _PARAMETER_DEFINITION_CACHE[cache_key] = [dict(entry) for entry in resolved]
    return resolved


_SCANNER_PROFILE_IGNORED_KEYS = {
    "instrument",
    "instrument_type",
    "instrumentType",
    "sec_type",
    "secType",
    "location_code",
    "locationCode",
    "scan_code",
    "scanCode",
    "number_of_rows",
    "numberOfRows",
    "filters",
}


def _normalise_scanner_filter_definitions(
    entries: Iterable[Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    normalised: dict[str, dict[str, Any]] = {}
    if entries is None:
        return normalised
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        name = raw.get("name")
        if not name:
            continue
        key = str(name)
        metadata = {str(k): v for k, v in raw.items() if k != "name"}
        normalised[key] = metadata
    return normalised


def _filters_from_spec(spec: Any) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    if spec is None:
        return filters
    if isinstance(spec, Mapping):
        mapping_filters = spec.get("filters")
        if isinstance(mapping_filters, Mapping):
            for key, value in mapping_filters.items():
                filters[str(key)] = value
        for key, value in spec.items():
            if key in _SCANNER_PROFILE_IGNORED_KEYS:
                continue
            if not isinstance(key, str):
                continue
            filters.setdefault(str(key), value)
        return filters

    spec_filters = getattr(spec, "filters", None)
    if isinstance(spec_filters, Mapping):
        for key, value in spec_filters.items():
            filters[str(key)] = value
    to_payload = getattr(spec, "to_ib_payload", None)
    if callable(to_payload):
        try:
            payload = to_payload()
        except Exception:  # pragma: no cover - defensive
            payload = None
        if isinstance(payload, Mapping):
            for key, value in payload.items():
                if not isinstance(key, str) or key in _SCANNER_PROFILE_IGNORED_KEYS:
                    continue
                filters.setdefault(key, value)
    return filters


def _filters_from_profile(profile: Mapping[str, Any] | None) -> dict[str, Any]:
    if profile is None:
        return {}
    filters: dict[str, Any] = {}
    mapping = dict(profile)
    nested = mapping.get("filters")
    if isinstance(nested, Mapping):
        for key, value in nested.items():
            filters[str(key)] = value
    for key, value in mapping.items():
        if not isinstance(key, str) or key in _SCANNER_PROFILE_IGNORED_KEYS:
            continue
        filters.setdefault(str(key), value)
    return filters


def _extract_scanner_filter_values(
    strategy: BaseStrategy | None, config: StrategyConfigModel
) -> dict[str, Any]:
    if strategy is not None:
        runtime_filters = getattr(strategy, "scanner_tag_filters", None)
        if isinstance(runtime_filters, Mapping):
            resolved = {str(key): value for key, value in runtime_filters.items()}
            if resolved:
                return resolved
        values = _filters_from_spec(getattr(strategy, "scanner_spec", None))
        if values:
            return values
    if isinstance(config.scanner_tag_filters, Mapping):
        tag_filters = {str(key): value for key, value in config.scanner_tag_filters.items()}
        if tag_filters:
            return tag_filters
    values = _filters_from_profile(config.scanner_profile)
    if values:
        return values
    return {}


def _manual_scan_metadata(
    strategy: BaseStrategy | None, config: StrategyConfigModel | None
) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    filters_map: dict[str, Any] = {}
    if strategy is not None:
        runtime_filters = getattr(strategy, "scanner_tag_filters", None)
        if isinstance(runtime_filters, Mapping):
            filters_map.update({str(key): value for key, value in runtime_filters.items()})
        else:
            filters_map.update(_filters_from_spec(getattr(strategy, "scanner_spec", None)))
    if not filters_map and config is not None:
        if isinstance(config.scanner_tag_filters, Mapping):
            filters_map.update({str(key): value for key, value in config.scanner_tag_filters.items()})
        elif config.scanner_profile:
            filters_map.update(_filters_from_profile(config.scanner_profile))
    if filters_map:
        metadata["filters"] = [
            {"name": name, "value": filters_map[name]} for name in sorted(filters_map)
        ]
    selection_limit: int | None = None
    if strategy is not None:
        raw_limit = getattr(strategy, "selection_limit", None)
        try:
            if raw_limit is not None:
                selection_limit = int(raw_limit)
        except (TypeError, ValueError):
            selection_limit = None
    if selection_limit is None and config is not None:
        selection_limit = config.selection_limit
    if selection_limit is not None:
        metadata["selection_limit"] = int(selection_limit)
    return metadata


def _resolve_scanner_filter_definitions(
    *,
    strategy: BaseStrategy | None,
    config: StrategyConfigModel,
    registry: StrategyRegistry | None,
    cache_key: tuple[int, str] | None = None,
) -> dict[str, dict[str, Any]]:
    if cache_key is not None and strategy is None:
        cached = _SCANNER_DEFINITION_CACHE.get(cache_key)
        if cached is not None:
            return {key: dict(value) for key, value in cached.items()}

    if strategy is not None:
        definitions = _normalise_scanner_filter_definitions(
            strategy.describe_scanner_filters()
        )
    else:
        entries: Iterable[Mapping[str, Any]] | None = None
        template: BaseStrategy | None = None
        if registry is not None:
            try:
                template = registry.create_instance(config.model_copy())
            except StrategyRegistrationError:
                template = None
            except StrategyError:
                LOGGER.warning(
                    "Failed to instantiate strategy '%s' for scanner filters",
                    config.strategy_type,
                    exc_info=True,
                )
                template = None
        if template is not None:
            entries = template.describe_scanner_filters()
        elif config.scanner_filter_definitions:
            entries = (
                {
                    "name": name,
                    **(dict(meta) if isinstance(meta, Mapping) else {}),
                }
                for name, meta in config.scanner_filter_definitions.items()
            )
        definitions = _normalise_scanner_filter_definitions(entries)

    values = _extract_scanner_filter_values(strategy, config)
    if values:
        for name, value in values.items():
            definitions.setdefault(name, {})["value"] = value
    if cache_key is not None and strategy is None:
        _SCANNER_DEFINITION_CACHE[cache_key] = {key: dict(value) for key, value in definitions.items()}
    return definitions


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
    strategy_identifier = _coerce_optional_int(settings.strategy_ref_id)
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
    scanner_profile = _snapshot_scanner_profile(strategy)
    scanner_schedule = _snapshot_scanner_schedule(strategy)
    scanner_filter_definitions = _snapshot_scanner_filter_definitions(strategy)
    child_strategy_type = _snapshot_child_strategy_type(strategy)
    child_parameters = _snapshot_child_parameters(strategy)
    max_children = _snapshot_child_limit(strategy, "max_children")
    selection_limit = _snapshot_child_limit(strategy, "selection_limit")
    return StrategyConfigModel(
        strategy_type=strategy_type,
        title=title,
        description=description,
        enabled=strategy.enabled,
        parameters=_snapshot_parameters(strategy),
        schedule=_snapshot_schedule(strategy),
        scanner_profile=scanner_profile,
        scanner_schedule=scanner_schedule,
        scanner_filter_definitions=scanner_filter_definitions,
        child_strategy_type=child_strategy_type,
        child_parameters=child_parameters,
        max_children=max_children,
        selection_limit=selection_limit,
        strategy_origin=origin,
        primary_symbol=symbol_value,
        data_source=data_source,
    )


def _current_time_iso(service: StrategyPerformanceService | None = None) -> str:
    dt = None
    try:
        if service is not None:
            dt = service.current_time()
    except Exception:
        dt = None
    return _isoformat(dt) or datetime.now(timezone.utc).isoformat()

def _get_manager(request: Request) -> StrategyManager:
    manager = getattr(request.app.state, "strategy_manager", None)
    if manager is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy manager unavailable")
    return manager


def _get_child_controller(
    request: Request, *, required: bool = False
) -> ChildStrategyController | Any | None:
    controller = getattr(request.app.state, "child_strategy_controller", None)
    if controller is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Child strategy controller unavailable",
        )
    return controller


def _get_hierarchy(
    request: Request, *, required: bool = False
) -> StrategyHierarchy | None:
    hierarchy = getattr(request.app.state, "strategy_hierarchy", None)
    if hierarchy is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Strategy hierarchy unavailable",
        )
    return hierarchy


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
        global _REGISTRY_REFRESHED_AT
        now = time.monotonic()
        if (
            _REGISTRY_REFRESHED_AT is None
            or (now - _REGISTRY_REFRESHED_AT) >= _REGISTRY_REFRESH_INTERVAL_SECONDS
        ):
            resources.refresh_templates()
            _REGISTRY_REFRESHED_AT = now
        return resources.registry
    return _get_registry(request)


def _get_runner(request: Request) -> StrategyRunner:
    runner = getattr(request.app.state, "strategy_runner", None)
    if runner is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy runner unavailable")
    return runner


def _get_performance(
    request: Request, *, required: bool = True
) -> StrategyPerformanceService | None:
    service = getattr(request.app.state, "strategy_performance", None)
    if service is None and required:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "Performance service unavailable"
        )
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
    return await repository.get_record(strategy_id)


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
    files: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*.py")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        if any(part.startswith(".") for part in path.parts):
            continue
        relative = path.relative_to(root)
        module = _module_name_from_relative(relative, package)
        metadata = _resolve_strategy_file_metadata(module, relative, package)
        files.append(
            {
                "path": relative.as_posix(),
                "name": relative.stem,
                "module": module,
                "metadata": metadata,
            }
        )
    return files


def _load_strategy_file_metadata(
    request: Request, file_path: str | None
) -> dict[str, Any] | None:
    if not file_path:
        return None

    normalised_path = _normalise_file_path(file_path)
    if not normalised_path:
        return None

    try:
        settings = _get_settings(request)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR:
            return None
        raise
    root = _resolve_strategy_root(settings)
    package = getattr(settings, "strategy_package", "src.strategies")

    def _attempt_resolve(relative: Path | None) -> dict[str, Any] | None:
        if relative is None:
            return None
        if relative.suffix != ".py":
            return None
        module = _module_name_from_relative(relative, package)
        return _resolve_strategy_file_metadata(module, relative, package)

    def _ensure_relative(path_candidate: Path) -> Path | None:
        try:
            if path_candidate.is_absolute():
                if not path_candidate.exists() or not path_candidate.is_file():
                    return None
                return path_candidate.relative_to(root)

            candidate = (root / path_candidate).resolve()
            if not candidate.exists() or not candidate.is_file():
                return None
            return candidate.relative_to(root)
        except (OSError, ValueError):
            return None

    attempted: set[Path] = set()
    path_obj = Path(normalised_path)
    package_prefix = package.replace(".", "/").strip("/")

    candidate_strings = [normalised_path]
    if path_obj.is_absolute():
        candidate_strings.append(path_obj.as_posix())
    if package_prefix and normalised_path.startswith(package_prefix + "/"):
        candidate_strings.append(normalised_path[len(package_prefix) + 1 :])
    candidate_strings.append(path_obj.name)

    for candidate_text in candidate_strings:
        candidate_text = candidate_text.strip()
        if not candidate_text:
            continue
        relative = _ensure_relative(Path(candidate_text))
        if relative is None or relative in attempted:
            continue
        attempted.add(relative)
        metadata = _attempt_resolve(relative)
        if metadata is not None:
            return metadata

    suffix = path_obj.name
    if not suffix:
        return None

    for file_entry in sorted(root.rglob("*.py")):
        if not file_entry.is_file():
            continue
        if "__pycache__" in file_entry.parts:
            continue
        relative = file_entry.relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if not relative.as_posix().endswith(suffix):
            continue
        if relative in attempted:
            continue
        attempted.add(relative)
        metadata = _attempt_resolve(relative)
        if metadata is not None:
            return metadata

    return None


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
    return StrategyScheduleModel(
        skip_weekends=schedule.skip_weekends,
        windows=windows,
        timezone=schedule.timezone,
        timezone_notice=(
            "Schedule timezone defaulted to %s; please verify configured windows."
            % schedule.timezone
            if schedule.was_timezone_inferred()
            else None
        ),
    )


def _snapshot_scanner_profile(strategy: BaseStrategy) -> dict[str, Any] | None:
    if not hasattr(strategy, "scanner_spec"):
        return None
    return _as_serializable_mapping(getattr(strategy, "scanner_spec", None))


def _snapshot_scanner_schedule(strategy: BaseStrategy) -> dict[str, Any] | None:
    if not hasattr(strategy, "scanner_spec"):
        return None
    return _as_serializable_mapping(getattr(strategy, "schedule", None))


def _snapshot_scanner_filter_definitions(
    strategy: BaseStrategy,
) -> dict[str, dict[str, Any]] | None:
    describe = getattr(strategy, "describe_scanner_filters", None)
    if not callable(describe):
        return None
    entries = describe()
    definitions = _normalise_scanner_filter_definitions(entries)
    return definitions or None


def _snapshot_child_strategy_type(strategy: BaseStrategy) -> str | None:
    if not hasattr(strategy, "child_strategy_type"):
        return None
    value = getattr(strategy, "child_strategy_type", None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _snapshot_child_parameters(strategy: BaseStrategy) -> dict[str, Any]:
    if not hasattr(strategy, "child_parameters"):
        return {}
    value = getattr(strategy, "child_parameters", None)
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _snapshot_child_limit(strategy: BaseStrategy, attribute: str) -> int | None:
    if not hasattr(strategy, attribute):
        return None
    value = getattr(strategy, attribute, None)
    if value is None:
        return None
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        return None
    return coerced


def _describe_runtime_strategy(
    strategy: BaseStrategy | None, name: str, identifier: int | None
) -> dict[str, Any] | None:
    if strategy is None:
        return None
    payload = dict(strategy.describe())
    payload.setdefault("name", name)
    if identifier is not None:
        payload["id"] = identifier
    try:
        is_flag_missing = "is_kline_strategy" not in payload or payload.get("is_kline_strategy") is None
        mode_missing = "data_feed_mode" not in payload or payload.get("data_feed_mode") is None
        if is_flag_missing or mode_missing:
            streams = _resolve_strategy_streams(strategy)
            if "bar" in streams:
                if mode_missing:
                    payload.setdefault("data_feed_mode", "kline")
                if is_flag_missing:
                    payload.setdefault("is_kline_strategy", True)
            elif "dom" in streams and "bar" not in streams:
                if mode_missing:
                    payload.setdefault("data_feed_mode", "dom")
                if is_flag_missing:
                    payload.setdefault("is_kline_strategy", False)
    except Exception:
        pass
    return payload


async def _persist_registered_strategy(
    manager: StrategyManager,
    runner: StrategyRunner,
    scheduler: StrategyMetricsScheduler,
    repository: StrategyRepository | None,
    resources: StrategyServiceResources | None,
    strategy: BaseStrategy,
    config: StrategyConfigModel,
    *,
    auto_start: bool,
    ignore_schedule: bool,
) -> dict[str, Any]:
    logger = logging.getLogger("strategy.manager")
    runtime_name = strategy.name
    persisted_config = config.model_copy(
        update={
            "parameters": _snapshot_parameters(strategy),
            "schedule": _snapshot_schedule(strategy),
            "scanner_filter_definitions": _snapshot_scanner_filter_definitions(strategy),
            "enabled": strategy.enabled,
            "title": runtime_name,
        }
    )

    runner.register_config(runtime_name, persisted_config.model_dump())

    record: StrategyRecord | None = None
    record_id: int | None = None
    if repository is not None:
        record = await repository.save(persisted_config)
        if record is not None:
            persisted_config = record.to_config()
            runtime_name = record.title
            record_id = record.id

    if resources is not None:
        resources.record_strategy_identity(
            runtime_name,
            persisted_config.id,
            config=persisted_config,
        )

    warnings: list[dict[str, str]] = []
    auto_start_failed = False
    if auto_start:
        try:
            await runner.start_strategy(runtime_name, ignore_schedule=ignore_schedule)
            await scheduler.start_realtime_metrics(
                record_id if record_id is not None else runtime_name
            )
        except StrategyError as exc:
            auto_start_failed = True
            logger.info("Deferred auto-start for '%s': %s", runtime_name, exc)
            moment = getattr(manager, "_clock", datetime.now)()
            schedule = strategy.runtime_config.schedule
            code = "auto_start_failed"
            message = str(exc)
            if (
                not ignore_schedule
                and schedule.skip_weekends
                and moment.weekday() >= 5
            ):
                code = "auto_start_weekend_blocked"
                message = "周末不能执行策略"
            elif not ignore_schedule and "outside configured schedule" in message:
                code = "auto_start_outside_schedule"
                message = "当前不在策略允许的运行时间内，策略稍后会自动启动"
            warnings.append({"code": code, "message": message})

    runtime_strategy = manager.get(runtime_name)
    payload = _describe_runtime_strategy(runtime_strategy, runtime_name, record_id)
    if payload is None:
        fallback: dict[str, Any] = {"name": runtime_name}
        if record_id is not None:
            fallback["id"] = record_id
        payload = fallback

    response: dict[str, Any] = {"strategy": payload}
    if auto_start_failed and warnings:
        response["warnings"] = warnings
    return response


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

    registry = _resolve_registry(request)
    records = await repository.list()
    if not records:
        return {"strategies": []}

    records_by_name: dict[str, StrategyRecord] = {
        record.name: record for record in records if record.name
    }
    records_by_id: dict[int, StrategyRecord] = {record.id: record for record in records}

    descriptions = manager.list_descriptions()
    strategies: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for description in descriptions:
        name = description.get("name")
        if not isinstance(name, str) or not name:
            continue

        record = records_by_name.get(name)
        if record is None:
            identifier = description.get("id")
            if isinstance(identifier, int):
                record = records_by_id.get(identifier)
            if record is None:
                record = await _get_persisted_record(repository, name)
        if record is None:
            try:
                LOGGER.warning(
                    "strategy.service.list.persisted_record_missing name=%s", name
                )
            except Exception:
                pass
            payload = dict(description)
            strategies.append(payload)
            continue

        payload = _serialize_strategy_record(record, registry)
        payload.update(description)
        try:
            strategy = manager.get(name)
            is_flag_missing = "is_kline_strategy" not in payload or payload.get("is_kline_strategy") is None
            mode_missing = "data_feed_mode" not in payload or payload.get("data_feed_mode") is None
            if is_flag_missing or mode_missing:
                streams = _resolve_strategy_streams(strategy)
                if "bar" in streams:
                    if mode_missing:
                        payload.setdefault("data_feed_mode", "kline")
                    if is_flag_missing:
                        payload.setdefault("is_kline_strategy", True)
                elif "dom" in streams and "bar" not in streams:
                    if mode_missing:
                        payload.setdefault("data_feed_mode", "dom")
                    if is_flag_missing:
                        payload.setdefault("is_kline_strategy", False)
        except StrategyRegistrationError:
            pass
        strategies.append(payload)
        seen_ids.add(record.id)

    for record in records:
        if record.id in seen_ids:
            continue
        strategies.append(_serialize_strategy_record(record, registry))

    return {"strategies": strategies}


@router.get("/{strategy_id:int}", summary="Fetch complete strategy detail")
async def get_strategy_detail(strategy_id: int, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    performance = _get_performance(request)
    risk_repository = _get_risk_repository(request)
    registry = _resolve_registry(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    strategy: BaseStrategy | None
    try:
        strategy = manager.get(runtime_name)
    except StrategyRegistrationError:
        strategy = None

    config_model = record.to_config()
    config_payload = _serialize_strategy_record(record, registry)
    cache_key = (
        record.id,
        record.updated_at.isoformat() if record.updated_at is not None else "unknown",
    )

    parameter_definitions = _resolve_parameter_definitions(
        strategy=strategy,
        config=config_model,
        registry=registry,
        cache_key=cache_key,
    )
    config_payload["parameter_definitions"] = parameter_definitions

    scanner_filter_definitions = _resolve_scanner_filter_definitions(
        strategy=strategy,
        config=config_model,
        registry=registry,
        cache_key=cache_key,
    )
    config_payload["scanner_filter_definitions"] = scanner_filter_definitions

    runtime_snapshot = await _await_with_timeout(
        "runtime_snapshot",
        performance.get_runtime_snapshot(record.id),
        _RUNTIME_FETCH_TIMEOUT_SECONDS,
    )
    runtime_payload: dict[str, Any] = dict(runtime_snapshot or {})
    if "summary" not in runtime_payload:
        realtime = await _await_with_timeout(
            "realtime_metrics",
            performance.get_realtime_metrics(record.id),
            _RUNTIME_FETCH_TIMEOUT_SECONDS,
        )
        if realtime is not None:
            runtime_payload["summary"] = dict(realtime)
    if "refreshed_at" not in runtime_payload:
        runtime_payload["refreshed_at"] = _current_time_iso(performance)
    runtime_payload.setdefault("id", record.id)
    runtime_payload.setdefault("name", runtime_name)

    risk_settings = None
    if risk_repository is not None and record is not None:
        risk_settings = await _await_with_timeout(
            "risk_settings",
            risk_repository.get(record.id),
            _RUNTIME_FETCH_TIMEOUT_SECONDS,
        )

    runtime_status = {
        "active": strategy.active if strategy is not None else False,
        "enabled": strategy.enabled if strategy is not None else config_model.enabled,
    }

    runtime_detail = {
        "id": record.id,
        "name": runtime_name,
        "status": runtime_status,
        "snapshot": runtime_payload,
        "trigger_count": config_model.trigger_count,
        "last_triggered_at": _isoformat(config_model.last_triggered_at),
    }
    scanner_snapshot = runtime_payload.get("scanner")
    if isinstance(scanner_snapshot, Mapping):
        runtime_detail["scanner"] = dict(scanner_snapshot)

    return {
        "strategy": _describe_runtime_strategy(strategy, runtime_name, record.id),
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

    config = payload.to_config()
    if (not config.description or not str(config.description).strip()) and config.file_path:
        metadata = _load_strategy_file_metadata(request, config.file_path)
        description = None
        if isinstance(metadata, Mapping):
            description = metadata.get("description")
        if isinstance(description, str):
            description_text = description.strip()
            if description_text:
                config.description = description_text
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
        resources,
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
    resources = _get_resources(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    try:
        manager.get(runtime_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    config = payload.to_config()
    if (not config.description or not str(config.description).strip()) and config.file_path:
        metadata = _load_strategy_file_metadata(request, config.file_path)
        description = None
        if isinstance(metadata, Mapping):
            description = metadata.get("description")
        if isinstance(description, str):
            description_text = description.strip()
            if description_text:
                config.description = description_text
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
    if target_name != runtime_name:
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
        await runner.stop_strategy(runtime_name)
    except StrategyRegistrationError:
        pass

    try:
        await scheduler.stop_realtime_metrics(record.id)
    except StrategyRegistrationError:
        pass

    manager.unregister(runtime_name)
    runner.unregister_config(runtime_name)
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
        resources,
        strategy,
        config,
        auto_start=payload.auto_start,
        ignore_schedule=payload.ignore_schedule,
    )


@router.post("/{strategy_id:int}/start", summary="Start a registered strategy")
async def start_strategy(
    strategy_id: int, request: Request, ignore_schedule: bool = False
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    resources = _get_resources(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    original_config = record.to_config().model_copy(deep=True)
    try:
        manager.get(runtime_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    manager.enable(runtime_name)

    config_model = record.to_config()
    config_model.enabled = True
    saved_record = None
    if repository is not None:
        saved_record = await repository.save(config_model)
    if saved_record is not None:
        record = saved_record
        config_model = record.to_config()

    runner = _get_runner(request)
    runner.register_config(runtime_name, config_model.model_dump())
    if resources is not None:
        resources.record_strategy_identity(
            runtime_name,
            config_model.id,
            config=config_model,
        )

    strategy = manager.get(runtime_name)
    try:
        await runner.start_strategy(runtime_name, ignore_schedule=ignore_schedule)
    except StrategyError as exc:
        detail = str(exc)
        if not ignore_schedule:
            schedule = getattr(strategy.runtime_config, "schedule", None)
            moment = getattr(manager, "_clock", datetime.now)()
            skip_weekends = bool(getattr(schedule, "skip_weekends", False))
            if skip_weekends and moment.weekday() >= 5:
                detail = "周末不能执行策略"
            elif "outside configured schedule" in detail:
                detail = "当前不在策略允许的运行时间内，请稍后再试"
        if not original_config.enabled:
            manager.disable(runtime_name)

        restored_config = original_config
        if repository is not None:
            restored_record = await repository.save(original_config)
            if restored_record is not None:
                record = restored_record
                restored_config = record.to_config()

        runner.register_config(runtime_name, restored_config.model_dump())
        if resources is not None:
            resources.record_strategy_identity(
                runtime_name,
                restored_config.id,
                config=restored_config,
            )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=detail) from exc

    strategy = manager.get(runtime_name)
    payload = _describe_runtime_strategy(strategy, runtime_name, record.id)
    if payload is None:
        payload = {"name": runtime_name, "id": record.id, "enabled": True, "active": strategy.active}

    return {
        "message": f"Strategy '{runtime_name}' started successfully",
        "strategy": payload,
    }


@router.post("/{strategy_id:int}/stop", summary="Stop a running strategy")
async def stop_strategy(strategy_id: int, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    resources = _get_resources(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    try:
        strategy = manager.get(runtime_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    runner = _get_runner(request)
    await runner.stop_strategy(runtime_name)

    manager.disable(runtime_name)

    controller = _get_child_controller(request)
    if controller is not None:
        try:
            result = controller.sync_children(strategy, [])
            if inspect.isawaitable(result):
                await result
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to synchronise child strategies for '%s'", runtime_name)

    config_model = record.to_config()
    config_model.enabled = False
    saved_record = None
    if repository is not None:
        saved_record = await repository.save(config_model)
    if saved_record is not None:
        record = saved_record
        config_model = record.to_config()

    runner.register_config(runtime_name, config_model.model_dump())
    if resources is not None:
        resources.record_strategy_identity(
            runtime_name,
            config_model.id,
            config=config_model,
        )

    strategy = manager.get(runtime_name)
    payload = _describe_runtime_strategy(strategy, runtime_name, record.id)
    if payload is None:
        payload = {
            "name": runtime_name,
            "id": record.id,
            "enabled": False,
            "active": strategy.active,
        }

    return {
        "message": f"Strategy '{runtime_name}' stopped successfully",
        "strategy": payload,
    }


@router.post(
    "/{strategy_id:int}/subscription/resync",
    summary="Trigger a strategy market data subscription refresh",
)
async def resync_strategy_subscription(
    strategy_id: int, request: Request
) -> dict[str, Any]:
    repository = _get_repository(request)
    resources = _get_resources(request)

    record = await _require_strategy_record(repository, strategy_id)

    if resources is None or resources.subscription_coordinator is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Subscription coordinator is unavailable",
        )

    coordinator = resources.subscription_coordinator

    try:
        refreshed = await coordinator.refresh_subscription(record.name)
    except Exception as exc:
        message = (
            f"Failed to trigger subscription refresh for '{record.name}': {exc}"
        )
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={
                "strategy_id": record.id,
                "strategy": record.name,
                "refreshed": False,
                "message": message,
            },
        )

    if not refreshed:
        # Attempt to re-ensure the subscription if the strategy is active.
        # This handles cases where the initial subscription failed or was lost.
        re_ensured = False
        ensure_error: str | None = None
        try:
            manager = resources.manager
            strategy = manager.get(record.name)
            if strategy.active:
                demand = resources.derive_subscription_target(strategy)
                # Access private metadata builder to maintain consistency with attach_market_data_handlers
                metadata = resources._strategy_metadata_payload(record.name)  # type: ignore[attr-defined]
                outcome = await coordinator.ensure(record.name, demand, metadata=metadata)
                if outcome.success:
                    re_ensured = True
                else:
                    ensure_error = outcome.message
        except Exception as exc:
            ensure_error = str(exc)

        if re_ensured:
            return {
                "strategy_id": record.id,
                "strategy": record.name,
                "refreshed": True,
                "message": "Subscription re-ensured successfully",
            }

        message = "Subscription coordinator declined refresh request"
        if ensure_error:
            message = f"{message} (Ensure failed: {ensure_error})"

        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "strategy_id": record.id,
                "strategy": record.name,
                "refreshed": False,
                "message": message,
            },
        )

    return {
        "strategy_id": record.id,
        "strategy": record.name,
        "refreshed": True,
        "message": "Subscription refresh triggered",
    }


@router.delete("/{strategy_id:int}", summary="Delete a strategy")
async def delete_strategy(strategy_id: int, request: Request) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name

    # Stop the strategy if it's running
    try:
        manager.get(runtime_name)
        runner = _get_runner(request)
        await runner.stop_strategy(runtime_name)
    except StrategyRegistrationError:
        # Strategy not running, continue with deletion
        pass

    # Remove from manager
    with suppress(StrategyRegistrationError):
        manager.unregister(runtime_name)

    # Delete risk settings and strategy from database
    if repository:
        risk_repository = _get_risk_repository(request)
        if risk_repository is not None:
            await risk_repository.delete(strategy_id)
        await repository.delete(strategy_id)

    return {"message": f"Strategy '{runtime_name}' deleted successfully"}


@router.post("/{strategy_id:int}/parameters", summary="Update strategy parameters")
async def update_parameters(
    strategy_id: int, request: Request, payload: ParameterUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    try:
        manager.get(runtime_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    params = dict(payload.parameters or {})
    exit_keys = {
        "mode",
        "risk_amount",
        "rr_ratio",
        "atr_length",
        "atr_multiplier",
        "trailing_multiplier",
    }
    exit_aliases = {
        "exit_mode": "mode",
        "exit_type": "mode",
        "exit_strategy": "mode",
        "strategy_exit": "mode",
        "exit_method": "mode",
    }
    exit_updates: dict[str, Any] = {}
    for k, v in list(params.items()):
        if k in exit_keys:
            exit_updates[k] = v
            params.pop(k, None)
        elif k in exit_aliases:
            exit_updates[exit_aliases[k]] = v
            params.pop(k, None)

    try:
        strategy = manager.get(runtime_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    try:
        definitions = strategy.get_parameter_definitions()
    except Exception:
        definitions = {}
    if "interval" in definitions:
        for alt_key in ("bar_interval", "timeframe", "bar_timeframe"):
            if alt_key in params and "interval" not in params:
                params["interval"] = params.pop(alt_key)

    try:
        applied = manager.apply_parameters(runtime_name, params)
    except StrategyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    current: list[dict[str, Any]] = []

    if exit_updates:
        strategy = manager.get(runtime_name)
        try:
            strategy.configure_exit(exit_updates)
        except StrategyError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Persist parameter updates to database
    if repository:
        config = record.to_config()
        # Update the parameters in the config
        if config.parameters is None:
            config.parameters = {}
        config.parameters.update(applied)
        if exit_updates:
            try:
                current = strategy.describe_exit_config()
            except Exception:
                current = []
            mapping: dict[str, object] = {}
            for item in current:
                name = item.get("name")
                if isinstance(name, str):
                    mapping[name] = item.get("value")
            config.parameters["exit_config"] = mapping
        # Save the updated config to database
        await repository.save(config)
        resources = _get_resources(request)
        if resources is not None:
            try:
                resources.record_strategy_identity(runtime_name, config.id, config=config)
            except Exception:
                LOGGER.debug("Failed to refresh strategy identity after parameter update", exc_info=True)

    response_parameters: dict[str, Any] = dict(applied)
    if exit_updates:
        try:
            strategy = manager.get(runtime_name)
            current = strategy.describe_exit_config()
        except Exception:
            current = []
        mapping: dict[str, Any] = {}
        for item in current:
            name = item.get("name")
            if isinstance(name, str):
                value = item.get("value")
                response_parameters[name] = value
                mapping[name] = value
        # Ensure canonical 'mode' appears in response even if alias was submitted
        if "mode" not in response_parameters:
            for item in current:
                if item.get("name") == "mode":
                    response_parameters["mode"] = item.get("value")
                    break
        if mapping:
            response_parameters["exit_config"] = mapping

    return {
        "message": f"Parameters updated for strategy '{runtime_name}'",
        "parameters": response_parameters,
        "exit_config": current,
    }


@router.post("/{strategy_id:int}/schedule", summary="Update strategy schedule")
async def update_schedule(
    strategy_id: int, request: Request, payload: ScheduleUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    registry = _resolve_registry(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    try:
        strategy = manager.get(runtime_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    runtime_config = getattr(strategy, "runtime_config", None)
    if runtime_config is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Strategy runtime configuration is unavailable",
        )

    windows_update = None
    if payload.windows is not None:
        windows_update = [window.as_tuple() for window in payload.windows]
    runtime_config.update_schedule(
        windows=windows_update,
        skip_weekends=payload.skip_weekends,
        timezone=payload.timezone,
    )

    updated_schedule = _snapshot_schedule(strategy)
    if repository is not None:
        config = record.to_config()
        config.schedule = updated_schedule
        await repository.save(config)

    return {
        "message": f"Schedule updated for strategy '{runtime_name}'",
        # Keep the direct schedule snapshot for callers that consume it
        "schedule": _serialize_schedule_model(updated_schedule),
        # Include the full updated strategy record to satisfy server client expectations
        "strategy": _serialize_strategy_record(record, registry),
    }


@router.post("/{strategy_id:int}/summary", summary="Update strategy summary metadata")
async def update_strategy_summary(
    strategy_id: int, request: Request, payload: StrategySummaryUpdatePayload
) -> dict[str, Any]:
    repository = _get_repository(request)
    registry = _resolve_registry(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name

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

    summary_payload = {
        "primary_symbol": config.primary_symbol,
        "data_source": config.data_source,
        "trigger_count": config.trigger_count,
        "last_triggered_at": _isoformat(config.last_triggered_at),
        "strategy_origin": config.strategy_origin,
    }

    if repository:
        updated_record = await repository.save(config)
        resources = _get_resources(request)
        if resources is not None:
            try:
                resources.record_strategy_identity(runtime_name, updated_record.id, config=updated_record.to_config())
            except Exception:
                LOGGER.debug("Failed to refresh strategy identity after summary update", exc_info=True)
        return {
            "message": f"Summary updated for strategy '{runtime_name}'",
            "config": _serialize_strategy_config(updated_record.to_config(), registry),
            "summary": summary_payload,
        }
    else:
        resources = _get_resources(request)
        if resources is not None:
            try:
                resources.record_strategy_identity(runtime_name, config.id, config=config)
            except Exception:
                LOGGER.debug("Failed to refresh strategy identity after in-memory summary update", exc_info=True)
        return {
            "message": f"Summary metadata updated for strategy '{runtime_name}' (in-memory only)",
            "summary": summary_payload,
        }


@router.get(
    "/{strategy_id:int}/children",
    response_model=ScannerChildrenResponse,
    summary="List scanner child strategies",
)
async def get_scanner_children(strategy_id: int, request: Request) -> ScannerChildrenResponse:
    manager = _get_manager(request)
    repository = _get_repository(request)
    hierarchy = _get_hierarchy(request, required=True)
    performance = _get_performance(request, required=False)

    record = await _require_strategy_record(repository, strategy_id)
    try:
        strategy = manager.get(record.name)
    except StrategyRegistrationError:
        strategy = None

    return _build_children_response(
        manager=manager,
        hierarchy=hierarchy,
        performance=performance,
        record=record,
        strategy=strategy,
    )


@router.post(
    "/{strategy_id:int}/children",
    response_model=ScannerChildrenResponse,
    summary="Synchronise scanner child strategies",
)
async def sync_scanner_children(
    strategy_id: int,
    request: Request,
    payload: ScannerChildrenUpdatePayload,
) -> ScannerChildrenResponse:
    manager = _get_manager(request)
    repository = _get_repository(request)
    controller = _get_child_controller(request, required=True)
    hierarchy = _get_hierarchy(request, required=True)
    performance = _get_performance(request, required=False)

    record = await _require_strategy_record(repository, strategy_id)
    try:
        strategy = manager.get(record.name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if not hasattr(strategy, "scanner_spec"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Strategy does not expose scanner functionality",
        )

    handler = getattr(controller, "sync_children", None)
    if handler is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Child strategy controller does not support synchronisation",
        )

    selections: list[ScannerSelection] = []
    for selection_payload in payload.selections:
        try:
            selections.append(selection_payload.to_selection())
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    metadata = dict(payload.metadata or {})
    try:
        result = handler(strategy, selections, metadata=metadata)
    except TypeError:
        result = handler(strategy, selections)
    except Exception as exc:  # pragma: no cover - defensive bridge
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc
    if inspect.isawaitable(result):
        await result

    return _build_children_response(
        manager=manager,
        hierarchy=hierarchy,
        performance=performance,
        record=record,
        strategy=strategy,
    )


@router.get(
    "/{strategy_id:int}/scanner/summary",
    response_model=ScannerSummaryResponse,
    summary="Fetch latest scanner run summary",
)
async def get_scanner_summary(
    strategy_id: int, request: Request
) -> ScannerSummaryResponse:
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    snapshot = await performance.get_runtime_snapshot(record.id)
    current_time = performance.current_time()
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)

    scanner_state = None
    scanner_recent = False
    if isinstance(snapshot, Mapping):
        scanner_section = snapshot.get("scanner")
        if isinstance(scanner_section, Mapping):
            scanner_state = dict(scanner_section)
            scanner_recent = _is_scanner_snapshot_recent(scanner_section, current_time)

    needs_refresh = snapshot is None or not scanner_recent
    preserve_keys = ["scanner"] if scanner_state is not None else None
    if needs_refresh:
        snapshot = await performance.refresh_runtime_snapshot(
            record.id, preserve_keys=preserve_keys
        )
        scanner_state = None
        if isinstance(snapshot, Mapping):
            scanner_section = snapshot.get("scanner")
            if isinstance(scanner_section, Mapping):
                scanner_state = dict(scanner_section)

    refreshed_at = None
    if isinstance(snapshot, Mapping):
        refreshed_at = snapshot.get("refreshed_at")
    if not isinstance(refreshed_at, str):
        refreshed_at = _current_time_iso(performance)

    return ScannerSummaryResponse(
        strategy_id=record.id,
        name=record.name,
        refreshed_at=refreshed_at,
        scanner=scanner_state,
    )


@router.api_route(
    "/{strategy_id:int}/scanner/schedule",
    methods=["PATCH", "PUT"],
    summary="Update scanner execution schedule",
)
async def update_scanner_schedule(
    strategy_id: int, request: Request, payload: ScannerScheduleUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    registry = _resolve_registry(request)

    record = await _require_strategy_record(repository, strategy_id)
    try:
        strategy = manager.get(record.name)
    except StrategyRegistrationError:
        strategy = None

    base_schedule: dict[str, Any] = {}
    if record.scanner_schedule:
        base_schedule.update(record.scanner_schedule)
    elif strategy is not None:
        snapshot = _snapshot_scanner_schedule(strategy)
        if snapshot:
            base_schedule.update(snapshot)

    updates = payload.to_updates()
    normalised: dict[str, Any] = {}
    for key, value in updates.items():
        if value is None:
            normalised[key] = None
            continue
        if key == "weekdays":
            if not isinstance(value, (list, tuple)):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="weekdays must be provided as a list",
                )
            normalised[key] = list(value)
            continue
        if key in {"day_of_month", "offset_seconds"}:
            try:
                coerced = int(value)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"{key} must be an integer value",
                ) from exc
            normalised[key] = coerced
            continue
        if key in {"frequency", "time_of_day", "timezone"}:
            normalised[key] = str(value)
            continue
        normalised[key] = value

    merged = dict(base_schedule)
    for key, value in normalised.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value

    schedule_payload: dict[str, Any] | None = None
    schedule_model: ScannerScheduleConfig | None = None
    if merged:
        try:
            schedule_model = ScannerScheduleConfig.from_mapping(merged)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        schedule_payload = schedule_model.describe()

    if strategy is not None:
        try:
            setattr(strategy, "schedule", schedule_model)
        except Exception:  # pragma: no cover - defensive bridge
            LOGGER.debug(
                "Failed to apply updated scanner schedule to runtime strategy",
                exc_info=True,
            )
        try:
            setattr(strategy, "scanner_schedule", schedule_payload)
        except Exception:  # pragma: no cover - defensive bridge
            LOGGER.debug(
                "Failed to assign scanner_schedule on runtime strategy",
                exc_info=True,
            )

    config = record.to_config()
    config.scanner_schedule = schedule_payload

    updated_record = record
    if repository is not None:
        updated_record = await repository.save(config)

    response: dict[str, Any] = {
        "message": f"Scanner schedule updated for strategy '{updated_record.name}'",
        "scanner_schedule": schedule_payload,
    }
    if repository is not None:
        response["config"] = _serialize_strategy_config(
            updated_record.to_config(), registry
        )
    return response


@router.patch(
    "/{strategy_id:int}/scanner/template",
    summary="Update scanner child template configuration",
)
async def update_scanner_template(
    strategy_id: int, request: Request, payload: ScannerTemplateUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    registry = _resolve_registry(request)

    record = await _require_strategy_record(repository, strategy_id)
    try:
        strategy = manager.get(record.name)
    except StrategyRegistrationError:
        strategy = None

    config = record.to_config()

    if "child_strategy_type" in payload.model_fields_set:
        strategy_type_value = payload.child_strategy_type
        if strategy_type_value is None:
            config.child_strategy_type = None
        else:
            text = str(strategy_type_value).strip()
            config.child_strategy_type = text or None
        if strategy is not None:
            try:
                setattr(strategy, "child_strategy_type", config.child_strategy_type)
            except Exception:  # pragma: no cover - defensive bridge
                LOGGER.debug(
                    "Failed to update child_strategy_type on runtime strategy",
                    exc_info=True,
                )

    if "child_parameters" in payload.model_fields_set:
        params_value = payload.child_parameters
        if params_value is None:
            config.child_parameters = {}
        else:
            if not isinstance(params_value, Mapping):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="child_parameters must be provided as a mapping",
                )
            merged_params = dict(config.child_parameters or {})
            if not merged_params and strategy is not None:
                runtime_params = getattr(strategy, "child_parameters", None)
                if isinstance(runtime_params, Mapping):
                    merged_params.update(dict(runtime_params))
            merged_params.update(dict(params_value))
            config.child_parameters = merged_params
        if strategy is not None:
            try:
                setattr(
                    strategy,
                    "child_parameters",
                    dict(config.child_parameters or {}),
                )
            except Exception:  # pragma: no cover - defensive bridge
                LOGGER.debug(
                    "Failed to update child_parameters on runtime strategy",
                    exc_info=True,
                )

    max_children_provided = "max_children" in payload.model_fields_set
    selection_limit_provided = "selection_limit" in payload.model_fields_set
    selection_limit_changed = False

    if max_children_provided:
        max_children_value = payload.max_children
        if max_children_value is None:
            if config.max_children is not None:
                config.max_children = None
        else:
            try:
                numeric = int(max_children_value)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="max_children must be an integer",
                ) from exc
            if numeric < 1:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="max_children must be greater than zero",
                )
            if config.max_children != numeric:
                config.max_children = numeric
        if strategy is not None:
            try:
                setattr(strategy, "max_children", config.max_children)
            except Exception:  # pragma: no cover - defensive bridge
                LOGGER.debug(
                    "Failed to update max_children on runtime strategy",
                    exc_info=True,
                )

    if selection_limit_provided:
        selection_limit_value = payload.selection_limit
        if selection_limit_value is None:
            if config.selection_limit is not None:
                config.selection_limit = None
                selection_limit_changed = True
        else:
            try:
                numeric = int(selection_limit_value)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="selection_limit must be an integer",
                ) from exc
            if numeric < 1:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="selection_limit must be greater than zero",
                )
            if config.selection_limit != numeric:
                config.selection_limit = numeric
                selection_limit_changed = True

    if max_children_provided or not selection_limit_provided:
        if config.selection_limit != config.max_children:
            config.selection_limit = config.max_children
            selection_limit_changed = True

    if (
        config.selection_limit is not None
        and config.max_children is not None
        and config.selection_limit > config.max_children
    ):
        config.selection_limit = config.max_children
        selection_limit_changed = True

    if strategy is not None and selection_limit_changed:
        try:
            setattr(strategy, "selection_limit", config.selection_limit)
        except Exception:  # pragma: no cover - defensive bridge
            LOGGER.debug(
                "Failed to update selection_limit on runtime strategy",
                exc_info=True,
            )

    updated_record = record
    if repository is not None:
        updated_record = await repository.save(config)

    response: dict[str, Any] = {
        "message": f"Scanner template updated for strategy '{updated_record.name}'",
        "child_strategy_type": config.child_strategy_type,
        "child_parameters": dict(config.child_parameters or {}),
        "max_children": config.max_children,
        "selection_limit": config.selection_limit,
    }
    if repository is not None:
        response["config"] = _serialize_strategy_config(
            updated_record.to_config(), registry
        )
    return response


@router.api_route(
    "/{strategy_id:int}/scanner/profile",
    methods=["PATCH", "PUT"],
    summary="Update scanner subscription profile",
)
async def update_scanner_profile(
    strategy_id: int, request: Request, payload: ScannerProfileUpdatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    registry = _resolve_registry(request)

    record = await _require_strategy_record(repository, strategy_id)
    try:
        strategy = manager.get(record.name)
    except StrategyRegistrationError:
        strategy = None

    base_profile: dict[str, Any] = {}
    if record.scanner_profile:
        base_profile = dict(record.scanner_profile)
    else:
        spec_candidate = getattr(strategy, "scanner_spec", None)
        if isinstance(spec_candidate, ScannerSubscriptionSpec):
            base_profile = spec_candidate.to_ib_payload()
        elif isinstance(spec_candidate, Mapping):
            base_profile = dict(spec_candidate)
        elif hasattr(spec_candidate, "to_ib_payload") and callable(
            getattr(spec_candidate, "to_ib_payload")
        ):
            try:
                base_profile = dict(spec_candidate.to_ib_payload())
            except Exception:  # pragma: no cover - defensive profile extraction
                base_profile = {}

    base_tag_filters: dict[str, Any] = {}
    if record.scanner_tag_filters:
        base_tag_filters.update({str(key): value for key, value in record.scanner_tag_filters.items()})
    elif strategy is not None:
        runtime_tags = getattr(strategy, "scanner_tag_filters", None)
        if isinstance(runtime_tags, Mapping):
            for key, value in runtime_tags.items():
                base_tag_filters.setdefault(str(key), value)
    if base_tag_filters:
        filters = dict(base_profile.get("filters") or {})
        filters.update(base_tag_filters)
        base_profile["filters"] = filters

    updates = payload.model_dump(exclude_unset=True)
    extra_updates = getattr(payload, "model_extra", None) or {}
    for key, value in extra_updates.items():
        updates.setdefault(key, value)
    filters_update = updates.pop("filters", None)
    tag_filters_update = updates.pop("tag_filters", None)
    for key in list(updates.keys()):
        if updates[key] is None:
            updates.pop(key, None)
    base_profile.update(updates)
    if filters_update is not None:
        if not isinstance(filters_update, Mapping):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="filters must be provided as a mapping",
            )
        filters = dict(base_profile.get("filters") or {})
        filters.update(dict(filters_update))
        base_profile["filters"] = filters
        base_tag_filters.update({str(key): value for key, value in filters.items()})
    if tag_filters_update is not None:
        if not isinstance(tag_filters_update, Mapping):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="tag_filters must be provided as a mapping",
            )
        base_tag_filters.update({str(key): value for key, value in tag_filters_update.items()})
    if base_tag_filters:
        filters = dict(base_profile.get("filters") or {})
        filters.update(base_tag_filters)
        base_profile["filters"] = filters

    try:
        subscription = ScannerSubscriptionSpec.from_mapping(base_profile)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    profile_payload = subscription.to_ib_payload()
    filter_payload = {str(key): value for key, value in subscription.filters.items()}
    if filter_payload:
        profile_payload.setdefault("filters", dict(filter_payload))

    if strategy is not None:
        try:
            setattr(strategy, "scanner_spec", subscription)
        except Exception:  # pragma: no cover - defensive bridge
            LOGGER.debug(
                "Failed to apply updated scanner profile to runtime strategy",
                exc_info=True,
            )
        try:
            setattr(strategy, "scanner_tag_filters", dict(filter_payload))
        except Exception:  # pragma: no cover - defensive bridge
            LOGGER.debug(
                "Failed to update scanner_tag_filters on runtime strategy",
                exc_info=True,
            )

    updated_record = record
    if repository is not None:
        config = record.to_config()
        config.scanner_profile = profile_payload
        config.scanner_tag_filters = dict(filter_payload)
        updated_record = await repository.save(config)

    response: dict[str, Any] = {
        "message": f"Scanner profile updated for strategy '{record.name}'",
        "profile": profile_payload,
    }
    if filter_payload:
        response["tag_filters"] = dict(filter_payload)
    if repository is not None:
        response["config"] = _serialize_strategy_config(updated_record.to_config(), registry)
    return response


@router.get("/{strategy_id:int}/runtime", summary="Fetch strategy runtime snapshot")
async def get_strategy_runtime(
    strategy_id: int, request: Request, refresh: bool = False
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    performance = _get_performance(request, required=False)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name

    try:
        strategy = manager.get(runtime_name)
    except StrategyRegistrationError:
        strategy = None

    runtime_data = _describe_runtime_strategy(strategy, runtime_name, strategy_id)
    if runtime_data is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"Strategy '{runtime_name}' is not currently running",
        )

    runtime_snapshot: Mapping[str, Any] | None = None
    if refresh:
        if performance is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Performance service unavailable; cannot refresh runtime metrics",
            )
        try:
            runtime_snapshot = await performance.get_runtime_snapshot(record.id)
        except Exception:
            runtime_snapshot = None
        asyncio.create_task(performance.refresh_runtime_snapshot(record.id))
    elif performance is not None:
        try:
            runtime_snapshot = await performance.get_runtime_snapshot(record.id)
        except Exception:
            LOGGER.exception(
                "Failed to load cached runtime metrics snapshot for strategy '%s'",
                runtime_name,
            )

    if refresh and strategy is not None:
        config_model = record.to_config()
        run_scan_callable = getattr(strategy, "run_scan", None)
        scanner_spec = getattr(strategy, "scanner_spec", None)
        is_active = bool(getattr(strategy, "active", False))
        can_trigger_scan = (
            is_active
            and scanner_spec is not None
            and callable(run_scan_callable)
        )

        def _schedule_awaitable(awaitable: object, *, source: str) -> bool:
            if not inspect.isawaitable(awaitable):
                LOGGER.warning(
                    "Manual scanner refresh via %s for strategy '%s' returned a non-awaitable",
                    source,
                    runtime_name,
                )
                return False
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                LOGGER.warning(
                    "Unable to schedule manual scanner refresh for strategy '%s': event loop unavailable",
                    runtime_name,
                )
                return False

            async def _runner() -> None:
                try:
                    await awaitable  # type: ignore[func-returns-value]
                except Exception:
                    LOGGER.exception(
                        "Manual scanner refresh via %s failed for strategy '%s'",
                        source,
                        runtime_name,
                    )

            loop.create_task(_runner())
            return True

        manual_scan_dispatched = False
        manual_metadata = _manual_scan_metadata(strategy, config_model)
        if can_trigger_scan:
            scheduler = getattr(request.app.state, "scanner_scheduler", None)
            if scheduler is None:
                resources = _get_resources(request)
                if resources is not None:
                    scheduler = getattr(resources, "scanner_scheduler", None)
                    if scheduler is None:
                        shared_dependencies = getattr(resources, "shared_dependencies", {})
                        scheduler = shared_dependencies.get("scanner_scheduler")

            if scheduler is not None and hasattr(scheduler, "run_now"):
                def _apply_manual_metadata(target_id: str) -> None:
                    if not manual_metadata:
                        return
                    try:
                        setter = getattr(scheduler, "set_metadata", None)
                        if callable(setter):
                            setter(target_id, dict(manual_metadata))
                            return
                    except Exception:  # pragma: no cover - defensive bridge
                        LOGGER.debug(
                            "Failed to invoke set_metadata on scanner scheduler", exc_info=True
                        )
                    metadata_store = getattr(scheduler, "_metadata", None)
                    if isinstance(metadata_store, dict):
                        try:
                            metadata_store[target_id] = dict(manual_metadata)
                        except Exception:  # pragma: no cover - defensive bridge
                            LOGGER.debug(
                                "Failed to assign manual metadata on scanner scheduler", exc_info=True
                            )

                def _candidate_keys() -> Iterable[str]:
                    seen: set[str] = set()
                    raw_candidates: list[Any] = [
                        getattr(strategy, "identifier", None),
                        getattr(strategy, "name", None),
                        runtime_name,
                        runtime_data.get("id"),
                        strategy_id,
                    ]
                    for value in raw_candidates:
                        if value is None:
                            continue
                        text = None
                        if isinstance(value, str):
                            text = value.strip()
                        elif isinstance(value, int):
                            text = str(value)
                        else:
                            coerced = str(value).strip()
                            text = coerced or None
                        if text:
                            normalised = normalize_strategy_identifier(text)
                            for candidate in (text, normalised):
                                if candidate is None:
                                    continue
                                candidate_text = str(candidate)
                                if candidate_text and candidate_text not in seen:
                                    seen.add(candidate_text)
                                    yield candidate_text

                for candidate in _candidate_keys():
                    try:
                        _apply_manual_metadata(candidate)
                        awaitable = scheduler.run_now(candidate, reason="manual")
                    except KeyError:
                        continue
                    except Exception:
                        LOGGER.exception(
                            "Failed to dispatch manual scanner refresh via scheduler for strategy '%s' using key '%s'",
                            runtime_name,
                            candidate,
                        )
                        break
                    else:
                        manual_scan_dispatched = _schedule_awaitable(
                            awaitable,
                            source=f"scheduler[{candidate}]",
                        )
                        if manual_scan_dispatched:
                            break

            if not manual_scan_dispatched and callable(run_scan_callable):
                try:
                    kwargs = {"reason": "manual"}
                    if manual_metadata:
                        kwargs["metadata"] = dict(manual_metadata)
                    awaitable = run_scan_callable(**kwargs)
                except Exception:
                    LOGGER.exception(
                        "Failed to initiate manual scanner refresh via run_scan for strategy '%s'",
                        runtime_name,
                    )
                else:
                    manual_scan_dispatched = _schedule_awaitable(
                        awaitable,
                        source="strategy.run_scan",
                    )

            if not manual_scan_dispatched:
                LOGGER.warning(
                    "Manual scanner refresh request for strategy '%s' could not be dispatched",
                    runtime_name,
                )

    telemetry_service = _get_runtime_telemetry(request)
    if telemetry_service:
        try:
            telemetry_keys: list[Any] = []
            if strategy is not None:
                identifier = getattr(strategy, "identifier", None)
                if identifier is not None:
                    telemetry_keys.append(identifier)
            telemetry_keys.append(runtime_name)
            if strategy is not None:
                symbol = getattr(strategy, "symbol", None)
                interval = getattr(strategy, "interval", None)
                symbol_text = symbol.strip().upper() if isinstance(symbol, str) else None
                interval_text = interval.strip() if isinstance(interval, str) else None
                if symbol_text and interval_text:
                    telemetry_keys.append(f"{runtime_name}:{symbol_text}:{interval_text}")
            telemetry_data = None
            last_error: Exception | None = None
            for key in telemetry_keys:
                try:
                    telemetry_data = telemetry_service.snapshot(key)
                    break
                except Exception as exc:  # pragma: no cover - fallback to alternative key
                    last_error = exc
                    continue
            if telemetry_data is None and last_error is not None:
                raise last_error
            if telemetry_data:
                # Add refreshed_at timestamp for backward compatibility only if missing
                if (
                    "refreshed_at" not in telemetry_data
                    and "updated_at" not in telemetry_data
                ):
                    telemetry_data["refreshed_at"] = _current_time_iso(performance)
                runtime_data.setdefault("telemetry", {}).update(telemetry_data)
        except Exception:
            # Telemetry fetch failed, but we can still return the runtime data
            pass

    summary_data = {
        "primary_symbol": record.primary_symbol,
        "data_source": record.data_source,
        "trigger_count": record.trigger_count,
        "last_triggered_at": _isoformat(record.last_triggered_at),
        "strategy_origin": record.strategy_origin,
    }

    status_payload = {
        "active": bool(runtime_data.get("active", False)),
        "enabled": bool(runtime_data.get("enabled", False)),
    }
    runner_status = getattr(
        request.app.state,
        "strategy_runner_status",
        {"ready": False, "reason": "runner status unavailable"},
    )
    result: dict[str, Any] = {
        "strategy_id": strategy_id,
        "id": runtime_data.get("id", strategy_id),
        "name": runtime_data.get("name", runtime_name),
        "status": status_payload,
        "runtime": runtime_data,
        "runner_status": runner_status,
        "trigger_count": record.trigger_count,
        "last_triggered_at": _isoformat(record.last_triggered_at),
        "summary": summary_data,
    }

    runtime_data.setdefault("summary", summary_data)
    runtime_data.setdefault("runner_status", runner_status)
    snapshot_payload: dict[str, Any] = dict(runtime_data.get("telemetry") or {})
    snapshot_payload.setdefault("summary", summary_data)

    runtime_snapshot_payload: dict[str, Any] | None = None
    if isinstance(runtime_snapshot, Mapping):
        runtime_snapshot_payload = dict(runtime_snapshot)
        if (
            "refreshed_at" not in runtime_snapshot_payload
            and "updated_at" not in runtime_snapshot_payload
        ):
            runtime_snapshot_payload["refreshed_at"] = _current_time_iso(performance)
        summary_section = runtime_snapshot_payload.get("summary")
        if isinstance(summary_section, Mapping):
            snapshot_payload.setdefault("performance", dict(summary_section))
        snapshot_payload.setdefault("runtime", dict(runtime_snapshot_payload))
        refreshed_marker = runtime_snapshot_payload.get("refreshed_at") or runtime_snapshot_payload.get(
            "updated_at"
        )
        if isinstance(refreshed_marker, str):
            snapshot_payload.setdefault("refreshed_at", refreshed_marker)

    # Ensure a refreshed_at is always present for frontend mapping
    if (
        "refreshed_at" not in snapshot_payload
        and "updated_at" not in snapshot_payload
    ):
        snapshot_payload["refreshed_at"] = _current_time_iso(performance)
    if snapshot_payload:
        result["snapshot"] = snapshot_payload
    if runtime_snapshot_payload is not None:
        result["runtime_snapshot"] = runtime_snapshot_payload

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

    record: StrategyRecord | None = None
    try:
        record = await _require_strategy_record(repository, strategy_id)
        runtime_name = record.name

        # Use the available methods from StrategyPerformanceService
        summary = await performance.summarize(record.id, period)
        orders = await performance.list_orders(record.id, period, page=page, page_size=page_size)
        charts = await performance.get_visual_metrics(record.id, period)
        calendar = await performance.get_pnl_calendar(record.id, period)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        record_id = getattr(record, "id", strategy_id)
        LOGGER.exception(
            "Strategy performance fetch failed",
            extra={
                "event": "strategy.routes.performance.fetch_failed",
                "strategy_id": strategy_id,
                "resolved_id": record_id,
                "period": period,
                "page": page,
                "page_size": page_size,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch performance summary: {exc}",
        ) from exc

    return {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": runtime_name,
        "summary": summary,
        "orders": orders,
        "charts": charts,
        "calendar": calendar,
        "period": period,
        "page": page,
        "page_size": page_size,
        "market_timezone": performance.market_timezone_name(),
    }


@router.get("/{strategy_id:int}/performance/summary", summary="Fetch strategy performance summary")
async def get_performance_summary(
    strategy_id: int,
    request: Request,
    period: str = Query("day", description="Period filter"),
) -> dict[str, Any]:
    """Retrieve strategy performance summary data."""
    repository = _get_repository(request)
    performance = _get_performance(request)

    record: StrategyRecord | None = None
    try:
        record = await _require_strategy_record(repository, strategy_id)
        snapshot = await performance.get_cached_period_snapshot(record.id, period)
        if snapshot is None:
            realtime = await performance.get_realtime_metrics(record.id)
            if realtime:
                summary = dict(realtime)
            else:
                summary = StrategyPerformanceService._compute_summary([])
            asyncio.create_task(
                performance.refresh_from_database(
                    record.id,
                    periods=[period],
                    include_visual=False,
                )
            )
        else:
            summary = dict(snapshot.get("summary", {}))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        record_id = getattr(record, "id", strategy_id)
        LOGGER.exception(
            "Strategy performance summary failed",
            extra={
                "event": "strategy.routes.performance.summary_failed",
                "strategy_id": strategy_id,
                "resolved_id": record_id,
                "period": period,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to compute performance summary: {exc}",
        ) from exc

    return {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": record.name,
        "summary": summary,
        "period": period,
        "market_timezone": performance.market_timezone_name(),
    }


@router.get("/{strategy_id:int}/performance/orders", summary="Fetch strategy orders")
async def get_performance_orders(
    strategy_id: int,
    request: Request,
    period: str = Query("day", description="Period filter"),
    page: int = Query(1, description="Page number"),
    page_size: int = Query(10, description="Page size"),
    start_date: Optional[datetime] = Query(None, description="Start date for filtering orders (ISO format)"),
    end_date: Optional[datetime] = Query(None, description="End date for filtering orders (ISO format)"),
) -> dict[str, Any]:
    """Retrieve strategy orders with optional date range filtering."""
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    
    # Get orders data from the performance service with date filtering
    orders_data = await performance.list_orders(
        record.id, period, page=page, page_size=page_size,
        start_date=start_date, end_date=end_date
    )
    
    return {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": record.name,
        "orders": orders_data,
        "period": period,
        "page": page,
        "page_size": page_size,
        "market_timezone": performance.market_timezone_name(),
    }


@router.get("/{strategy_id:int}/performance/charts", summary="Fetch strategy performance charts")
async def get_performance_charts(
    strategy_id: int,
    request: Request,
    period: str = Query("day", description="Period filter"),
) -> dict[str, Any]:
    """Retrieve strategy performance charts data."""
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    charts = await performance.get_visual_metrics(record.id, period)

    return {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": record.name,
        "charts": charts,
        "period": period,
        "market_timezone": performance.market_timezone_name(),
    }


@router.get("/{strategy_id:int}/performance/calendar", summary="Fetch strategy performance calendar")
async def get_performance_calendar(
    strategy_id: int,
    request: Request,
    period: str = Query("day", description="Period filter"),
) -> dict[str, Any]:
    """Retrieve strategy performance calendar data."""
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    calendar = await performance.get_pnl_calendar(record.id, period)

    return {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": record.name,
        "calendar": calendar,
        "period": period,
        "market_timezone": performance.market_timezone_name(),
    }


@router.get("/performance/evaluate", summary="Evaluate performance across strategies within date range")
async def evaluate_performance_range(
    request: Request,
    start_date: Optional[datetime] = Query(None, description="Start date (ISO-8601 UTC)"),
    end_date: Optional[datetime] = Query(None, description="End date (ISO-8601 UTC)"),
    strategy_ids: list[int] = Query(default_factory=list, description="Target strategy ids; empty means all"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    performance = _get_performance(request)

    if repository is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy repository unavailable")

    records = await repository.list()
    if not records:
        return {
            "strategies": [],
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "market_timezone": performance.market_timezone_name(),
        }

    target_ids: set[int] = set(strategy_ids or [])
    selected = [r for r in records if not target_ids or r.id in target_ids]

    def _tz(v: Optional[datetime]) -> Optional[datetime]:
        if v is None:
            return None
        return v if v.tzinfo is not None else v.replace(tzinfo=timezone.utc)

    start_dt = _tz(start_date)
    end_dt = _tz(end_date)

    results: list[dict[str, Any]] = []
    for record in selected:
        fills_result = await performance._repository.fetch_fills(record.id, start=start_dt)  # noqa: SLF001
        fills = (
            [f for f in fills_result.fills if end_dt is None or f.timestamp <= end_dt]
            if end_dt is not None
            else fills_result.fills
        )
        summary = StrategyPerformanceService._compute_summary(fills)
        results.append(
            {
                "strategy_id": record.id,
                "id": record.id,
                "name": record.name,
                "symbol": getattr(record, "primary_symbol", None),
                "summary": summary,
            }
        )

    return {
        "strategies": results,
        "start_date": start_dt.isoformat() if start_dt else None,
        "end_date": end_dt.isoformat() if end_dt else None,
        "market_timezone": performance.market_timezone_name(),
    }


@router.get("/{strategy_id:int}/metrics", summary="Fetch latest realtime metrics")
async def get_realtime_metrics(
    strategy_id: int,
    request: Request,
    period: str = Query("day", description="Aggregation period (day, week, month, year, all)"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    resolved_period = (period or "day").strip()
    if not resolved_period:
        resolved_period = "day"

    cached_snapshot = await performance.get_cached_period_snapshot(
        record.id,
        resolved_period,
    )
    if cached_snapshot is None:
        realtime = await performance.get_realtime_metrics(record.id)
        metrics = dict(realtime or {})
        updated_at = None
        asyncio.create_task(
            performance.refresh_from_database(
                record.id,
                periods=[resolved_period],
                include_visual=False,
            )
        )
    else:
        metrics = dict(cached_snapshot.get("summary", {}))
        updated_at = cached_snapshot.get("generated_at") or cached_snapshot.get(
            "last_updated_at"
        )
    if metrics:
        await performance.publish_realtime_metrics(record.id, metrics)
    if updated_at is None:
        updated_at = _current_time_iso(performance)

    payload: dict[str, Any] = {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": record.name,
        "metrics": metrics,
        "period": resolved_period,
        "updated_at": updated_at,
    }
    last_updated_at = (
        cached_snapshot.get("last_updated_at") if cached_snapshot is not None else None
    )
    if last_updated_at is not None:
        payload["last_updated_at"] = last_updated_at
    return payload

@router.post("/{strategy_id:int}/metrics/reset", summary="Reset cached metrics for period")
async def reset_metrics_cache(
    strategy_id: int,
    request: Request,
    period: str = Query(
        "day",
        description="Aggregation period to clear (day, week, month, year, all)",
    ),
) -> dict[str, Any]:
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    resolved_period = (period or "day").strip() or "day"

    await performance.clear_period_cache(record.id, resolved_period)

    return {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": record.name,
        "period": resolved_period,
        "status": "cleared",
        "updated_at": _current_time_iso(performance),
    }


@router.get("/{strategy_id:int}/risk-settings", summary="Fetch strategy risk controls")
async def get_strategy_risk_settings(
    strategy_id: int, request: Request
) -> dict[str, Any]:
    repository = _get_repository(request)
    risk_repository = _get_risk_repository(request)

    await _require_strategy_record(repository, strategy_id)

    payload: dict[str, Any] = {"risk_settings": None}
    if risk_repository:
        settings = await risk_repository.get(strategy_id)
        serialised = _serialize_risk_settings(settings)
        if serialised is not None:
            payload["risk_settings"] = serialised
    return payload


class StrategyRiskLogEntry(BaseModel):
    """Structured representation of a risk-related log entry."""

    timestamp: str | None = Field(
        None, description="Timestamp when the risk event was logged (ISO-8601)"
    )
    level: str | None = Field(None, description="Logging level for the event")
    action: str | None = Field(
        None, description="Risk management action associated with the log entry"
    )
    status: str | None = Field(
        None, description="Outcome or state recorded for the risk event"
    )
    message: str = Field(..., description="Original log message")
    context: dict[str, Any] | None = Field(
        default=None,
        description="Structured context captured alongside the log entry",
    )


class StrategyRiskLogsResponse(BaseModel):
    """Paginated risk log entries for a specific strategy."""

    strategy_id: int = Field(..., description="Identifier of the strategy")
    page: int = Field(..., description="Current page number")
    page_size: int = Field(..., description="Number of entries per page")
    total: int = Field(..., description="Total number of matching risk entries")
    has_next: bool = Field(..., description="Whether more entries are available")
    generated_at: str = Field(..., description="Timestamp when the response was generated")
    entries: list[StrategyRiskLogEntry] = Field(
        default_factory=list, description="Collected risk log entries"
    )


@router.post("/{strategy_id:int}/risk-settings", summary="Persist strategy risk controls")
async def save_strategy_risk_settings(
    strategy_id: int, request: Request, payload: StrategyRiskSettingsPayload
) -> dict[str, Any]:
    repository = _get_repository(request)
    risk_repository = _get_risk_repository(request, required=True)

    await _require_strategy_record(repository, strategy_id)

    settings = payload.to_model(strategy_id)
    saved_record = await risk_repository.save(settings)
    saved_settings = saved_record.to_model()
    payload: dict[str, Any] = {"risk_settings": None}
    serialised = _serialize_risk_settings(saved_settings)
    if serialised is not None:
        payload["risk_settings"] = serialised
    resources = _get_resources(request)
    if resources is not None and resources.risk_manager is not None:
        resources.risk_manager.register_strategy(_record_to_risk_config(saved_record))
        try:
            resources._refresh_risk_symbol_index()
        except Exception:
            LOGGER.debug("Failed to refresh risk symbol index after settings save", exc_info=True)
    return payload


def _log_timezone() -> timezone:
    tz = datetime.now().astimezone().tzinfo
    return tz or timezone.utc


def _normalise_timestamp(value: datetime | None) -> tuple[datetime | None, str | None]:
    if value is None:
        return None, None
    tz = _log_timezone()
    if value.tzinfo is None:
        value = value.replace(tzinfo=tz)
    aware = value.astimezone(timezone.utc)
    return aware, aware.isoformat()


def _ensure_serializable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return _normalise_timestamp(value)[1]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _ensure_serializable(val) for key, val in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_ensure_serializable(item) for item in value]
    return str(value)


def _extract_candidate_identifiers(context: Mapping[str, Any]) -> set[Any]:
    candidates: set[Any] = set()
    raw_context_id = context.get("strategy_id")
    normalised_context_id = normalize_strategy_identifier(raw_context_id)
    if normalised_context_id is not None:
        candidates.add(normalised_context_id)
    payload = context.get("payload")
    if isinstance(payload, Mapping):
        normalised_payload_id = normalize_strategy_identifier(payload.get("strategy_id"))
        if normalised_payload_id is not None:
            candidates.add(normalised_payload_id)
    return candidates


def _is_risk_event(event: str | None) -> bool:
    if not event:
        return False
    if event in _RISK_EVENT_NAMES:
        return True
    return any(event.startswith(prefix) for prefix in _RISK_EVENT_PREFIXES)


def _derive_action(event: str | None, payload: Mapping[str, Any] | None) -> str | None:
    if isinstance(payload, Mapping):
        candidate = payload.get("risk_action")
        if isinstance(candidate, str):
            trimmed = candidate.strip()
            if trimmed:
                return trimmed
    if not event:
        return None
    if event == "strategy.order.blocked":
        return "order_block"
    if event == "strategy.risk.evaluated":
        return "risk_evaluate"
    if event.startswith("strategy.protective_stop."):
        return "protective_stop"
    return event


def _derive_status(event: str | None, payload: Mapping[str, Any] | None) -> str | None:
    if isinstance(payload, Mapping):
        for key in ("risk_status", "status", "result"):
            raw_status = payload.get(key)
            if isinstance(raw_status, str):
                trimmed = raw_status.strip()
                if trimmed:
                    return trimmed.lower()
    if not event:
        return None
    if event.endswith(".triggered"):
        return "triggered"
    if event.endswith(".failed"):
        return "failed"
    if event.endswith(".completed"):
        return "completed"
    if event == "strategy.order.blocked":
        return "blocked"
    return None


def _build_context_payload(context: Mapping[str, Any]) -> dict[str, Any] | None:
    payload: dict[str, Any] = {}
    event = context.get("event")
    if event is not None:
        payload["event"] = event
    raw_payload = context.get("payload")
    if raw_payload is not None:
        payload["payload"] = _ensure_serializable(raw_payload)
    extra = {
        key: value
        for key, value in context.items()
        if key not in {"event", "payload"}
    }
    if extra:
        payload["extra"] = _ensure_serializable(extra)
    return payload or None


def _normalise_risk_entry(
    entry: "LogEntry", identifiers: set[Any]
) -> tuple[datetime | None, int, StrategyRiskLogEntry] | None:
    original_context = entry.context or {}
    context = dict(original_context)
    override_level = context.pop("risk_log_level", None)
    raw_event = context.get("event")
    event = raw_event if isinstance(raw_event, str) else str(raw_event) if raw_event else None
    if not _is_risk_event(event):
        return None

    if identifiers:
        candidates = _extract_candidate_identifiers(context)
        if candidates and identifiers.isdisjoint(candidates):
            return None

    payload_mapping = context.get("payload") if isinstance(context.get("payload"), Mapping) else None
    action = _derive_action(event, payload_mapping)
    status = _derive_status(event, payload_mapping)
    if isinstance(override_level, str):
        trimmed = override_level.strip()
        level = trimmed.upper() if trimmed else None
    else:
        level = None
    if level is None:
        level = entry.level.upper() if entry.level else None
    timestamp_dt, timestamp_text = _normalise_timestamp(entry.timestamp)
    context_payload = _build_context_payload(context)

    model = StrategyRiskLogEntry(
        timestamp=timestamp_text,
        level=level,
        action=action,
        status=status,
        message=entry.message,
        context=context_payload,
    )
    return timestamp_dt, entry.sequence, model


@router.get(
    "/{strategy_id:int}/risk-logs",
    summary="Fetch recent risk management events",
    response_model=StrategyRiskLogsResponse,
)
async def get_strategy_risk_logs(
    strategy_id: int,
    request: Request,
    page: int = Query(1, ge=1, description="Page of results to return"),
    page_size: int = Query(
        _DEFAULT_RISK_LOG_PAGE_SIZE,
        ge=1,
        le=_MAX_RISK_LOG_PAGE_SIZE,
        description="Number of entries per page",
    ),
    limit: int | None = Query(
        None,
        ge=1,
        le=_MAX_RISK_LOG_PAGE_SIZE,
        description="Optional override for page size",
    ),
) -> StrategyRiskLogsResponse:
    repository = _get_repository(request)
    record = await _require_strategy_record(repository, strategy_id)

    resources = _get_resources(request)
    logging_config = getattr(resources, "logging_config", None)
    if logging_config is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Logging is not configured",
        )

    log_path = logging_config.resolve_log_path()
    if not log_path.exists():
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Risk log file not found",
        )

    effective_page_size = min(limit if limit is not None else page_size, _MAX_RISK_LOG_PAGE_SIZE)

    identifiers = {
        value
        for value in (
            normalize_strategy_identifier(strategy_id),
            normalize_strategy_identifier(record.id),
            normalize_strategy_identifier(record.name),
            normalize_strategy_identifier(record.title),
        )
        if value is not None
    }

    reader = LogReader(log_path)

    def _collect() -> tuple[int, list[StrategyRiskLogEntry]]:
        entries = list(reader._load_entries())  # noqa: SLF001 - controlled synchronous read
        normalised: list[tuple[datetime | None, int, StrategyRiskLogEntry]] = []
        for entry in entries:
            processed = _normalise_risk_entry(entry, identifiers)
            if processed is not None:
                normalised.append(processed)

        normalised.sort(
            key=lambda item: (
                item[0] or datetime.min.replace(tzinfo=timezone.utc),
                item[1],
            ),
            reverse=True,
        )

        total = len(normalised)
        offset = (page - 1) * effective_page_size
        paginated = [model for _, _, model in normalised[offset : offset + effective_page_size]]
        return total, paginated

    total, paginated = await asyncio.to_thread(_collect)
    has_next = (page - 1) * effective_page_size + len(paginated) < total
    generated_at = datetime.now(timezone.utc).isoformat()

    return StrategyRiskLogsResponse(
        strategy_id=strategy_id,
        page=page,
        page_size=effective_page_size,
        total=total,
        has_next=has_next,
        generated_at=generated_at,
        entries=paginated,
    )


@router.get("/{strategy_id:int}/candles", summary="Retrieve aggregated candles for visualisation")
async def get_strategy_candles(
    strategy_id: int,
    request: Request,
    interval: str = Query("5m", description="Requested candle interval"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    performance = _get_performance(request)

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    symbol = _resolve_record_symbol(record)
    market_endpoint = getattr(request.app.state, "market_data_endpoint", None)

    try:
        candles = await performance.get_candles(
            record.id,
            symbol=symbol,
            interval=interval,
            market_data_endpoint=market_endpoint,
        )
    except MarketDataServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except MarketDataServiceResponseError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    return {
        "strategy_id": strategy_id,
        "id": record.id,
        "name": runtime_name,
        "symbol": symbol,
        "candles": candles,
    }


def _resolve_record_symbol(record: StrategyRecord) -> str | None:
    symbol = (record.primary_symbol or "").strip()
    if symbol:
        return symbol
    parameters = record.parameters or {}
    candidate = parameters.get("symbol") or parameters.get("instrument")
    if candidate is None:
        return None
    text = str(candidate).strip()
    return text or None


def include_routes(app) -> None:
    app.include_router(system_router)
    app.include_router(router)
