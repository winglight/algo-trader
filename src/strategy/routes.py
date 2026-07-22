"""FastAPI routes for the strategy service."""

from __future__ import annotations

import asyncio
import copy
from contextlib import suppress
from datetime import date, datetime, timezone
import heapq
import inspect
import json
import logging
import re
from importlib import import_module
from pathlib import Path
import time
from types import ModuleType
from typing import Any, AsyncIterator, Iterable, Mapping, Optional, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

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
from .screener_repository import (
    ScreenerResultRecord,
    ScreenerResultRepository,
    ScreenerResultSymbolRecord,
)
from .watchlist_repository import (
    WatchlistGroupRecord,
    WatchlistItemRecord,
    WatchlistRepository,
)
from .screener_ai import (
    ScreenerAiConfig,
    ScreenerAiConfigStore,
    ScreenerAiGenerationService,
    ScreenerAiLogEntry,
    ScreenerAiLogStore,
)
from .screener_service import ScreenerRunSummary, ScreenerService
from .runner import StrategyRunner
from .base import BaseStrategy, StrategyError, StrategyManager, StrategyRegistrationError
from .code_validation import source_matches_validation, validate_strategy_file
from .guardrails import StrategyGuardrailsConfig
from .orders_client import resolve_strategy_risk_log_path
from ati_shared_sdk.common.broker_switch import BrokerSwitchGateError
from .resources import (
    StrategyServiceResources,
    _record_to_risk_config,
    _resolve_strategy_streams,
)
from .types import normalize_strategy_identifier
from src.strategy_service.strategy_command_service import StrategyCommandService
from ati_shared_sdk.common.market_data.api import (
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
)
from ati_shared_sdk.database import StrategyFeedbackRepository
from src.server.security import AuthenticatedUser, get_current_user
from src.server.logs import LogReader, LogEntry

try:
    from ati_shared_sdk.llm import (
        LlmProviderConfig,
        LlmLogStore,
        LlmPromptTemplate,
        LlmService,
        LlmLogEntry,
        resolve_llm_log_path,
    )
except ModuleNotFoundError:
    LlmProviderConfig = None  # type: ignore[assignment]
    LlmLogStore = None  # type: ignore[assignment]
    LlmPromptTemplate = None  # type: ignore[assignment]
    LlmService = None  # type: ignore[assignment]
    LlmLogEntry = Any  # type: ignore[assignment]
    resolve_llm_log_path = None  # type: ignore[assignment]

__all__ = ["router", "include_routes"]


LOGGER = logging.getLogger(__name__)

_DEFAULT_RISK_LOG_PAGE_SIZE = 10
_MAX_RISK_LOG_PAGE_SIZE = 100
_RISK_EVENT_NAMES = {
    "strategy.order.blocked",
    "strategy.risk.evaluated",
    "strategy.signal.risk_blocked",
}
_RISK_EVENT_PREFIXES = ("strategy.protective_stop.",)
_DOM_GUARDRAILS_CONFIG_REDIS_KEY = "strategy:guardrails:config"

_CANDLE_BASE_NAME = "CandleSubscriptionStrategy"
_CANDLE_BASE_PATH = "src.strategies.candle.CandleSubscriptionStrategy"

_PARAMETER_DEFINITION_CACHE: dict[tuple[int, str], list[dict[str, Any]]] = {}
_REGISTRY_REFRESH_INTERVAL_SECONDS = 60.0
_REGISTRY_REFRESHED_AT: float | None = None
_RUNTIME_FETCH_TIMEOUT_SECONDS = 2.5
_STRATEGY_LIST_CACHE_TTL_SECONDS = 5.0
_STRATEGY_LIST_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STRATEGY_LIST_INFLIGHT: dict[str, asyncio.Task[dict[str, Any]]] = {}
_STRATEGY_LIST_CACHE_LOCK = asyncio.Lock()


def _invalidate_strategy_list_cache() -> None:
    _STRATEGY_LIST_CACHE.clear()


def _is_metadata_serializable(metadata: Mapping[str, Any]) -> bool:
    try:
        json.dumps(metadata)
    except (TypeError, ValueError):
        return False
    return True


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
    if (
        getattr(cls, "is_kline_strategy", False)
        or getattr(cls, "data_feed_mode", None) == "kline"
        or cls.__module__.startswith("src.strategies.candle")
    ):
        return _CANDLE_BASE_NAME, _CANDLE_BASE_PATH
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


def _strategy_metadata_for_module(
    module: ModuleType, relative_path: str, package: str
) -> dict[str, Any] | None:
    expected_suffix = relative_path.replace("\\", "/")
    module_prefix = package.rstrip(".")
    expected_full = expected_suffix
    if module_prefix:
        expected_full = f"{module_prefix.replace('.', '/')}/{expected_suffix}"

    candidates: list[tuple[int, dict[str, Any]]] = []

    for cls in vars(module).values():
        if not inspect.isclass(cls):
            continue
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
    module: str, relative: Path, package: str, *, source_path: Path | None = None
) -> dict[str, Any] | None:
    if source_path is None:
        root = Path(__file__).resolve().parents[2]
        source_path = root / package.replace(".", "/") / relative
    validation = validate_strategy_file(source_path, module)
    if not validation.valid or not source_matches_validation(validation):
        return None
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


router = APIRouter(prefix="/strategies", tags=["strategies"])


@router.get("/screener/metadata", summary="Fetch IB screener metadata")
async def get_screener_metadata(request: Request) -> dict[str, Any]:
    service = _get_screener_service(request, required=True)
    return await service.get_metadata()


class WatchlistGroupCreatePayload(BaseModel):
    name: str = Field(..., description="Watchlist group name")


class WatchlistGroupUpdatePayload(BaseModel):
    name: str = Field(..., description="Updated watchlist group name")


class WatchlistGroupsReorderPayload(BaseModel):
    group_ids: list[int] = Field(default_factory=list, description="Ordered watchlist group identifiers")


class WatchlistItemCreatePayload(BaseModel):
    symbol: str = Field(..., description="Ticker symbol to add into the group")


class WatchlistItemUpdatePayload(BaseModel):
    symbol: str = Field(..., description="Updated ticker symbol")


class WatchlistItemMovePayload(BaseModel):
    item_id: int = Field(..., description="Watchlist item identifier")
    target_group_id: int = Field(..., description="Target watchlist group identifier")
    target_index: int = Field(0, description="Zero-based target position in the group")


class ScreenerAiConfigPayload(BaseModel):
    url: str = Field(default="", description="Screener AI API URL")
    token: str = Field(default="", description="Screener AI API token")
    model: str = Field(default="gpt-4", description="Model name")
    timeout_seconds: int = Field(
        default=120, ge=1, le=600, description="AI request timeout in seconds"
    )
    is_new_session: bool = Field(
        default=True,
        description="Whether each request starts a new upstream chat session",
    )
    attach_filter_list_file: bool = Field(
        default=False,
        description="Whether to attach full IB filter definitions as a file to upstream AI",
    )


class ScreenerAiConfigUpdatePayload(BaseModel):
    config: ScreenerAiConfigPayload


class LlmProviderConfigPayload(BaseModel):
    url: str = Field(default="", description="Unified LLM API URL")
    token: str = Field(default="", description="Unified LLM API token")
    model: str = Field(default="gpt-4o-mini", description="Model name")
    timeout_seconds: int = Field(default=300, ge=1, le=600, description="Request timeout")
    is_new_session: bool = Field(default=True, description="Whether to start a new upstream session")


class LlmProviderConfigUpdatePayload(BaseModel):
    config: LlmProviderConfigPayload


class LlmProviderHealthCheckPayload(BaseModel):
    url: str = Field(default="")
    token: str = Field(default="")
    timeout_seconds: int = Field(default=10, ge=1, le=600)


class LlmProviderHealthCheckRequest(BaseModel):
    config: LlmProviderHealthCheckPayload


class DomGuardrailsConfigPayload(BaseModel):
    dom_guardrails_dom_enabled: bool = True
    dom_guardrails_candle_enabled: bool = False
    dom_guardrails_entry_enabled: bool = True
    dom_guardrails_entry_timezone: str = "America/New_York"
    dom_guardrails_entry_windows: list[str] = Field(default_factory=lambda: ["07:00-16:00"])
    dom_guardrails_min_entry_vol_ticks: float = 0.8
    dom_guardrails_max_spread_ticks: float = 2.0
    dom_guardrails_min_total_depth: float = 0.0
    dom_guardrails_manual_enabled: bool = True
    dom_guardrails_manual_cooldown_seconds: float = 300.0
    dom_guardrails_data_quality_enabled: bool = True
    dom_guardrails_block_on_dq_red: bool = True
    dom_guardrails_intent_enabled: bool = True


class DomGuardrailsConfigUpdatePayload(BaseModel):
    config: DomGuardrailsConfigPayload


class LlmPromptTemplatePayload(BaseModel):
    id: str
    module: str
    group: str = "default"
    name: str
    template: str
    description: str | None = None
    output_schema_hint: str | None = None
    enabled: bool = True
    updated_at: str | None = None


class LlmPromptTemplateUpdatePayload(BaseModel):
    templates: list[LlmPromptTemplatePayload] = Field(default_factory=list)


class LlmRunPayload(BaseModel):
    module: str
    template_id: str | None = None
    variables: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class ScreenerAiGeneratePayload(BaseModel):
    user_input: str = Field(..., description="Natural language input from user")
    images: list[str] = Field(
        default_factory=list,
        description="Uploaded image data URIs to assist AI conversion",
    )
    current_profile: dict[str, Any] | None = Field(
        default=None,
        description="Current screener profile for contextual conversion",
    )


def _serialize_watchlist_item(record: WatchlistItemRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "group_ref_id": record.group_ref_id,
        "symbol": record.symbol,
        "sort_order": record.sort_order,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def _serialize_watchlist_group(record: WatchlistGroupRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "name": record.name,
        "group_type": record.group_type,
        "strategy_ref_id": record.strategy_ref_id,
        "sort_order": record.sort_order,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
        "items": [_serialize_watchlist_item(item) for item in record.items],
    }


def _serialize_screener_ai_config(config: ScreenerAiConfig) -> dict[str, Any]:
    return {
        "url": config.url,
        "token": config.token,
        "model": config.model,
        "timeout_seconds": int(config.timeout_seconds),
        "is_new_session": bool(config.is_new_session),
        "attach_filter_list_file": bool(config.attach_filter_list_file),
    }


def _serialize_llm_provider_config(config: LlmProviderConfig) -> dict[str, Any]:
    return {
        "url": config.url,
        "token": config.token,
        "model": config.model,
        "timeout_seconds": int(config.timeout_seconds),
        "is_new_session": bool(config.is_new_session),
    }


def _serialize_screener_ai_log(entry: ScreenerAiLogEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "timestamp": entry.timestamp.isoformat(),
        "status": entry.status,
        "duration_ms": entry.duration_ms,
        "request_payload": entry.request_payload,
        "response_payload": entry.response_payload,
        "error": entry.error,
        "model": entry.model,
    }


def _serialize_llm_log(entry: LlmLogEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "timestamp": entry.timestamp.isoformat(),
        "module": entry.module,
        "template_group": entry.template_group,
        "template_id": entry.template_id,
        "status": entry.status,
        "duration_ms": entry.duration_ms,
        "request_payload": entry.request_payload,
        "response_payload": entry.response_payload,
        "error": entry.error,
        "model": entry.model,
        "request_id": entry.request_id,
    }


def _serialize_llm_template(entry: LlmPromptTemplate) -> dict[str, Any]:
    return entry.to_payload()


def _default_dom_guardrails_config_payload(settings: Any) -> dict[str, Any]:
    return {
        "dom_guardrails_dom_enabled": True,
        "dom_guardrails_candle_enabled": False,
        "dom_guardrails_entry_enabled": bool(getattr(settings, "dom_guardrails_entry_enabled", True)),
        "dom_guardrails_entry_timezone": str(
            getattr(settings, "dom_guardrails_entry_timezone", "America/New_York")
        ),
        "dom_guardrails_entry_windows": list(
            getattr(settings, "dom_guardrails_entry_allowed_windows", ("07:00-16:00",))
        ),
        "dom_guardrails_min_entry_vol_ticks": float(
            getattr(settings, "dom_guardrails_entry_min_vol_ticks", 0.8)
        ),
        "dom_guardrails_max_spread_ticks": float(
            getattr(settings, "dom_guardrails_entry_max_spread_ticks", 2.0)
        ),
        "dom_guardrails_min_total_depth": float(
            getattr(settings, "dom_guardrails_entry_min_total_depth", 0.0)
        ),
        "dom_guardrails_manual_enabled": bool(
            getattr(settings, "dom_guardrails_manual_enabled", True)
        ),
        "dom_guardrails_manual_cooldown_seconds": float(
            getattr(settings, "dom_guardrails_manual_cooldown_seconds", 300.0)
        ),
        "dom_guardrails_data_quality_enabled": bool(
            getattr(settings, "dom_guardrails_data_quality_enabled", True)
        ),
        "dom_guardrails_block_on_dq_red": bool(
            getattr(settings, "dom_guardrails_block_on_data_quality_red", True)
        ),
        "dom_guardrails_intent_enabled": bool(
            getattr(settings, "dom_guardrails_intent_enabled", True)
        ),
    }


def _build_dom_guardrails_runtime_config(payload: Mapping[str, Any]) -> StrategyGuardrailsConfig:
    windows_raw = payload.get("dom_guardrails_entry_windows")
    windows = [str(item).strip() for item in (windows_raw or []) if str(item).strip()]
    dom_enabled_raw = payload.get("dom_guardrails_dom_enabled")
    if dom_enabled_raw is None:
        dom_enabled_raw = payload.get("dom_guardrails_enabled", True)
    candle_enabled_raw = payload.get("dom_guardrails_candle_enabled", False)
    return StrategyGuardrailsConfig(
        dom_enabled=bool(dom_enabled_raw),
        candle_enabled=bool(candle_enabled_raw),
        entry_enabled=bool(payload.get("dom_guardrails_entry_enabled", True)),
        entry_timezone=str(payload.get("dom_guardrails_entry_timezone", "America/New_York")),
        allowed_windows=tuple(windows or ["07:00-16:00"]),
        min_entry_vol_ticks=float(payload.get("dom_guardrails_min_entry_vol_ticks", 0.8)),
        max_spread_ticks=float(payload.get("dom_guardrails_max_spread_ticks", 2.0)),
        min_total_depth=float(payload.get("dom_guardrails_min_total_depth", 0.0)),
        manual_enabled=bool(payload.get("dom_guardrails_manual_enabled", True)),
        manual_cooldown_seconds=float(
            payload.get("dom_guardrails_manual_cooldown_seconds", 300.0)
        ),
        data_quality_enabled=bool(payload.get("dom_guardrails_data_quality_enabled", True)),
        block_on_data_quality_red=bool(payload.get("dom_guardrails_block_on_dq_red", True)),
    )


@router.get("/guardrails/config", summary="Fetch DOM guardrails configuration")
async def get_dom_guardrails_config(request: Request) -> dict[str, Any]:
    settings = _get_settings(request)
    config = _default_dom_guardrails_config_payload(settings)
    updated_at: str | None = None
    resources = _get_resources(request)
    if resources is not None and resources.redis_manager is not None:
        try:
            client = await resources.redis_manager.get_client()
            raw = await client.get(_DOM_GUARDRAILS_CONFIG_REDIS_KEY)
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    loaded = parsed.get("config")
                    if isinstance(loaded, dict):
                        config.update(loaded)
                        if "dom_guardrails_dom_enabled" not in config and "dom_guardrails_enabled" in config:
                            config["dom_guardrails_dom_enabled"] = bool(
                                config.get("dom_guardrails_enabled")
                            )
                        config = DomGuardrailsConfigPayload.model_validate(config).model_dump()
                    ts = parsed.get("updated_at")
                    if isinstance(ts, str) and ts.strip():
                        updated_at = ts
        except Exception:
            LOGGER.exception("Failed to load DOM guardrails config from Redis")
    return {"config": config, "updated_at": updated_at}


@router.put("/guardrails/config", summary="Update DOM guardrails configuration")
async def update_dom_guardrails_config(
    payload: DomGuardrailsConfigUpdatePayload,
    request: Request,
) -> dict[str, Any]:
    settings = _get_settings(request)
    merged = _default_dom_guardrails_config_payload(settings)
    merged.update(payload.config.model_dump())
    merged = DomGuardrailsConfigPayload.model_validate(merged).model_dump()
    runtime_config = _build_dom_guardrails_runtime_config(merged)
    updated_at = datetime.now(timezone.utc).isoformat()

    resources = _get_resources(request)
    if resources is not None and resources.guardrails is not None:
        resources.guardrails.set_config(runtime_config)

    command_service = _get_command_service(request, required=False)
    if command_service is not None and hasattr(command_service, "set_enabled"):
        try:
            command_service.set_enabled(bool(merged.get("dom_guardrails_intent_enabled", True)))
        except Exception:
            LOGGER.exception("Failed to apply intent-enabled flag to command service")

    if resources is not None and resources.redis_manager is not None:
        try:
            client = await resources.redis_manager.get_client()
            await client.set(
                _DOM_GUARDRAILS_CONFIG_REDIS_KEY,
                json.dumps({"config": merged, "updated_at": updated_at}, ensure_ascii=True),
            )
        except Exception:
            LOGGER.exception("Failed to persist DOM guardrails config to Redis")

    return {"config": merged, "updated_at": updated_at}


async def _watchlist_snapshot_payload(
    repository: WatchlistRepository,
) -> dict[str, Any]:
    groups = await repository.list_groups()
    return {"groups": [_serialize_watchlist_group(group) for group in groups]}


@router.get("/llm/config", summary="Fetch unified LLM provider configuration")
async def get_llm_provider_config(request: Request) -> dict[str, Any]:
    store = _get_llm_config_store(request, required=True)
    config = store.get_config()
    return {
        "config": _serialize_llm_provider_config(config),
        "updated_at": store.updated_at,
    }


@router.put("/llm/config", summary="Update unified LLM provider configuration")
async def update_llm_provider_config(
    payload: LlmProviderConfigUpdatePayload,
    request: Request,
) -> dict[str, Any]:
    store = _get_llm_config_store(request, required=True)
    provider_config_cls, _ = _require_local_llm_types()
    existing = store.get_config()
    raw_token = payload.config.token.strip()
    token = raw_token if raw_token else existing.token
    config = provider_config_cls(
        url=payload.config.url.strip(),
        token=token,
        model=payload.config.model.strip() or "gpt-4o-mini",
        timeout_seconds=max(int(payload.config.timeout_seconds), 1),
        is_new_session=bool(payload.config.is_new_session),
    )
    saved, updated_at = await store.save_config(config)
    return {"config": _serialize_llm_provider_config(saved), "updated_at": updated_at}


@router.post("/llm/healthz", summary="Probe upstream LLM provider health")
async def test_llm_provider_health(
    payload: LlmProviderHealthCheckRequest,
    request: Request,
) -> dict[str, Any]:
    service = _get_llm_service(request, required=True)
    provider_config_cls, _ = _require_local_llm_types()
    config = provider_config_cls(
        url=payload.config.url.strip(),
        token=payload.config.token.strip(),
        model="healthz",
        timeout_seconds=max(int(payload.config.timeout_seconds), 1),
        is_new_session=True,
    )
    return await service.check_health(config_override=config)


@router.get("/llm/templates", summary="List unified LLM prompt templates")
async def list_llm_templates(request: Request) -> dict[str, Any]:
    store = _get_llm_template_store(request, required=True)
    templates = store.list_templates()
    return {
        "templates": [_serialize_llm_template(entry) for entry in templates],
        "updated_at": store.updated_at,
    }


@router.put("/llm/templates", summary="Update unified LLM prompt templates")
async def update_llm_templates(
    payload: LlmPromptTemplateUpdatePayload,
    request: Request,
) -> dict[str, Any]:
    store = _get_llm_template_store(request, required=True)
    _, prompt_template_cls = _require_local_llm_types()
    now = datetime.now(timezone.utc).isoformat()
    templates: list[Any] = []
    for item in payload.templates:
        template = prompt_template_cls(
            id=item.id.strip(),
            module=item.module.strip().lower(),
            group=(item.group or "default").strip().lower() or "default",
            name=item.name.strip(),
            template=item.template,
            description=item.description,
            output_schema_hint=item.output_schema_hint,
            enabled=bool(item.enabled),
            updated_at=item.updated_at or now,
        )
        templates.append(template)
    saved, updated_at = await store.save_templates(templates)
    return {
        "templates": [_serialize_llm_template(entry) for entry in saved],
        "updated_at": updated_at,
    }


@router.get("/llm/logs", summary="List unified LLM request logs")
async def list_llm_logs(
    request: Request,
    limit: int = Query(20, ge=1, le=200),
    day: date | None = Query(
        None, description="Optional local date filter in YYYY-MM-DD format"
    ),
    module: str | None = Query(None, description="Optional module filter"),
    group: str | None = Query(None, description="Optional template group filter"),
    template_id: str | None = Query(None, description="Optional template id filter"),
) -> dict[str, Any]:
    store = _get_llm_log_store(request, required=True)
    selected_day = day or datetime.now().astimezone().date()
    entries = store.fetch_recent(
        limit=limit,
        day=selected_day,
        module=module,
        group=group,
        template_id=template_id,
    )
    return {
        "items": [_serialize_llm_log(entry) for entry in entries],
        "total": len(entries),
        "day": selected_day.isoformat(),
    }


@router.get("/llm/logs/{log_id}", summary="Fetch a unified LLM request log")
async def get_llm_log(log_id: str, request: Request) -> dict[str, Any]:
    store = _get_llm_log_store(request, required=True)
    entry = store.fetch_by_id(log_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="LLM log not found")
    return _serialize_llm_log(entry)


@router.post("/llm/run", summary="Run a unified LLM prompt")
async def run_llm_prompt(payload: LlmRunPayload, request: Request) -> dict[str, Any]:
    service = _get_llm_service(request, required=True)
    module = payload.module.strip().lower()
    if not module:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "module is required")
    result = await service.run(
        module=module,
        template_id=payload.template_id,
        variables=payload.variables,
        request_id=payload.request_id,
    )
    return {
        "ok": result.ok,
        "text": result.text,
        "json": result.json_payload,
        "error": result.error,
        "duration_ms": result.duration_ms,
        "model": result.model,
        "log_id": result.log_id,
    }


@router.get("/screener/ai/config", summary="Fetch Screener AI configuration")
async def get_screener_ai_config(request: Request) -> dict[str, Any]:
    llm_store = _get_llm_config_store(request, required=False)
    if llm_store is not None:
        config = llm_store.get_config()
        return {
            "config": {
                **_serialize_llm_provider_config(config),
                "attach_filter_list_file": False,
            },
            "updated_at": llm_store.updated_at,
        }
    store = _get_screener_ai_config_store(request, required=True)
    config = store.get_config()
    return {
        "config": _serialize_screener_ai_config(config),
        "updated_at": store.updated_at,
    }


@router.put("/screener/ai/config", summary="Update Screener AI configuration")
async def update_screener_ai_config(
    payload: ScreenerAiConfigUpdatePayload,
    request: Request,
) -> dict[str, Any]:
    llm_store = _get_llm_config_store(request, required=False)
    if llm_store is not None:
        provider_config_cls, _ = _require_local_llm_types()
        existing = llm_store.get_config()
        raw_token = payload.config.token.strip()
        token = raw_token if raw_token else existing.token
        config = provider_config_cls(
            url=payload.config.url.strip(),
            token=token,
            model=payload.config.model.strip() or "gpt-4o-mini",
            timeout_seconds=max(int(payload.config.timeout_seconds), 1),
            is_new_session=bool(payload.config.is_new_session),
        )
        saved, updated_at = await llm_store.save_config(config)
        return {
            "config": {
                **_serialize_llm_provider_config(saved),
                "attach_filter_list_file": bool(payload.config.attach_filter_list_file),
            },
            "updated_at": updated_at,
        }
    store = _get_screener_ai_config_store(request, required=True)
    existing = store.get_config()
    raw_token = payload.config.token.strip()
    token = raw_token if raw_token else existing.token
    config = ScreenerAiConfig(
        url=payload.config.url.strip(),
        token=token,
        model=payload.config.model.strip() or "gpt-4",
        timeout_seconds=max(int(payload.config.timeout_seconds), 1),
        is_new_session=bool(payload.config.is_new_session),
        attach_filter_list_file=bool(payload.config.attach_filter_list_file),
    )
    saved, updated_at = await store.save_config(config)
    return {"config": _serialize_screener_ai_config(saved), "updated_at": updated_at}


@router.get("/screener/ai/logs", summary="List recent Screener AI request logs")
async def list_screener_ai_logs(
    request: Request,
    limit: int = Query(10, ge=1, le=50),
    day: date | None = Query(
        None, description="Optional local date filter in YYYY-MM-DD format"
    ),
) -> dict[str, Any]:
    llm_log_store = _get_llm_log_store(request, required=False)
    if llm_log_store is not None:
        selected_day = day or datetime.now().astimezone().date()
        entries = llm_log_store.fetch_recent(
            limit=limit,
            day=selected_day,
            module="screener",
        )
        return {
            "items": [_serialize_llm_log(entry) for entry in entries],
            "total": len(entries),
            "day": selected_day.isoformat(),
        }
    store = _get_screener_ai_log_store(request, required=True)
    selected_day = day or datetime.now().astimezone().date()
    entries = store.fetch_recent(limit=limit, day=selected_day)
    return {
        "items": [_serialize_screener_ai_log(entry) for entry in entries],
        "total": len(entries),
        "day": selected_day.isoformat(),
    }


@router.post(
    "/screener/ai/generate",
    summary="Generate Screener filters from natural language with AI",
    response_class=StreamingResponse,
)
async def generate_screener_ai_conditions(
    payload: ScreenerAiGeneratePayload,
    request: Request,
) -> StreamingResponse:
    llm_service = _get_llm_service(request, required=False)
    if llm_service is not None:
        user_input = payload.user_input.strip()
        if not user_input:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "User input is required")
        metadata_payload: dict[str, Any] = {}
        screener_service = _get_screener_service(request, required=False)
        if screener_service is not None:
            try:
                metadata_payload = dict(await screener_service.get_metadata())
            except Exception:
                metadata_payload = {}

        async def _llm_iterator() -> AsyncIterator[bytes]:
            context_attachment = {
                "name": "screener_context.json",
                "mime_type": "application/json",
                "content": json.dumps(
                    {
                        "currentProfile": payload.current_profile or {},
                        "filterDefinitions": metadata_payload.get("filterDefinitions", []),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                ),
            }
            result = await llm_service.run(
                module="screener",
                variables={
                    "user_input": user_input,
                    "files": [context_attachment],
                },
            )
            if result.ok:
                if result.text:
                    yield f"{json.dumps({'type': 'delta', 'content': result.text}, ensure_ascii=False)}\n".encode("utf-8")
                conditions = result.json_payload if isinstance(result.json_payload, Mapping) else None
                yield f"{json.dumps({'type': 'result', 'raw_text': result.text or '', 'conditions': conditions}, ensure_ascii=False)}\n".encode("utf-8")
            else:
                yield f"{json.dumps({'type': 'error', 'message': result.error or 'Screener AI failed'}, ensure_ascii=False)}\n".encode("utf-8")

        return StreamingResponse(_llm_iterator(), media_type="application/x-ndjson")

    service = _get_screener_ai_service(request, required=True)
    config_store = _get_screener_ai_config_store(request, required=True)
    user_input = payload.user_input.strip()
    if not user_input:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User input is required")
    if not config_store.get_config().url:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Screener AI URL is not configured"
        )

    async def _iterator() -> AsyncIterator[bytes]:
        async for event in service.stream_generate(
            user_input=user_input,
            images=payload.images,
            current_profile=payload.current_profile,
        ):
            line = json.dumps(event, ensure_ascii=False)
            yield f"{line}\n".encode("utf-8")

    return StreamingResponse(_iterator(), media_type="application/x-ndjson")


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
    screener_profile: dict[str, Any] | None = Field(
        None, description="Screener profile payload for IB scanner integrations"
    )
    screener_schedule: dict[str, Any] | None = Field(
        None, description="Scheduling metadata for screener runs"
    )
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
            screener_profile=self.screener_profile,
            screener_schedule=self.screener_schedule,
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


class StrategyModelTelemetry(BaseModel):
    model_version: str = Field(..., serialization_alias="modelVersion")
    call_count: int = Field(..., serialization_alias="callCount")
    success_count: int = Field(..., serialization_alias="successCount")
    failure_count: int = Field(..., serialization_alias="failureCount")
    open_count: int = Field(..., serialization_alias="openCount")
    total_pnl: float = Field(..., serialization_alias="totalPnl")
    avg_return_rate: float | None = Field(
        default=None, serialization_alias="avgReturnRate"
    )
    win_rate: float | None = Field(default=None, serialization_alias="winRate")


class StrategyIntentPayload(BaseModel):
    intent: str = Field(..., description="Intent command, e.g. PAUSE_ENTRY/RESUME_ENTRY/FLATTEN")
    params: dict[str, Any] = Field(default_factory=dict, description="Command parameters")
    actor: dict[str, Any] = Field(default_factory=dict, description="Actor metadata for audit trail")
    command_id: str | None = Field(default=None, description="Optional external command id")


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

    if getattr(template, "is_kline_strategy", False) or getattr(template, "data_feed_mode", None) == "kline":
        is_kline = getattr(template, "is_kline_strategy", None)
        if is_kline is not None:
            payload["is_kline_strategy"] = is_kline
        data_feed_mode = getattr(template, "data_feed_mode", None)
        if data_feed_mode is not None:
            payload["data_feed_mode"] = data_feed_mode


def _serialize_strategy_config(
    config: StrategyConfigModel, registry: StrategyRegistry | None = None
) -> dict[str, Any]:
    parameters = dict(config.parameters or {})
    secondary_symbol = None
    if isinstance(config.secondary_symbol, str) and config.secondary_symbol.strip():
        secondary_symbol = config.secondary_symbol.strip()
    else:
        raw_secondary = parameters.get("secondary_symbol")
        if isinstance(raw_secondary, str) and raw_secondary.strip():
            secondary_symbol = raw_secondary.strip()
        else:
            raw_secondary = parameters.get("symbol2")
            if isinstance(raw_secondary, str) and raw_secondary.strip():
                secondary_symbol = raw_secondary.strip()

    payload = {
        "id": config.id,
        "name": config.title,
        "strategy_type": config.strategy_type,
        "title": config.title,
        "description": config.description,
        "file_path": config.file_path,
        "enabled": config.enabled,
        "parameters": parameters,
        "schedule": _serialize_schedule_model(config.schedule),
        "screener_profile": dict(config.screener_profile)
        if config.screener_profile is not None
        else None,
        "screener_schedule": dict(config.screener_schedule)
        if config.screener_schedule is not None
        else None,
        "strategy_origin": config.strategy_origin,
        "primary_symbol": config.primary_symbol,
        "secondary_symbol": secondary_symbol,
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


_COMPACT_PARAMETER_NAMES = {
    "interval",
    "intervals",
    "timeframe",
    "bar_timeframe",
    "bar_minutes",
    "barminutes",
    "intervalseconds",
    "interval_seconds",
}


def _compact_parameters(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    compact: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        raw_name = item.get("name") or item.get("key") or item.get("id")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = raw_name.strip()
        normalized = name.replace("-", "_").lower()
        if normalized not in _COMPACT_PARAMETER_NAMES:
            continue
        entry: dict[str, Any] = {"name": name}
        for key in ("value", "current", "default", "label", "type"):
            if key in item:
                entry[key] = item.get(key)
        compact.append(entry)
    return compact or None


def _compact_scalar_mapping(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    compact: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        if item is None or isinstance(item, (str, int, float, bool)):
            compact[key] = item
    return compact or None


def _compact_strategy_payload(payload: Mapping[str, Any], *, sections: set[str]) -> dict[str, Any]:
    keys = (
        "id",
        "db_id",
        "strategy_id",
        "name",
        "title",
        "enabled",
        "active",
        "state",
        "mode",
        "strategy_type",
        "template",
        "symbol",
        "primary_symbol",
        "secondary_symbol",
        "instrument",
        "data_source",
        "data_feed_mode",
        "is_kline_strategy",
        "strategy_origin",
        "updated_at",
        "metrics_updated_at",
        "trigger_count",
        "last_triggered_at",
        "spec_deployment_id",
        "spec_package_key",
        "spec_version_label",
    )
    compact = {key: payload.get(key) for key in keys if key in payload}
    if "metrics" in sections:
        metrics = _compact_scalar_mapping(payload.get("metrics"))
        if metrics is not None:
            compact["metrics"] = metrics
    if "summary" in sections:
        performance = payload.get("performance")
        if isinstance(performance, Mapping):
            summary = _compact_scalar_mapping(performance.get("summary"))
            if summary is not None:
                compact["performance"] = {
                    "period": performance.get("period") or "day",
                    "summary": summary,
                }
    if payload.get("screener_profile") is not None:
        compact["screener_profile"] = {"enabled": True}
    if payload.get("screener_schedule") is not None:
        compact["screener_schedule"] = {"enabled": True}
    return compact


def _serialize_screener_result(
    record: ScreenerResultRecord,
    *,
    symbols: list[ScreenerResultSymbolRecord] | None = None,
) -> dict[str, Any]:
    payload = {
        "id": record.id,
        "strategy_id": record.strategy_ref_id,
        "run_id": record.run_id,
        "run_at": _isoformat(record.run_at),
        "trading_date": record.trading_date.isoformat(),
        "screener_profile": dict(record.screener_profile or {}),
        "screener_schedule": dict(record.screener_schedule or {}),
        "created_at": _isoformat(record.created_at),
        "updated_at": _isoformat(record.updated_at),
    }
    if symbols is not None:
        payload["symbols"] = [
            {
                "id": symbol.id,
                "symbol": symbol.symbol,
                "rank": symbol.rank,
                "metadata": dict(symbol.metadata or {}),
                "open_price": symbol.open_price,
                "close_price": symbol.close_price,
                "return_rate": symbol.return_rate,
                "created_at": _isoformat(symbol.created_at),
                "updated_at": _isoformat(symbol.updated_at),
            }
            for symbol in symbols
        ]
    return payload


def _serialize_screener_run_summary(summary: ScreenerRunSummary) -> dict[str, Any]:
    return {
        "run_id": summary.run_id,
        "strategy_id": summary.strategy_id,
        "run_at": _isoformat(summary.run_at),
        "trading_date": summary.trading_date.isoformat(),
        "result_count": summary.result_count,
        "symbols": list(summary.symbols),
    }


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
    return StrategyConfigModel(
        strategy_type=strategy_type,
        title=title,
        description=description,
        enabled=strategy.enabled,
        parameters=_snapshot_parameters(strategy),
        schedule=_snapshot_schedule(strategy),
        screener_profile=None,
        screener_schedule=None,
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


def _get_registry(request: Request) -> StrategyRegistry:
    registry = getattr(request.app.state, "strategy_registry", None)
    if registry is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Strategy registry unavailable")
    return registry


def _get_resources(request: Request) -> StrategyServiceResources | None:
    return getattr(request.app.state, "strategy_resources", None)


def _resolve_registry(request: Request, *, refresh: bool = True) -> StrategyRegistry:
    resources = _get_resources(request)
    if resources is not None:
        global _REGISTRY_REFRESHED_AT
        if refresh:
            now = time.monotonic()
            if (
                _REGISTRY_REFRESHED_AT is None
                or (now - _REGISTRY_REFRESHED_AT) >= _REGISTRY_REFRESH_INTERVAL_SECONDS
            ):
                resources.refresh_templates()
                _REGISTRY_REFRESHED_AT = now
        return resources.registry
    return _get_registry(request)


def _ensure_screener_template(registry: StrategyRegistry, strategy_type: str | None) -> None:
    if strategy_type != "screener":
        return
    if registry.get_template("screener") is not None:
        return
    LOGGER.warning(
        "Screener strategy template is unavailable or failed source validation",
        extra={"event": "strategy.template.unavailable", "strategy_type": "screener"},
    )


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
            status.HTTP_503_SERVICE_UNAVAILABLE, "Performance service unavailable"
        )
    return service


def _get_runtime_telemetry(request: Request) -> DomRuntimeTelemetryService | None:
    return getattr(request.app.state, "strategy_runtime_telemetry", None)


def _emit_audit_event(
    request: Request,
    *,
    event_name: str,
    stage: str,
    level: str = "info",
    strategy_id: str | int | None = None,
    symbols: Sequence[str] | None = None,
    params: Mapping[str, Any] | None = None,
) -> None:
    reporter = getattr(request.app.state, "audit_reporter", None)
    if reporter is None or not getattr(reporter, "enabled", False):
        return
    try:
        request_id = getattr(request.state, "request_id", None)
        correlation_id = (
            request.headers.get("x-request-id")
            or request.headers.get("x-correlation-id")
            or (str(request_id) if request_id else None)
        )
        reporter.emit_nowait(
            event_name=event_name,
            stage=stage,
            level=level,
            correlation_id=correlation_id,
            strategy_id=(str(strategy_id) if strategy_id is not None else None),
            symbols=list(symbols or []),
            params={
                "request_id": str(request_id) if request_id else None,
                **dict(params or {}),
            },
        )
    except Exception:
        LOGGER.debug("Failed to emit strategy audit event '%s'", event_name, exc_info=True)


def _get_command_service(request: Request, *, required: bool = True) -> StrategyCommandService | None:
    service = getattr(request.app.state, "strategy_command_service", None)
    if service is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Strategy command service unavailable"
        )
    return service


def _assert_intent_authorized(
    request: Request,
    user: AuthenticatedUser,
    intent: str,
) -> None:
    settings = getattr(request.app.state, "strategy_settings", None)
    trader_roles = set(getattr(settings, "intent_trader_roles", ("trader", "trader_admin", "admin")))
    admin_roles = set(getattr(settings, "intent_admin_roles", ("trader_admin", "admin")))
    user_roles = set(user.roles or ())
    if not user_roles.intersection(trader_roles):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="Insufficient role to execute strategy intents",
        )
    admin_only = {"FLATTEN", "LOCKOUT", "SET_COOLDOWN", "RESET"}
    if intent in admin_only and not user_roles.intersection(admin_roles):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=f"Intent '{intent}' requires elevated role",
        )


def _get_repository(request: Request) -> StrategyRepository | None:
    return getattr(request.app.state, "strategy_repository", None)


def _get_runtime_simulation_repository(request: Request) -> Any | None:
    resources = getattr(request.app.state, "strategy_resources", None)
    repository = getattr(resources, "runtime_simulation_repository", None)
    if repository is not None:
        return repository
    return getattr(request.app.state, "strategy_runtime_simulation_repository", None)


def _get_screener_repository(request: Request) -> ScreenerResultRepository | None:
    return getattr(request.app.state, "screener_repository", None)


def _get_watchlist_repository(
    request: Request, *, required: bool = False
) -> WatchlistRepository | None:
    repository = getattr(request.app.state, "watchlist_repository", None)
    if repository is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Watchlist repository unavailable"
        )
    return repository


def _get_screener_ai_config_store(
    request: Request, *, required: bool = False
) -> ScreenerAiConfigStore | None:
    store = getattr(request.app.state, "screener_ai_config_store", None)
    if store is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Screener AI config store unavailable"
        )
    return store


def _get_screener_ai_log_store(
    request: Request, *, required: bool = False
) -> ScreenerAiLogStore | None:
    store = getattr(request.app.state, "screener_ai_log_store", None)
    if store is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Screener AI log store unavailable"
        )
    return store


def _get_screener_ai_service(
    request: Request, *, required: bool = False
) -> ScreenerAiGenerationService | None:
    service = getattr(request.app.state, "screener_ai_service", None)
    if service is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Screener AI service unavailable"
        )
    return service


def _get_llm_config_store(request: Request, *, required: bool = False):
    store = getattr(request.app.state, "llm_config_store", None)
    if store is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "LLM config store unavailable"
        )
    return store


def _get_llm_template_store(request: Request, *, required: bool = False):
    store = getattr(request.app.state, "llm_template_store", None)
    if store is None and required:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "LLM template store unavailable"
        )
    return store


def _get_llm_log_store(
    request: Request, *, required: bool = False
) -> LlmLogStore | None:
    if LlmLogStore is None or resolve_llm_log_path is None:
        if required:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "LLM log store unavailable"
            )
        return None
    store = getattr(request.app.state, "llm_log_store", None)
    if store is None:
        try:
            store = LlmLogStore(resolve_llm_log_path())
        except Exception:
            LOGGER.exception("Failed to initialize LLM log store lazily")
            if required:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE, "LLM log store unavailable"
                ) from None
            return None
        setattr(request.app.state, "llm_log_store", store)
    return store


def _get_llm_service(request: Request, *, required: bool = False) -> LlmService | None:
    service = getattr(request.app.state, "llm_service", None)
    if service is None and required:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "LLM service unavailable")
    return service


def _require_local_llm_types() -> tuple[type[Any], type[Any]]:
    if LlmProviderConfig is None or LlmPromptTemplate is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Local LLM support unavailable")
    return LlmProviderConfig, LlmPromptTemplate


def _get_feedback_repository(request: Request) -> StrategyFeedbackRepository | None:
    resources = getattr(request.app.state, "strategy_resources", None)
    if resources is not None:
        repository = getattr(resources, "feedback_repository", None)
        if repository is not None:
            return repository
    return getattr(request.app.state, "strategy_feedback_repository", None)


def _get_screener_service(request: Request, *, required: bool = False) -> ScreenerService | None:
    service = getattr(request.app.state, "screener_service", None)
    if service is None and required:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Screener service unavailable")
    return service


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
        validation = validate_strategy_file(path, module)
        if not validation.valid or not source_matches_validation(validation):
            continue
        metadata = _resolve_strategy_file_metadata(
            module, relative, package, source_path=path
        )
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
        return _resolve_strategy_file_metadata(
            module, relative, package, source_path=root / relative
        )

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


def _describe_runtime_strategy(
    strategy: BaseStrategy | None, name: str, identifier: int | None
) -> dict[str, Any] | None:
    if strategy is None:
        return None
    try:
        payload = dict(strategy.describe())
    except Exception:
        LOGGER.exception("Failed to describe strategy '%s'", name)
        fallback = {
            "name": name,
            "active": getattr(strategy, "active", False),
            "enabled": getattr(strategy, "enabled", False),
            "description": getattr(strategy, "description", ""),
        }
        if identifier is not None:
            fallback["id"] = identifier
        return fallback
    payload.setdefault("name", name)
    if identifier is not None:
        payload["id"] = identifier
    try:
            streams = _resolve_strategy_streams(strategy)
            is_flag_missing = "is_kline_strategy" not in payload or payload.get("is_kline_strategy") is None
            mode_missing = "data_feed_mode" not in payload or payload.get("data_feed_mode") is None
            if ("bar" in streams) and ("dom" not in streams):
                payload["data_feed_mode"] = "kline"
                payload["is_kline_strategy"] = True
            elif ("dom" in streams) and ("bar" not in streams):
                payload["data_feed_mode"] = "dom"
                payload["is_kline_strategy"] = False
            elif is_flag_missing or mode_missing:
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


def _strategy_schedule_state(
    strategy: BaseStrategy,
    *,
    moment: datetime | None = None,
) -> dict[str, Any]:
    if bool(getattr(strategy, "is_screener", False)) or getattr(strategy, "strategy_type", None) == "screener":
        return {
            "is_market_open": None,
            "is_available_now": True,
            "next_open_at": None,
        }
    runtime_config = getattr(strategy, "runtime_config", None)
    schedule = getattr(runtime_config, "schedule", None)
    now = moment or datetime.now(timezone.utc)
    symbol = (
        getattr(strategy, "symbol", None)
        or getattr(runtime_config, "primary_symbol", None)
    )
    exchange = (
        getattr(strategy, "exchange", None)
        or getattr(runtime_config, "primary_exchange", None)
    )
    sec_type = (
        getattr(strategy, "sec_type", None)
        or getattr(runtime_config, "primary_sec_type", None)
    )

    if schedule is None:
        return {
            "is_market_open": None,
            "is_available_now": None,
            "next_open_at": None,
        }

    market_open = bool(
        schedule.is_market_open(
            now,
            symbol=symbol,
            exchange=exchange,
            sec_type=sec_type,
        )
    )
    available_now = bool(
        runtime_config.is_available(
            now,
            symbol=symbol,
            exchange=exchange,
            sec_type=sec_type,
        )
    )
    next_open_at: str | None = None
    if not available_now:
        next_active = schedule.next_active_at(
            now,
            symbol=symbol,
            exchange=exchange,
            sec_type=sec_type,
        )
        if next_active is not None:
            if next_active.tzinfo is None:
                next_active = next_active.replace(tzinfo=timezone.utc)
            next_open_at = next_active.astimezone(timezone.utc).isoformat()

    return {
        "is_market_open": market_open,
        "is_available_now": available_now,
        "next_open_at": next_open_at,
    }


def _normalise_strategy_key(value: Any) -> str | None:
    normalised = normalize_strategy_identifier(value)
    if normalised is not None:
        return str(normalised)
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _canonical_symbol(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    token = value.strip().upper()
    return token or None


def _canonical_timeframe(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    token = value.strip().lower()
    if not token:
        return None
    if token.startswith("bar_"):
        token = token[4:]
    return token or None


def _timeframe_expected_gap_seconds(timeframe: str | None) -> float | None:
    canonical = _canonical_timeframe(timeframe)
    if canonical is None:
        return None
    match = re.fullmatch(r"(\d+)([smhdw])", canonical)
    if match is None:
        return None
    magnitude = int(match.group(1))
    unit = match.group(2)
    multiplier = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
    }.get(unit)
    if multiplier is None:
        return None
    return float(magnitude * multiplier)


def _resolve_mapping_entry(
    payload: Mapping[str, Any] | None, candidates: Sequence[str]
) -> tuple[str | None, Mapping[str, Any] | None]:
    if not isinstance(payload, Mapping):
        return None, None
    for candidate in candidates:
        if candidate in payload and isinstance(payload.get(candidate), Mapping):
            return candidate, payload.get(candidate)  # type: ignore[return-value]
    for raw_key, raw_value in payload.items():
        if not isinstance(raw_value, Mapping):
            continue
        normalised_key = _normalise_strategy_key(raw_key)
        if normalised_key and normalised_key in candidates:
            return str(raw_key), raw_value
    return None, None


def _normalise_target_streams(value: Any) -> list[str]:
    if isinstance(value, str):
        token = value.strip().lower()
        return [token] if token else []
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        streams: list[str] = []
        for item in value:
            if not isinstance(item, str):
                item = str(item)
            token = item.strip().lower()
            if token and token not in streams:
                streams.append(token)
        return streams
    return []


def _normalise_subscription_entries(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    entries: list[Mapping[str, Any]] = []
    for item in value:
        if isinstance(item, Mapping):
            entries.append(item)
    return entries


def _latest_subscription_activity(
    subscription: Mapping[str, Any] | None,
    *,
    timeframe_key: str | None,
) -> tuple[str | None, str | None]:
    if not isinstance(subscription, Mapping):
        return None, None

    bar_subscribers = subscription.get("bar_subscribers")
    if not isinstance(bar_subscribers, Sequence) or isinstance(
        bar_subscribers, (str, bytes, bytearray)
    ):
        return None, None

    latest_pushed_at: datetime | None = None
    latest_data_timestamp: str | None = None
    latest_refreshed_at: str | None = None

    def _entry_timeframe(entry: Mapping[str, Any]) -> str | None:
        candidate = entry.get("timeframe")
        if isinstance(candidate, str) and candidate.strip():
            return _canonical_timeframe(candidate)
        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            candidate = metadata.get("timeframe") or metadata.get("bar_timeframe")
            if isinstance(candidate, str) and candidate.strip():
                return _canonical_timeframe(candidate)
        attachments = entry.get("attachments")
        if isinstance(attachments, Sequence) and not isinstance(
            attachments, (str, bytes, bytearray)
        ):
            for attachment in attachments:
                if not isinstance(attachment, Mapping):
                    continue
                candidate = attachment.get("timeframe") or attachment.get("bar_timeframe")
                if isinstance(candidate, str) and candidate.strip():
                    return _canonical_timeframe(candidate)
                attachment_metadata = attachment.get("metadata")
                if isinstance(attachment_metadata, Mapping):
                    candidate = attachment_metadata.get("timeframe") or attachment_metadata.get(
                        "bar_timeframe"
                    )
                    if isinstance(candidate, str) and candidate.strip():
                        return _canonical_timeframe(candidate)
        return None

    for entry in bar_subscribers:
        if not isinstance(entry, Mapping):
            continue
        entry_timeframe = _entry_timeframe(entry)
        if timeframe_key and entry_timeframe and entry_timeframe != timeframe_key:
            continue
        for value in (
            entry.get("pushed_at"),
            entry.get("last_data_timestamp"),
            entry.get("subscribed_at"),
        ):
            parsed = _parse_iso_timestamp(value)
            if parsed is None:
                continue
            if latest_pushed_at is None or parsed > latest_pushed_at:
                latest_pushed_at = parsed
                if isinstance(entry.get("last_data_timestamp"), str):
                    latest_data_timestamp = entry.get("last_data_timestamp")
                elif isinstance(value, str):
                    latest_data_timestamp = value
                if isinstance(entry.get("pushed_at"), str):
                    latest_refreshed_at = entry.get("pushed_at")
                elif isinstance(value, str):
                    latest_refreshed_at = value
            break

    if latest_pushed_at is None:
        return None, None
    return latest_data_timestamp or latest_pushed_at.isoformat(), (
        latest_refreshed_at or latest_pushed_at.isoformat()
    )


def _build_runtime_market_data_view(
    resources: StrategyServiceResources | None,
    *,
    record: StrategyRecord,
    runtime_name: str,
    strategy: BaseStrategy | None,
) -> dict[str, Any] | None:
    if resources is None:
        return None
    try:
        snapshot = resources.get_latest_market_data_snapshot()
    except Exception:
        LOGGER.debug("Failed to fetch market-data snapshot from resources", exc_info=True)
        return None
    if not isinstance(snapshot, Mapping):
        return None

    candidate_keys: list[str] = []
    for raw in (
        record.id,
        record.name,
        runtime_name,
        getattr(record, "title", None),
        getattr(strategy, "identifier", None) if strategy is not None else None,
        getattr(strategy, "name", None) if strategy is not None else None,
    ):
        key = _normalise_strategy_key(raw)
        if key and key not in candidate_keys:
            candidate_keys.append(key)
    if not candidate_keys:
        return None

    strategies_payload = snapshot.get("strategies")
    resolved_key, strategy_snapshot = _resolve_mapping_entry(
        strategies_payload if isinstance(strategies_payload, Mapping) else None,
        candidate_keys,
    )
    if strategy_snapshot is None:
        return {
            "strategy_id": record.id,
            "name": runtime_name,
            "resolved_key": candidate_keys[0],
            "updated_at": snapshot.get("timestamp"),
            "targets": [],
            "health": {},
        }

    health_payload = snapshot.get("health")
    _, health_snapshot = _resolve_mapping_entry(
        health_payload if isinstance(health_payload, Mapping) else None,
        candidate_keys,
    )
    health_snapshot = dict(health_snapshot or {})
    missing_streams = _normalise_target_streams(health_snapshot.get("missing_streams"))

    telemetry_payload = snapshot.get("telemetry")
    _, telemetry_snapshot = _resolve_mapping_entry(
        telemetry_payload if isinstance(telemetry_payload, Mapping) else None,
        candidate_keys,
    )
    telemetry_snapshot = dict(telemetry_snapshot or {})
    data_pushes = telemetry_snapshot.get("data_pushes")
    data_push_mapping = (
        dict(data_pushes) if isinstance(data_pushes, Mapping) else {}
    )
    data_push_fallback = (
        dict(telemetry_snapshot.get("data_push"))
        if isinstance(telemetry_snapshot.get("data_push"), Mapping)
        else {}
    )

    subscription_entries = _normalise_subscription_entries(snapshot.get("subscriptions"))
    candidate_strategy_tokens = {
        token for token in (
            _normalise_strategy_key(record.id),
            _normalise_strategy_key(record.name),
            _normalise_strategy_key(runtime_name),
            _normalise_strategy_key(resolved_key),
        ) if token
    }
    relevant_subscriptions: list[Mapping[str, Any]] = []
    for subscription in subscription_entries:
        strategy_ids = subscription.get("strategy_ids")
        if isinstance(strategy_ids, Sequence) and not isinstance(strategy_ids, (str, bytes, bytearray)):
            normalized_ids = {
                key for key in (_normalise_strategy_key(item) for item in strategy_ids) if key
            }
            if candidate_strategy_tokens.intersection(normalized_ids):
                relevant_subscriptions.append(subscription)

    raw_targets = strategy_snapshot.get("targets")
    targets_payload: list[Mapping[str, Any]] = []
    if isinstance(raw_targets, list):
        for item in raw_targets:
            if isinstance(item, Mapping):
                targets_payload.append(item)
    if not targets_payload:
        fallback_targets: list[dict[str, Any]] = []
        primary_symbol = strategy_snapshot.get("primary_symbol") or strategy_snapshot.get("symbol")
        primary_timeframe = strategy_snapshot.get("primary_timeframe") or strategy_snapshot.get(
            "timeframe"
        )
        if primary_symbol is not None:
            fallback_targets.append(
                {
                    "role": "primary",
                    "symbol": primary_symbol,
                    "timeframe": primary_timeframe,
                    "streams": strategy_snapshot.get("streams"),
                    "channels": strategy_snapshot.get("channels"),
                    "active": strategy_snapshot.get("active"),
                }
            )
        secondary_symbol = strategy_snapshot.get("secondary_symbol")
        secondary_timeframe = strategy_snapshot.get("secondary_timeframe")
        if secondary_symbol is not None:
            fallback_targets.append(
                {
                    "role": "secondary",
                    "symbol": secondary_symbol,
                    "timeframe": secondary_timeframe,
                    "streams": ["bar"],
                    "channels": {},
                    "active": strategy_snapshot.get("active"),
                }
            )
        targets_payload = fallback_targets

    # Ensure configured pair symbols are still visible even when coordinator
    # currently tracks only a partial set due transient ensure failures.
    existing_target_keys: set[tuple[str, str | None]] = set()
    for item in targets_payload:
        if not isinstance(item, Mapping):
            continue
        existing_target_keys.add(
            (
                _canonical_symbol(item.get("symbol")) or "",
                _canonical_timeframe(item.get("timeframe")),
            )
        )

    record_primary_symbol = getattr(record, "primary_symbol", None)
    if not isinstance(record_primary_symbol, str) or not record_primary_symbol.strip():
        fallback_symbol = getattr(record, "symbol", None)
        record_primary_symbol = fallback_symbol if isinstance(fallback_symbol, str) else None
    record_secondary_symbol = getattr(record, "secondary_symbol", None)
    if not isinstance(record_secondary_symbol, str):
        record_secondary_symbol = None

    record_primary_timeframe = getattr(record, "bar_timeframe", None)
    if not isinstance(record_primary_timeframe, str) or not record_primary_timeframe.strip():
        fallback_primary_tf = getattr(record, "timeframe", None)
        record_primary_timeframe = (
            fallback_primary_tf
            if isinstance(fallback_primary_tf, str) and fallback_primary_tf.strip()
            else None
        )
    record_secondary_timeframe = getattr(record, "bar_timeframe2", None)
    if not isinstance(record_secondary_timeframe, str) or not record_secondary_timeframe.strip():
        fallback_secondary_tf = getattr(record, "timeframe2", None)
        record_secondary_timeframe = (
            fallback_secondary_tf
            if isinstance(fallback_secondary_tf, str) and fallback_secondary_tf.strip()
            else None
        )

    configured_targets: list[tuple[str | None, str | None, str]] = []
    primary_symbol_value = _canonical_symbol(record_primary_symbol)
    primary_timeframe_value = _canonical_timeframe(record_primary_timeframe)
    if primary_symbol_value and primary_timeframe_value:
        configured_targets.append(
            (
                primary_symbol_value,
                primary_timeframe_value,
                "primary",
            )
        )
    secondary_symbol_value = _canonical_symbol(record_secondary_symbol)
    secondary_timeframe_value = _canonical_timeframe(record_secondary_timeframe)
    if secondary_symbol_value and secondary_timeframe_value:
        configured_targets.append(
            (
                secondary_symbol_value,
                secondary_timeframe_value,
                "secondary",
            )
        )
    for symbol_value, timeframe_value, role_value in configured_targets:
        if not symbol_value:
            continue
        key = (symbol_value, timeframe_value)
        if key in existing_target_keys:
            continue
        targets_payload.append(
            {
                "role": role_value,
                "symbol": symbol_value,
                "timeframe": timeframe_value,
                "streams": ["bar"],
                "channels": {},
                "active": True,
                "expected_only": True,
            }
        )
        existing_target_keys.add(key)

    telemetry_subscriptions = telemetry_snapshot.get("subscriptions")
    if isinstance(telemetry_subscriptions, Sequence) and not isinstance(
        telemetry_subscriptions, (str, bytes, bytearray)
    ):
        for index, item in enumerate(telemetry_subscriptions):
            if not isinstance(item, Mapping):
                continue
            symbol_value = _canonical_symbol(item.get("symbol"))
            if not symbol_value:
                continue
            timeframe_value = _canonical_timeframe(
                item.get("interval") or item.get("timeframe")
            )
            key = (symbol_value, timeframe_value)
            if key in existing_target_keys:
                continue
            targets_payload.append(
                {
                    "role": f"telemetry_{index}",
                    "symbol": symbol_value,
                    "timeframe": timeframe_value,
                    "streams": ["bar"],
                    "channels": {},
                    "active": True,
                    "expected_only": True,
                }
            )
            existing_target_keys.add(key)

    if relevant_subscriptions:
        for subscription in relevant_subscriptions:
            sub_symbol = _canonical_symbol(subscription.get("symbol"))
            if not sub_symbol:
                continue
            sub_timeframe = _canonical_timeframe(
                subscription.get("timeframe") or subscription.get("interval")
            )
            key = (sub_symbol, sub_timeframe)
            if key in existing_target_keys:
                continue
            targets_payload.append(
                {
                    "role": f"inferred_{len(targets_payload)}",
                    "symbol": sub_symbol,
                    "timeframe": sub_timeframe,
                    "streams": subscription.get("streams"),
                    "channels": subscription.get("channels"),
                    "active": True,
                }
            )
            existing_target_keys.add(key)

    now_utc = datetime.now(timezone.utc)
    targets: list[dict[str, Any]] = []
    for index, target_entry in enumerate(targets_payload):
        role_value = target_entry.get("role")
        role = (
            role_value.strip().lower()
            if isinstance(role_value, str) and role_value.strip()
            else ("primary" if index == 0 else f"secondary_{index}")
        )
        symbol = _canonical_symbol(target_entry.get("symbol"))
        timeframe_raw = target_entry.get("timeframe")
        timeframe = timeframe_raw.strip() if isinstance(timeframe_raw, str) else (
            str(timeframe_raw) if timeframe_raw is not None else None
        )
        timeframe_key = _canonical_timeframe(timeframe)
        streams = _normalise_target_streams(target_entry.get("streams"))
        channels = (
            dict(target_entry.get("channels"))
            if isinstance(target_entry.get("channels"), Mapping)
            else {}
        )
        active = bool(target_entry.get("active", True))

        matched_subscription: Mapping[str, Any] | None = None
        fallback_subscription: Mapping[str, Any] | None = None
        for subscription in subscription_entries:
            subscription_symbol = _canonical_symbol(subscription.get("symbol"))
            if symbol and subscription_symbol and symbol != subscription_symbol:
                continue
            subscription_timeframe = _canonical_timeframe(
                subscription.get("timeframe") or subscription.get("interval")
            )
            if timeframe_key:
                if subscription_timeframe == timeframe_key:
                    matched_subscription = subscription
                    break
                if subscription_timeframe is None and fallback_subscription is None:
                    fallback_subscription = subscription
                continue
            matched_subscription = subscription
            break
        if matched_subscription is None and fallback_subscription is not None:
            matched_subscription = fallback_subscription

        def _select_symbol_data_push() -> Mapping[str, Any] | None:
            def _matches_target(push_entry: Mapping[str, Any]) -> bool:
                push_symbol = _canonical_symbol(push_entry.get("symbol"))
                if symbol and push_symbol and push_symbol != symbol:
                    return False
                if timeframe_key:
                    push_timeframe = _canonical_timeframe(
                        push_entry.get("interval") or push_entry.get("subscription")
                    )
                    if push_timeframe is not None and push_timeframe != timeframe_key:
                        return False
                return True

            exact_match: Mapping[str, Any] | None = None
            fallback_match: Mapping[str, Any] | None = None
            candidates: list[Mapping[str, Any]] = []
            if symbol:
                push_candidate = data_push_mapping.get(symbol)
                if isinstance(push_candidate, Mapping):
                    candidates.append(push_candidate)
            for push_entry in data_push_mapping.values():
                if isinstance(push_entry, Mapping):
                    candidates.append(push_entry)
            for push_entry in candidates:
                if not _matches_target(push_entry):
                    continue
                push_timeframe = _canonical_timeframe(
                    push_entry.get("interval") or push_entry.get("subscription")
                )
                if timeframe_key and push_timeframe == timeframe_key:
                    exact_match = push_entry
                    break
                if fallback_match is None:
                    fallback_match = push_entry
            return exact_match or fallback_match

        symbol_data_push: Mapping[str, Any] | None = None
        if symbol:
            symbol_data_push = _select_symbol_data_push()
        if symbol_data_push is None and data_push_fallback:
            fallback_symbol = _canonical_symbol(data_push_fallback.get("symbol"))
            fallback_timeframe = _canonical_timeframe(
                data_push_fallback.get("interval") or data_push_fallback.get("subscription")
            )
            timeframe_matches = (
                timeframe_key is None
                or fallback_timeframe is None
                or fallback_timeframe == timeframe_key
            )
            if (symbol is None or fallback_symbol == symbol) and timeframe_matches:
                symbol_data_push = data_push_fallback

        refreshed_at = None
        last_data_timestamp = None
        if isinstance(symbol_data_push, Mapping):
            refreshed_at = (
                symbol_data_push.get("last_event_timestamp")
                or symbol_data_push.get("status_cause_at")
                or symbol_data_push.get("last_data_timestamp")
            )
            last_data_timestamp = symbol_data_push.get("last_data_timestamp")

        subscribed_at = None
        subscription_id = None
        subscription_streams: list[str] = []
        if isinstance(matched_subscription, Mapping):
            subscribed_at = (
                matched_subscription.get("started_at")
                or matched_subscription.get("subscribed_at")
                or matched_subscription.get("created_at")
            )
            if refreshed_at is None:
                refreshed_at = (
                    matched_subscription.get("refreshed_at")
                    or matched_subscription.get("updated_at")
                )
            subscription_id = matched_subscription.get("subscription_id")
            subscription_streams = _normalise_target_streams(
                matched_subscription.get("streams")
            )
            fallback_last_data_timestamp, fallback_refreshed_at = _latest_subscription_activity(
                matched_subscription,
                timeframe_key=timeframe_key,
            )
            if last_data_timestamp is None:
                last_data_timestamp = fallback_last_data_timestamp
            if refreshed_at is None:
                refreshed_at = fallback_refreshed_at

        if refreshed_at is None:
            refreshed_at = health_snapshot.get("last_refresh_at")

        staleness_seconds: float | None = None
        for timestamp_value in (last_data_timestamp, refreshed_at):
            parsed = _parse_iso_timestamp(timestamp_value)
            if parsed is None:
                continue
            raw_age_seconds = max(0.0, (now_utc - parsed).total_seconds())
            expected_gap_seconds = _timeframe_expected_gap_seconds(timeframe_key)
            if expected_gap_seconds is None:
                staleness_seconds = raw_age_seconds
            else:
                # Allow one full bar interval plus a small grace window before
                # considering the target truly stale in the runtime view.
                grace_seconds = min(max(expected_gap_seconds * 0.2, 30.0), 300.0)
                staleness_seconds = max(0.0, raw_age_seconds - expected_gap_seconds - grace_seconds)
            break

        unresolved_streams = [
            stream
            for stream in streams
            if stream in missing_streams
        ] if streams else list(missing_streams)

        targets.append(
            {
                "role": role,
                "symbol": symbol,
                "timeframe": timeframe,
                "streams": streams,
                "channels": channels,
                "active": active,
                "subscription_id": subscription_id,
                "subscription_streams": subscription_streams,
                "subscribed_at": subscribed_at,
                "refreshed_at": refreshed_at,
                "last_data_timestamp": last_data_timestamp,
                "staleness_seconds": staleness_seconds,
                "missing_streams": unresolved_streams,
                "last_failure_reason": health_snapshot.get("last_failure_reason"),
                "expected_only": bool(target_entry.get("expected_only")),
            }
        )

    subscriptions_view: list[dict[str, Any]] = []
    for subscription in (relevant_subscriptions or subscription_entries):
        symbol = _canonical_symbol(subscription.get("symbol"))
        if symbol is None:
            continue
        timeframe = _canonical_timeframe(
            subscription.get("timeframe") or subscription.get("interval")
        )
        streams = _normalise_target_streams(subscription.get("streams"))
        strategy_ids = subscription.get("strategy_ids")
        subscriptions_view.append(
            {
                "subscription_id": subscription.get("subscription_id"),
                "symbol": symbol,
                "timeframe": timeframe,
                "streams": streams,
                "started_at": subscription.get("started_at") or subscription.get("subscribed_at"),
                "ref_count": subscription.get("ref_count"),
                "strategy_ids": (
                    [str(item) for item in strategy_ids]
                    if isinstance(strategy_ids, Sequence) and not isinstance(strategy_ids, (str, bytes, bytearray))
                    else []
                ),
            }
        )

    return {
        "strategy_id": record.id,
        "name": runtime_name,
        "resolved_key": resolved_key or candidate_keys[0],
        "updated_at": snapshot.get("timestamp"),
        "targets": targets,
        "subscriptions": subscriptions_view,
        "health": health_snapshot,
    }


async def _persist_registered_strategy(
    manager: StrategyManager,
    runner: StrategyRunner,
    scheduler: StrategyMetricsScheduler,
    repository: StrategyRepository | None,
    resources: StrategyServiceResources | None,
    strategy: BaseStrategy,
    config: StrategyConfigModel,
    *,
    screener_service: ScreenerService | None,
    auto_start: bool,
    ignore_schedule: bool,
) -> dict[str, Any]:
    logger = logging.getLogger("strategy.manager")
    runtime_name = strategy.name
    persisted_config = config.model_copy(
        update={
            "parameters": _snapshot_parameters(strategy),
            "schedule": _snapshot_schedule(strategy),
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
            if screener_service is not None:
                screener_service.register_strategy(record.id, persisted_config.screener_schedule)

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
            if not ignore_schedule and schedule.skip_weekends:
                symbol = getattr(strategy.runtime_config, "primary_symbol", None)
                exchange = getattr(strategy.runtime_config, "primary_exchange", None)
                sec_type = getattr(strategy.runtime_config, "primary_sec_type", None)
                if not schedule.is_market_open(
                    moment,
                    symbol=symbol,
                    exchange=exchange,
                    sec_type=sec_type,
                ):
                    code = "auto_start_market_closed"
                    message = "当前不在交易时段，策略稍后会自动启动"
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


async def _build_strategy_list_payload(
    request: Request,
    *,
    compact: bool,
    sections: set[str],
) -> dict[str, Any]:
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
            if compact:
                payload = _compact_strategy_payload(payload, sections=sections)
            strategies.append(payload)
            continue

        payload = _serialize_strategy_record(record, registry)
        payload.update(description)
        try:
            strategy = manager.get(name)
            streams = _resolve_strategy_streams(strategy)
            is_flag_missing = "is_kline_strategy" not in payload or payload.get("is_kline_strategy") is None
            mode_missing = "data_feed_mode" not in payload or payload.get("data_feed_mode") is None
            if ("bar" in streams) and ("dom" not in streams):
                payload["data_feed_mode"] = "kline"
                payload["is_kline_strategy"] = True
            elif ("dom" in streams) and ("bar" not in streams):
                payload["data_feed_mode"] = "dom"
                payload["is_kline_strategy"] = False
            elif is_flag_missing or mode_missing:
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
        if compact:
            payload = _compact_strategy_payload(payload, sections=sections)
        strategies.append(payload)
        seen_ids.add(record.id)

    for record in records:
        if record.id in seen_ids:
            continue
        payload = _serialize_strategy_record(record, registry)
        if compact:
            payload = _compact_strategy_payload(payload, sections=sections)
        strategies.append(payload)

    return {"strategies": strategies}


@router.get("", summary="List registered strategies")
async def list_strategies(
    request: Request,
    compact: bool = Query(False, description="Return compact strategy records"),
    sections: str = Query("", description="Optional comma-separated sections to include"),
) -> dict[str, Any]:
    cache_key = str(request.query_params)
    requested_sections = {
        part.strip().lower()
        for part in sections.split(",")
        if part.strip()
    }
    now = time.monotonic()
    cached = _STRATEGY_LIST_CACHE.get(cache_key)
    if cached is not None and cached[0] > now:
        return copy.deepcopy(cached[1])

    created_task = False
    async with _STRATEGY_LIST_CACHE_LOCK:
        cached = _STRATEGY_LIST_CACHE.get(cache_key)
        now = time.monotonic()
        if cached is not None and cached[0] > now:
            return copy.deepcopy(cached[1])
        task = _STRATEGY_LIST_INFLIGHT.get(cache_key)
        if task is None:
            task = asyncio.create_task(
                _build_strategy_list_payload(
                    request,
                    compact=compact,
                    sections=requested_sections,
                )
            )
            _STRATEGY_LIST_INFLIGHT[cache_key] = task
            created_task = True

    try:
        payload = await task
    finally:
        if created_task:
            async with _STRATEGY_LIST_CACHE_LOCK:
                if _STRATEGY_LIST_INFLIGHT.get(cache_key) is task:
                    _STRATEGY_LIST_INFLIGHT.pop(cache_key, None)

    _STRATEGY_LIST_CACHE[cache_key] = (
        time.monotonic() + _STRATEGY_LIST_CACHE_TTL_SECONDS,
        copy.deepcopy(payload),
    )
    return copy.deepcopy(payload)


@router.get("/watchlist", summary="List watchlist groups and symbols")
async def list_watchlist(request: Request) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    return await _watchlist_snapshot_payload(repository)


@router.post(
    "/watchlist/groups",
    status_code=status.HTTP_201_CREATED,
    summary="Create a manual watchlist group",
)
async def create_watchlist_group(
    payload: WatchlistGroupCreatePayload,
    request: Request,
) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    try:
        await repository.create_group(name=payload.name, group_type="manual")
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await _watchlist_snapshot_payload(repository)


@router.patch(
    "/watchlist/groups/{group_id:int}",
    summary="Update a manual watchlist group",
)
async def update_watchlist_group(
    group_id: int,
    payload: WatchlistGroupUpdatePayload,
    request: Request,
) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    try:
        updated = await repository.update_group_name(group_id, name=payload.name)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist group not found")
    return await _watchlist_snapshot_payload(repository)


@router.delete(
    "/watchlist/groups/{group_id:int}",
    summary="Delete a manual watchlist group",
)
async def delete_watchlist_group(group_id: int, request: Request) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    try:
        deleted = await repository.delete_group(group_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist group not found")
    return await _watchlist_snapshot_payload(repository)


@router.post(
    "/watchlist/groups/reorder",
    summary="Reorder watchlist groups",
)
async def reorder_watchlist_groups(
    payload: WatchlistGroupsReorderPayload,
    request: Request,
) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    groups = await repository.reorder_groups(list(payload.group_ids))
    return {"groups": [_serialize_watchlist_group(group) for group in groups]}


@router.post(
    "/watchlist/groups/{group_id:int}/items",
    status_code=status.HTTP_201_CREATED,
    summary="Add a symbol into a manual watchlist group",
)
async def create_watchlist_item(
    group_id: int,
    payload: WatchlistItemCreatePayload,
    request: Request,
) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    try:
        await repository.create_item(group_id, symbol=payload.symbol)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await _watchlist_snapshot_payload(repository)


@router.patch(
    "/watchlist/items/{item_id:int}",
    summary="Update a symbol in a manual watchlist group",
)
async def update_watchlist_item(
    item_id: int,
    payload: WatchlistItemUpdatePayload,
    request: Request,
) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    try:
        updated = await repository.update_item_symbol(item_id, symbol=payload.symbol)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist item not found")
    return await _watchlist_snapshot_payload(repository)


@router.delete(
    "/watchlist/items/{item_id:int}",
    summary="Delete a symbol from a manual watchlist group",
)
async def delete_watchlist_item(item_id: int, request: Request) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    try:
        deleted = await repository.delete_item(item_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist item not found")
    return await _watchlist_snapshot_payload(repository)


@router.post(
    "/watchlist/items/move",
    summary="Move a watchlist symbol to another position or group",
)
async def move_watchlist_item(
    payload: WatchlistItemMovePayload,
    request: Request,
) -> dict[str, Any]:
    repository = _get_watchlist_repository(request, required=True)
    assert repository is not None
    try:
        groups = await repository.move_item(
            item_id=payload.item_id,
            target_group_id=payload.target_group_id,
            target_index=payload.target_index,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return {"groups": [_serialize_watchlist_group(group) for group in groups]}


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
    schedule_state: dict[str, Any] | None = None
    if strategy is not None:
        try:
            schedule_state = _strategy_schedule_state(strategy)
        except Exception:
            schedule_state = None

    runtime_detail = {
        "id": record.id,
        "name": runtime_name,
        "status": runtime_status,
        "snapshot": runtime_payload,
        "trigger_count": config_model.trigger_count,
        "last_triggered_at": _isoformat(config_model.last_triggered_at),
    }
    if schedule_state is not None:
        runtime_detail["schedule_state"] = schedule_state

    return {
        "strategy": _describe_runtime_strategy(strategy, runtime_name, record.id),
        "config": config_payload,
        "runtime": runtime_detail,
        "risk": _serialize_risk_settings(risk_settings),
    }


async def _create_strategy_internal(
    request: Request, payload: StrategyCreatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    registry = _resolve_registry(request, refresh=False)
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
    _ensure_screener_template(registry, config.strategy_type)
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
        screener_service=_get_screener_service(request),
        auto_start=payload.auto_start,
        ignore_schedule=payload.ignore_schedule,
    )


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create a new strategy")
async def create_strategy(request: Request, payload: StrategyCreatePayload) -> dict[str, Any]:
    _invalidate_strategy_list_cache()
    try:
        return await _create_strategy_internal(request, payload)
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("Create strategy failed")
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Create strategy failed: {exc}",
        ) from exc


async def _update_strategy_internal(
    strategy_id: int, request: Request, payload: StrategyCreatePayload
) -> dict[str, Any]:
    manager = _get_manager(request)
    registry = _resolve_registry(request, refresh=False)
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
        screener_service=_get_screener_service(request),
        auto_start=payload.auto_start,
        ignore_schedule=payload.ignore_schedule,
    )


@router.put("/{strategy_id:int}", summary="Update an existing strategy")
async def update_strategy(
    strategy_id: int, request: Request, payload: StrategyCreatePayload
) -> dict[str, Any]:
    _invalidate_strategy_list_cache()
    try:
        return await _update_strategy_internal(strategy_id, request, payload)
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("Update strategy failed")
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Update strategy failed: {exc}",
        ) from exc


@router.post("/{strategy_id:int}/run", summary="Run screener manually")
async def run_screener(strategy_id: int, request: Request) -> dict[str, Any]:
    repository = _get_repository(request)
    await _require_strategy_record(repository, strategy_id)
    screener_service = _get_screener_service(request, required=True)
    summary = await screener_service.run_screener(strategy_id, manual=True)
    return {"run": _serialize_screener_run_summary(summary)}


@router.get(
    "/{strategy_id:int}/screener/results",
    summary="List screener run history",
)
async def list_screener_results(strategy_id: int, request: Request) -> dict[str, Any]:
    repository = _get_repository(request)
    await _require_strategy_record(repository, strategy_id)
    screener_repository = _get_screener_repository(request)
    if screener_repository is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Screener repository unavailable",
        )
    results = await screener_repository.list_results(strategy_id)
    return {
        "strategy_id": strategy_id,
        "results": [_serialize_screener_result(result) for result in results],
    }


@router.get(
    "/{strategy_id:int}/screener/results/{run_id}",
    summary="Fetch screener run details",
)
async def get_screener_result(
    strategy_id: int, run_id: str, request: Request
) -> dict[str, Any]:
    repository = _get_repository(request)
    await _require_strategy_record(repository, strategy_id)
    screener_repository = _get_screener_repository(request)
    if screener_repository is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Screener repository unavailable",
        )
    result = await screener_repository.get_result_by_run_id(strategy_id, run_id)
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Screener run not found")
    symbols = await screener_repository.list_symbols(result.id)
    return {
        "strategy_id": strategy_id,
        "result": _serialize_screener_result(result, symbols=symbols),
    }


@router.post("/{strategy_id:int}/start", summary="Start a registered strategy")
async def start_strategy(
    strategy_id: int, request: Request, ignore_schedule: bool = False
) -> dict[str, Any]:
    switch_gate = getattr(request.app.state, "broker_switch_gate_reader", None)
    if switch_gate is not None:
        try:
            await switch_gate.ensure_side_effect_allowed()
        except BrokerSwitchGateError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=exc.to_payload(),
            ) from exc
    _invalidate_strategy_list_cache()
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
    except BrokerSwitchGateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_payload(),
        ) from exc
    except StrategyError as exc:
        detail = str(exc)
        is_screener = bool(getattr(strategy, "is_screener", False)) or (
            getattr(strategy, "strategy_type", None) == "screener"
        )
        if not ignore_schedule:
            schedule = getattr(strategy.runtime_config, "schedule", None)
            moment = getattr(manager, "_clock", datetime.now)()
            skip_weekends = bool(getattr(schedule, "skip_weekends", False)) if schedule else False
            if (not is_screener) and skip_weekends and schedule is not None:
                symbol = getattr(strategy.runtime_config, "primary_symbol", None)
                exchange = getattr(strategy.runtime_config, "primary_exchange", None)
                sec_type = getattr(strategy.runtime_config, "primary_sec_type", None)
                if not schedule.is_market_open(
                    moment,
                    symbol=symbol,
                    exchange=exchange,
                    sec_type=sec_type,
                ):
                    detail = "当前不在交易时段，请稍后再试"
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
    _invalidate_strategy_list_cache()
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
    "/{strategy_id:int}/intent",
    summary="Execute a strategy intent command",
)
async def execute_strategy_intent(
    strategy_id: int,
    payload: StrategyIntentPayload,
    request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    manager = _get_manager(request)
    repository = _get_repository(request)
    command_service = _get_command_service(request, required=True)
    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    try:
        strategy = manager.get(runtime_name)
    except StrategyRegistrationError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    intent = str(payload.intent or "").strip().upper()
    _assert_intent_authorized(request, current_user, intent)
    result = await command_service.execute(
        strategy=strategy,
        intent=intent,
        params=payload.params,
        actor={**payload.actor, "username": current_user.username, "roles": list(current_user.roles)},
        command_id=payload.command_id,
    )
    response = result.as_dict()
    response["strategy_db_id"] = strategy_id
    return response


@router.post(
    "/{strategy_id:int}/subscription/resync",
    summary="Trigger a strategy market data subscription refresh",
)
async def resync_strategy_subscription(
    strategy_id: int, request: Request
) -> dict[str, Any]:
    _invalidate_strategy_list_cache()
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
        refresh_result = await coordinator.refresh_subscription_async(
            record.name, timeout=2.0
        )
    except Exception as exc:
        message = f"Failed to trigger subscription refresh for '{record.name}': {exc}"
        _emit_audit_event(
            request,
            event_name="market_data.subscription.resync_failed",
            stage="market_data_pipeline",
            level="error",
            strategy_id=record.id,
            symbols=[record.primary_symbol] if isinstance(record.primary_symbol, str) else [],
            params={"reason": "market_data_refresh_failed", "error": str(exc)},
        )
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={
                "strategy_id": record.id,
                "strategy": record.name,
                "refreshed": False,
                "refresh_started": False,
                "pending": False,
                "reason": "market_data_refresh_failed",
                "message": message,
            },
        )

    refreshed = bool(refresh_result.get("refreshed"))
    pending = bool(refresh_result.get("pending"))
    reason = refresh_result.get("reason")
    if pending:
        LOGGER.info(
            "Subscription refresh enqueued for strategy %s",
            record.name,
            extra={
                "event": "strategy.market_data.subscription_refresh_enqueued",
                "strategy_id": record.id,
                "strategy": record.name,
                "reason": reason,
            },
        )
        _emit_audit_event(
            request,
            event_name="market_data.subscription.resync_pending",
            stage="market_data_pipeline",
            level="warn",
            strategy_id=record.id,
            symbols=[record.primary_symbol] if isinstance(record.primary_symbol, str) else [],
            params={"reason": reason},
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "strategy_id": record.id,
                "strategy": record.name,
                "refreshed": False,
                "refresh_started": True,
                "pending": True,
                "reason": reason,
                "message": "Subscription refresh enqueued",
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
                demands = resources.derive_subscription_targets(strategy)
                metadata = resources._strategy_metadata_payload(record.name)  # type: ignore[attr-defined]
                if demands:
                    re_ensured = await coordinator.ensure_targets(
                        record.name,
                        demands,
                        metadata=metadata,
                    )
                    if not re_ensured:
                        ensure_error = "subscription_reensure_failed"
                else:
                    demand = resources.derive_subscription_target(strategy)
                    outcome = await coordinator.ensure(
                        record.name,
                        demand,
                        metadata=metadata,
                    )
                    if getattr(outcome, "success", False):
                        re_ensured = True
                    else:
                        ensure_error = getattr(outcome, "message", None) or getattr(
                            outcome, "cause_code", None
                        ) or "subscription_reensure_failed"
        except Exception as exc:
            ensure_error = str(exc)

        if re_ensured:
            _emit_audit_event(
                request,
                event_name="market_data.subscription.reensure_success",
                stage="market_data_pipeline",
                strategy_id=record.id,
                symbols=[record.primary_symbol] if isinstance(record.primary_symbol, str) else [],
                params={"reason": reason},
            )
            return {
                "strategy_id": record.id,
                "strategy": record.name,
                "refreshed": True,
                "refresh_started": True,
                "pending": False,
                "reason": None,
                "message": "Subscription re-ensured successfully",
            }

        message = "Subscription coordinator declined refresh request"
        if ensure_error:
            message = f"{message} (Ensure failed: {ensure_error})"
        _emit_audit_event(
            request,
            event_name="market_data.subscription.reensure_failed",
            stage="market_data_pipeline",
            level="error",
            strategy_id=record.id,
            symbols=[record.primary_symbol] if isinstance(record.primary_symbol, str) else [],
            params={"reason": reason or ensure_error or "market_data_refresh_failed", "ensure_error": ensure_error},
        )

        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "strategy_id": record.id,
                "strategy": record.name,
                "refreshed": False,
                "refresh_started": True,
                "pending": False,
                "reason": reason or ensure_error or "market_data_refresh_failed",
                "message": message,
            },
        )

    _emit_audit_event(
        request,
        event_name="market_data.subscription.resync_triggered",
        stage="market_data_pipeline",
        strategy_id=record.id,
        symbols=[record.primary_symbol] if isinstance(record.primary_symbol, str) else [],
        params={"reason": reason},
    )
    return {
        "strategy_id": record.id,
        "strategy": record.name,
        "refreshed": True,
        "refresh_started": True,
        "pending": False,
        "reason": None,
        "message": "Subscription refresh triggered",
    }


@router.delete("/{strategy_id:int}", summary="Delete a strategy")
async def delete_strategy(strategy_id: int, request: Request) -> dict[str, Any]:
    _invalidate_strategy_list_cache()
    manager = _get_manager(request)
    repository = _get_repository(request)
    screener_service = _get_screener_service(request)
    screener_repository = _get_screener_repository(request)
    watchlist_repository = _get_watchlist_repository(request)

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
        if watchlist_repository is not None:
            await watchlist_repository.delete_screener_group_by_strategy(strategy_id)
        if screener_repository is not None:
            await screener_repository.delete_by_strategy(strategy_id)
        if risk_repository is not None:
            await risk_repository.delete(strategy_id)
        await repository.delete(strategy_id)
    if screener_service is not None:
        screener_service.unregister_strategy(strategy_id)

    return {"message": f"Strategy '{runtime_name}' deleted successfully"}


@router.post("/{strategy_id:int}/parameters", summary="Update strategy parameters")
async def update_parameters(
    strategy_id: int, request: Request, payload: ParameterUpdatePayload
) -> dict[str, Any]:
    _invalidate_strategy_list_cache()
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

    _emit_audit_event(
        request,
        event_name="strategy.parameters.updated",
        stage="strategy_pipeline",
        level="info",
        strategy_id=record.id,
        symbols=[
            item for item in (record.primary_symbol, getattr(record, "secondary_symbol", None))
            if isinstance(item, str) and item.strip()
        ],
        params={
            "runtime_name": runtime_name,
            "parameter_keys": sorted(response_parameters.keys()),
            "parameter_count": len(response_parameters),
            "has_exit_config_update": bool(exit_updates),
        },
    )

    return {
        "message": f"Parameters updated for strategy '{runtime_name}'",
        "parameters": response_parameters,
        "exit_config": current,
    }


@router.post("/{strategy_id:int}/schedule", summary="Update strategy schedule")
async def update_schedule(
    strategy_id: int, request: Request, payload: ScheduleUpdatePayload
) -> dict[str, Any]:
    _invalidate_strategy_list_cache()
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
    _invalidate_strategy_list_cache()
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
    schedule_state: dict[str, Any] | None = None
    if strategy is not None:
        try:
            schedule_state = _strategy_schedule_state(strategy)
        except Exception:
            schedule_state = None

    runtime_snapshot: Mapping[str, Any] | None = None
    if refresh:
        if performance is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Performance service unavailable; cannot refresh runtime metrics",
            )
        runtime_snapshot = await _await_with_timeout(
            "runtime_snapshot",
            performance.get_runtime_snapshot(record.id),
            _RUNTIME_FETCH_TIMEOUT_SECONDS,
        )
        asyncio.create_task(performance.refresh_runtime_snapshot(record.id))
    elif performance is not None:
        runtime_snapshot = await _await_with_timeout(
            "runtime_snapshot",
            performance.get_runtime_snapshot(record.id),
            _RUNTIME_FETCH_TIMEOUT_SECONDS,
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
    resources = _get_resources(request)
    market_data_view = _build_runtime_market_data_view(
        resources,
        record=record,
        runtime_name=runtime_name,
        strategy=strategy,
    )
    if market_data_view is not None:
        runtime_data["market_data"] = market_data_view
        result["market_data"] = market_data_view
        targets_payload = market_data_view.get("targets")
        if isinstance(targets_payload, list):
            snapshot_payload.setdefault("targets", targets_payload)
        snapshot_payload.setdefault("market_data", market_data_view)
    guardrail_snapshot: Mapping[str, Any] | None = None
    if strategy is not None and resources is not None:
        guardrails = getattr(resources, "guardrails", None)
        describe_guardrails = getattr(guardrails, "describe_strategy", None)
        if callable(describe_guardrails):
            try:
                payload = describe_guardrails(strategy)
            except Exception:
                payload = None
            if isinstance(payload, Mapping):
                guardrail_snapshot = dict(payload)
                snapshot_payload["guardrail"] = guardrail_snapshot
                summary_section = snapshot_payload.get("summary")
                if isinstance(summary_section, Mapping):
                    merged_summary = dict(summary_section)
                    merged_summary["guardrail"] = guardrail_snapshot
                    snapshot_payload["summary"] = merged_summary
    if schedule_state is not None:
        runtime_data["schedule_state"] = schedule_state
        result["schedule_state"] = schedule_state
        summary_section = snapshot_payload.get("summary")
        if isinstance(summary_section, Mapping):
            merged_summary = dict(summary_section)
            if "next_open_at" not in merged_summary:
                merged_summary["next_open_at"] = schedule_state.get("next_open_at")
            snapshot_payload["summary"] = merged_summary
        elif "next_open_at" in schedule_state:
            snapshot_payload["summary"] = {
                **summary_data,
                "next_open_at": schedule_state.get("next_open_at"),
            }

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


@router.get(
    "/market-data/snapshot",
    summary="Fetch strategy market-data subscription snapshot",
)
async def get_market_data_snapshot(request: Request) -> dict[str, Any]:
    resources = _get_resources(request)
    if resources is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy resources unavailable",
        )
    snapshot = resources.get_latest_market_data_snapshot()
    if not isinstance(snapshot, Mapping):
        return {
            "updated_at": None,
            "timestamp": None,
            "subscriptions": [],
            "strategies": {},
            "health": {},
            "metrics": {},
        }
    payload = dict(snapshot)
    payload.setdefault("updated_at", payload.get("timestamp"))
    return payload


@router.get(
    "/{strategy_id:int}/market-data/targets",
    summary="Fetch runtime market-data targets for strategy",
)
async def get_strategy_market_data_targets(
    strategy_id: int,
    request: Request,
) -> dict[str, Any]:
    repository = _get_repository(request)
    manager = _get_manager(request)
    resources = _get_resources(request)
    if resources is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy resources unavailable",
        )

    record = await _require_strategy_record(repository, strategy_id)
    runtime_name = record.name
    try:
        strategy = manager.get(runtime_name)
    except StrategyRegistrationError:
        strategy = None

    payload = _build_runtime_market_data_view(
        resources,
        record=record,
        runtime_name=runtime_name,
        strategy=strategy,
    )
    if payload is None:
        return {
            "strategy_id": strategy_id,
            "name": runtime_name,
            "updated_at": None,
            "targets": [],
            "health": {},
        }
    return payload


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
        if record.strategy_type == "screener":
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "Performance summary is not available for screener strategies",
            )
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
    if record.strategy_type == "screener":
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Performance orders are not available for screener strategies",
        )
    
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
    if record.strategy_type == "screener":
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Performance charts are not available for screener strategies",
        )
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
    if record.strategy_type == "screener":
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Calendar is not available for screener strategies",
        )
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
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Strategy repository unavailable")

    try:
        records = await repository.list()
        if not records:
            return {
                "strategies": [],
                "start_date": start_date.isoformat() if start_date else None,
                "end_date": end_date.isoformat() if end_date else None,
                "market_timezone": performance.market_timezone_name(),
            }

        target_ids: set[int] = set(strategy_ids or [])
        selected = [
            r for r in records 
            if (not target_ids or r.id in target_ids) and r.strategy_type != "screener"
        ]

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
    except Exception as exc:
        LOGGER.exception(
            "Failed to evaluate performance range",
            extra={"event": "strategy.performance.evaluate_failed"},
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Performance evaluation unavailable: {exc}",
        ) from exc


@router.get("/{strategy_id:int}/metrics", summary="Fetch latest realtime metrics")
async def get_realtime_metrics(
    strategy_id: int,
    request: Request,
    period: str = Query("day", description="Aggregation period (day, week, month, year, all)"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    performance = _get_performance(request)

    try:
        record = await _require_strategy_record(repository, strategy_id)
        if record.strategy_type == "screener":
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "Metrics are not available for screener strategies",
            )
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
            "summary": metrics,  # Alias for backward compatibility
            "period": resolved_period,
            "updated_at": updated_at,
            "market_timezone": performance.market_timezone_name(),
        }
        last_updated_at = (
            cached_snapshot.get("last_updated_at") if cached_snapshot is not None else None
        )
        if last_updated_at is not None:
            payload["last_updated_at"] = last_updated_at
        return payload
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception(
            "Failed to fetch realtime metrics for strategy %s",
            strategy_id,
            extra={"event": "strategy.metrics.fetch_failed"},
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Metrics unavailable: {exc}",
        ) from exc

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
    _invalidate_strategy_list_cache()
    repository = _get_repository(request)
    risk_repository = _get_risk_repository(request, required=True)

    await _require_strategy_record(repository, strategy_id)

    settings = payload.to_model(strategy_id)
    saved_record = await risk_repository.save(settings)
    saved_settings = saved_record.to_model()
    response_payload: dict[str, Any] = {"risk_settings": None}
    serialised = _serialize_risk_settings(saved_settings)
    if serialised is not None:
        response_payload["risk_settings"] = serialised
    resources = _get_resources(request)
    if resources is not None and resources.risk_manager is not None:
        resources.risk_manager.register_strategy(_record_to_risk_config(saved_record))
        try:
            resources._refresh_risk_symbol_index()
        except Exception:
            LOGGER.debug("Failed to refresh risk symbol index after settings save", exc_info=True)
    _emit_audit_event(
        request,
        event_name="risk.settings.updated",
        stage="risk_pipeline",
        strategy_id=strategy_id,
        params={
            "max_position": serialised.get("max_position") if isinstance(serialised, Mapping) else None,
            "loss_threshold": serialised.get("loss_threshold") if isinstance(serialised, Mapping) else None,
            "loss_duration_minutes": serialised.get("loss_duration_minutes")
            if isinstance(serialised, Mapping)
            else None,
        },
    )
    return response_payload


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
    risk_log_path = resolve_strategy_risk_log_path()
    main_log_path = logging_config.resolve_log_path() if logging_config is not None else None
    log_paths: list[Path] = []
    if risk_log_path.exists():
        log_paths.append(risk_log_path)
    if main_log_path is not None and main_log_path.exists() and main_log_path != risk_log_path:
        log_paths.append(main_log_path)
    if not log_paths:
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

    readers = [LogReader(path) for path in log_paths]

    def _collect() -> tuple[int, bool, list[StrategyRiskLogEntry]]:
        offset = (page - 1) * effective_page_size
        fetch_limit = max(offset + effective_page_size + 1, 1)
        floor_dt = datetime.min.replace(tzinfo=timezone.utc)
        top_entries: list[tuple[tuple[datetime, int], StrategyRiskLogEntry]] = []
        truncated = False

        for reader_index, reader in enumerate(readers):
            sequence_offset = reader_index * 1_000_000_000
            matched = 0
            for entry in reader.iter_entries_reverse():
                processed = _normalise_risk_entry(entry, identifiers)
                if processed is None:
                    continue
                timestamp_dt, sequence, model = processed
                sort_key = (timestamp_dt or floor_dt, sequence + sequence_offset)
                heapq.heappush(top_entries, (sort_key, model))
                matched += 1
                if matched >= fetch_limit:
                    truncated = True
                    break

        if not top_entries:
            return 0, False, []

        top_entries.sort(key=lambda item: item[0], reverse=True)
        has_next = len(top_entries) > offset + effective_page_size
        paginated = [model for _, model in top_entries[offset : offset + effective_page_size]]
        total = len(top_entries)
        if truncated:
            total = max(total, offset + len(paginated) + (1 if has_next else 0))
        return total, has_next, paginated

    total, has_next, paginated = await asyncio.to_thread(_collect)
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


@router.get(
    "/models/telemetry",
    summary="Aggregate strategy model telemetry",
    response_model=list[StrategyModelTelemetry],
)
async def list_model_telemetry(request: Request) -> list[StrategyModelTelemetry]:
    repository = _get_feedback_repository(request)
    if repository is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Strategy feedback repository unavailable",
        )
    rows = await repository.aggregate_model_telemetry()
    return [
        StrategyModelTelemetry(
            model_version=row["model_version"],
            call_count=int(row["call_count"]),
            success_count=int(row["success_count"]),
            failure_count=int(row["failure_count"]),
            open_count=int(row["open_count"]),
            total_pnl=float(row["total_pnl"]),
            avg_return_rate=row.get("avg_return_rate"),
            win_rate=row.get("win_rate"),
        )
        for row in rows
    ]


@router.get("/{strategy_id:int}/candles", summary="Retrieve aggregated candles for visualisation")
async def get_strategy_candles(
    strategy_id: int,
    request: Request,
    interval: str = Query("5m", description="Requested candle interval"),
    offset: int = Query(0, ge=0, description="First candle offset to return"),
    limit: int = Query(500, ge=1, le=500, description="Maximum candles to return"),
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
            offset=offset,
            limit=limit,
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


@router.get("/runtime-simulations", summary="List strategy-level runtime simulation decisions")
async def list_runtime_simulations(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
) -> dict[str, Any]:
    repository = _get_runtime_simulation_repository(request)
    if repository is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Strategy runtime simulation repository unavailable",
        )
    return await repository.list_runs(
        limit=limit,
        symbol=symbol,
        strategy=strategy,
        status=status_filter,
    )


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
