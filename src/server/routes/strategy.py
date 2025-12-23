"""Proxy routes aggregating operations from the Strategy microservice."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
import os
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Literal, Mapping
from zoneinfo import ZoneInfo

import logging
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from ..security import AuthenticatedUser, get_current_user
from ..strategy import (
    ScannerChildrenResponse,
    ScannerMetadataResponse,
    ScannerSummaryResponse,
    StrategyDetailResponse,
    StrategyFileList,
    StrategyListResponse,
    StrategyMetricsPayload,
    StrategyParametersResponse,
    StrategyPerformancePayload,
    StrategyProcessingLogEntry,
    StrategyScheduleConfig,
    StrategyScheduleWindow,
    StrategyServiceClient,
    StrategyServiceResponseError,
    StrategyServiceUnavailable,
    StrategySignalTimelineEntry,
    StrategySubscriptionStatus,
    StrategyTelemetryResponse,
    StrategyTemplatePayload,
    StrategyTemplateList,
    merge_stop_levels_into_metrics,
    extract_stop_levels_from_runtime,
)
from src.strategy.scanner.metadata_fallback import load_fallback_metadata
from ..strategy_files import discover_strategy_files
from ..strategy_templates import discover_local_strategy_templates

__all__ = ["router", "compat_router"]


LOGGER = logging.getLogger(__name__)
_LOCAL_TIMEZONE: tzinfo | None = None


@dataclass(slots=True)
class _ScannerMetadataCache:
    payload: ScannerMetadataResponse
    fetched_at: datetime


_SCANNER_METADATA_CACHE_ATTR = "scanner_metadata_cache"
_SCANNER_METADATA_CACHE_TTL = timedelta(minutes=15)
_SCANNER_METADATA_CACHE_LOCK = asyncio.Lock()


def _build_scanner_metadata_fallback() -> ScannerMetadataResponse:
    return ScannerMetadataResponse(
        **load_fallback_metadata(),
        source="cache",
        fetchedAt=datetime.now(timezone.utc),
    )


_SCANNER_METADATA_FALLBACK = _build_scanner_metadata_fallback()
router = APIRouter(prefix="/strategies", tags=["strategy"])
compat_router = APIRouter(prefix="/api", tags=["strategy"], include_in_schema=False)


def _string_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    try:
        return str(value)
    except Exception:  # pragma: no cover - defensive
        return None


def _resolve_local_timezone() -> tzinfo:
    global _LOCAL_TIMEZONE
    if _LOCAL_TIMEZONE is not None:
        return _LOCAL_TIMEZONE

    env_tz = os.environ.get("SERVER_TIMEZONE") or os.environ.get("TZ")
    if env_tz:
        try:
            _LOCAL_TIMEZONE = ZoneInfo(env_tz)
            return _LOCAL_TIMEZONE
        except Exception:
            pass

    try:
        tz = datetime.now().astimezone().tzinfo
    except Exception:  # pragma: no cover - defensive
        tz = None
    _LOCAL_TIMEZONE = tz or timezone.utc
    return _LOCAL_TIMEZONE


def _parse_numeric_timestamp(value: Any, *, tz: tzinfo) -> datetime | None:
    numeric: float
    if isinstance(value, (int, float)):
        numeric = float(value)
    elif isinstance(value, str):
        try:
            numeric = float(value.strip())
        except ValueError:
            return None
    else:
        return None

    normalized = numeric / 1000.0 if abs(numeric) > 1e12 else numeric
    try:
        return datetime.fromtimestamp(normalized, tz=tz)
    except (OverflowError, OSError, ValueError):  # pragma: no cover - defensive
        return None


def _parse_datetime_string(text: str, *, tz: tzinfo) -> datetime | None:
    cleaned = text.strip()
    if not cleaned:
        return None

    numeric = _parse_numeric_timestamp(cleaned, tz=tz)
    if numeric is not None:
        return numeric

    iso_candidate = cleaned
    if cleaned.endswith("Z") and "+" not in cleaned[-6:]:
        iso_candidate = f"{cleaned[:-1]}+00:00"

    try:
        parsed = datetime.fromisoformat(iso_candidate)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed
    return parsed.replace(tzinfo=tz)


def _timestamp_or_none(value: Any) -> str | None:
    tz = _resolve_local_timezone()

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=tz)
        return value.astimezone(timezone.utc).isoformat()

    numeric = _parse_numeric_timestamp(value, tz=tz)
    if numeric is not None:
        return numeric.astimezone(timezone.utc).isoformat()

    text = _string_or_none(value)
    if not text:
        return None

    parsed = _parse_datetime_string(text, tz=tz)
    if parsed is None:
        return text
    return parsed.astimezone(timezone.utc).isoformat()


def _number_or_none(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _bool_or_none(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "pass", "passed", "yes"}:
            return True
        if lowered in {"false", "fail", "failed", "no"}:
            return False
    return None


async def _attach_runtime_stop_levels(
    client: StrategyServiceClient,
    strategies: list[dict[str, Any]],
    index_id_pairs: list[tuple[int, str]],
) -> None:
    if not index_id_pairs:
        return
    try:
        tasks = [client.get_runtime_detail(identifier) for _, identifier in index_id_pairs]
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except AttributeError:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            try:
                import httpx
                async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                    results = []
                    for _, sid in index_id_pairs:
                        try:
                            r = await hc.get(f"/strategies/{sid}/runtime")
                            results.append(r.json())
                        except Exception as item_exc:
                            results.append(item_exc)
            except Exception as exc:
                results = [exc for _ in index_id_pairs]
        else:
            results = [Exception("strategy client unavailable") for _ in index_id_pairs]
    except Exception as exc:
        try:
            LOGGER.warning(
                "strategy.routes.runtime_levels.fetch_failed count=%s error=%s",
                len(index_id_pairs),
                exc,
            )
        except Exception:
            pass
        return
    for (idx, sid), result in zip(index_id_pairs, results):
        if isinstance(result, Exception):
            fallback_attempted = False
            if isinstance(result, AttributeError) and "_request" in str(result):
                base_url = getattr(client, "_base_url", None)
                timeout_val = getattr(client, "_timeout", None)
                if isinstance(base_url, str) and base_url.strip():
                    try:
                        import httpx
                        async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                            resp = await hc.get(f"/strategies/{sid}/runtime")
                            result = resp.json()
                            fallback_attempted = True
                    except Exception as item_exc:
                        try:
                            LOGGER.warning(
                                "strategy.routes.runtime_levels.item_failed index=%s error=%s",
                                idx,
                                item_exc,
                            )
                        except Exception:
                            pass
                        continue
            if not fallback_attempted:
                try:
                    LOGGER.warning(
                        "strategy.routes.runtime_levels.item_failed index=%s error=%s",
                        idx,
                        result,
                    )
                except Exception:
                    pass
                continue
        stop_levels = extract_stop_levels_from_runtime(result)
        if not stop_levels:
            continue
        metrics_map = merge_stop_levels_into_metrics(
            strategies[idx].get("metrics"), stop_levels
        )
        strategies[idx]["metrics"] = metrics_map


def _map_subscription_entries(
    payload: Any, *, fallback_interval: str | None = None
) -> list[StrategySubscriptionStatus]:
    if not isinstance(payload, list):
        return []
    entries: list[StrategySubscriptionStatus] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        interval = _string_or_none(item.get("interval") or item.get("timeframe"))
        if interval is None:
            interval = fallback_interval
        entry = StrategySubscriptionStatus(
            symbol=_string_or_none(item.get("symbol")),
            interval=interval,
            subscribed_at=_timestamp_or_none(
                item.get("subscribed_at") or item.get("subscribedAt")
            ),
            refreshed_at=_timestamp_or_none(
                item.get("refreshed_at")
                or item.get("refreshedAt")
                or item.get("updated_at")
                or item.get("updatedAt")
            ),
        )
        entries.append(entry)
    return entries


def _map_signal_entries(payload: Any) -> list[StrategySignalTimelineEntry]:
    if not isinstance(payload, list):
        return []
    entries: list[StrategySignalTimelineEntry] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        timestamp = _timestamp_or_none(item.get("timestamp") or item.get("time"))
        if timestamp is None:
            continue
        stage = _string_or_none(item.get("stage") or item.get("phase"))
        side = _string_or_none(item.get("side") or item.get("signal")) or "UNKNOWN"
        quantity = _number_or_none(item.get("quantity") or item.get("qty"))
        risk_raw = (
            item.get("risk")
            or item.get("risk_result")
            or item.get("riskResult")
            or item.get("riskEvaluation")
        )
        risk = risk_raw if isinstance(risk_raw, Mapping) else None
        if risk is None and isinstance(risk_raw, str):
            risk = {"result": risk_raw}
        notes = _string_or_none(
            item.get("notes") or item.get("summary") or item.get("description")
        )
        entries.append(
            StrategySignalTimelineEntry(
                stage=stage,
                side=side,
                quantity=quantity,
                risk=risk,
                timestamp=timestamp,
                notes=notes,
            )
        )
    return entries


def _map_processing_log(payload: Any) -> list[StrategyProcessingLogEntry]:
    if not isinstance(payload, list):
        return []
    entries: list[StrategyProcessingLogEntry] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        timestamp = _timestamp_or_none(item.get("timestamp") or item.get("time"))
        if timestamp is None:
            continue
        step = _string_or_none(item.get("step") or item.get("stage") or "step") or "step"
        metric = item.get("metric")
        threshold = item.get("threshold")
        comparison = _string_or_none(item.get("comparison") or item.get("operator"))
        passed = _bool_or_none(item.get("passed"))
        stage = _string_or_none(item.get("stage"))
        metric_value = _number_or_none(metric)
        threshold_value = _number_or_none(threshold)
        if metric_value is None:
            metric_value = metric if metric is None or isinstance(metric, (str, int, float)) else None
        if threshold_value is None:
            threshold_value = (
                threshold
                if threshold is None or isinstance(threshold, (str, int, float))
                else None
            )
        details = item.get("details") if isinstance(item.get("details"), Mapping) else None
        entries.append(
            StrategyProcessingLogEntry(
                step=step,
                metric=metric_value,
                threshold=threshold_value,
                comparison=comparison,
                passed=passed,
                stage=stage,
                timestamp=timestamp,
                details=details,
            )
        )
    return entries


def _collect_telemetry_containers(root: Any) -> list[Mapping[str, Any]]:
    containers: list[Mapping[str, Any]] = []
    seen: set[int] = set()
    stack: list[Any] = [root]

    while stack:
        candidate = stack.pop()
        if not isinstance(candidate, Mapping):
            continue
        identifier = id(candidate)
        if identifier in seen:
            continue
        seen.add(identifier)
        containers.append(candidate)
        for key, nested in candidate.items():
            if isinstance(nested, Mapping) and key in (
                "telemetry",
                "runtime",
                "snapshot",
                "state",
                "config",
                "metadata",
                "settings",
                "context",
                "parameters",
                "subscription",
                "bar_subscription",
                "barSubscription",
                "processing",
                "stages",
            ):
                stack.append(nested)
            if isinstance(nested, (list, tuple)):
                for item in nested:
                    if isinstance(item, Mapping):
                        stack.append(item)

    return containers


def _first_list_from_containers(
    keys: tuple[str, ...], containers: list[Mapping[str, Any]]
) -> list[Any]:
    for container in containers:
        for key in keys:
            value = container.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, tuple):
                return list(value)
            if isinstance(value, Mapping):
                return [value]
    return []


def _find_interval_from_containers(containers: list[Mapping[str, Any]]) -> str | None:
    interval_keys = (
        "interval",
        "timeframe",
        "bar_interval",
        "barInterval",
        "candle_interval",
        "candleInterval",
        "subscription_interval",
        "subscriptionInterval",
        "default_interval",
        "defaultInterval",
    )
    for container in containers:
        for key in interval_keys:
            interval = container.get(key)
            if isinstance(interval, str) and interval.strip():
                return interval.strip()
    return None


def _derive_subscription_entries(
    containers: list[Mapping[str, Any]], *, fallback_interval: str | None = None
) -> list[Any]:
    for container in containers:
        for key in ("subscription", "subscription_status", "subscriptionStatus"):
            value = container.get(key)
            if isinstance(value, Mapping):
                return [value]
        data_push = container.get("data_push") or container.get("dataPush")
        if isinstance(data_push, Mapping):
            derived = {
                "symbol": data_push.get("symbol"),
                "interval": data_push.get("interval")
                or data_push.get("timeframe")
                or fallback_interval,
                "subscribed_at": data_push.get("last_data_timestamp")
                or data_push.get("timestamp"),
                "refreshed_at": data_push.get("status_cause_at")
                or data_push.get("status_at")
                or data_push.get("refreshed_at"),
            }
            if any(value is not None for value in derived.values()):
                return [derived]
    return []


def _derive_signal_entries(containers: list[Mapping[str, Any]]) -> list[Any]:
    derived: list[Any] = []
    candidate_keys = (
        "signals",
        "signal_log",
        "signalLog",
        "signal_events",
        "signalEvents",
        "signal_history",
        "signalHistory",
    )

    for container in containers:
        for key in candidate_keys:
            candidate_list = container.get(key)
            if isinstance(candidate_list, list):
                logs = candidate_list
            elif isinstance(candidate_list, Mapping):
                logs = [candidate_list]
            else:
                logs = None
            if logs:
                for entry in logs:
                    _append_signal_entry(derived, entry)
        logs = container.get("logs")
        if isinstance(logs, list):
            for entry in logs:
                _append_signal_entry(derived, entry)
        stages = container.get("stages")
        if isinstance(stages, list):
            for stage in stages:
                if not isinstance(stage, Mapping):
                    continue
                stage_name = _string_or_none(stage.get("name") or stage.get("stage"))
                for key in ("signals", "events", "logs"):
                    stage_logs = stage.get(key)
                    if not isinstance(stage_logs, list):
                        continue
                    for entry in stage_logs:
                        _append_signal_entry(derived, entry, default_stage=stage_name)
    return derived


def _derive_processing_log_entries(
    containers: list[Mapping[str, Any]]
) -> list[Any]:
    derived: list[Any] = []
    for container in containers:
        logs = container.get("logs")
        if isinstance(logs, list):
            for entry in logs:
                _append_processing_entry(derived, entry)
        stages = container.get("stages")
        if isinstance(stages, list):
            for stage in stages:
                if not isinstance(stage, Mapping):
                    continue
                stage_name = _string_or_none(stage.get("name") or stage.get("stage"))
                for key in ("steps", "entries", "logs", "processing"):
                    stage_logs = stage.get(key)
                    if not isinstance(stage_logs, list):
                        continue
                    for entry in stage_logs:
                        _append_processing_entry(
                            derived, entry, default_stage=stage_name, default_step=stage_name
                        )
    return derived


def _append_signal_entry(
    collection: list[Any], entry: Any, *, default_stage: str | None = None
) -> None:
    if not isinstance(entry, Mapping):
        return
    timestamp = _timestamp_or_none(entry.get("timestamp") or entry.get("time"))
    side = entry.get("side") or entry.get("signal")
    if timestamp is None or side is None:
        return
    collection.append(
        {
            "timestamp": timestamp,
            "side": side,
            "stage": entry.get("stage") or entry.get("phase") or default_stage,
            "quantity": entry.get("quantity") or entry.get("qty"),
            "risk": entry.get("risk")
            or entry.get("risk_result")
            or entry.get("riskResult"),
            "notes": entry.get("notes") or entry.get("message"),
        }
    )


def _append_processing_entry(
    collection: list[Any],
    entry: Any,
    *,
    default_stage: str | None = None,
    default_step: str | None = None,
) -> None:
    if not isinstance(entry, Mapping):
        return
    timestamp = _timestamp_or_none(entry.get("timestamp") or entry.get("time"))
    has_processing_fields = any(
        entry.get(field) is not None
        for field in ("metric", "threshold", "comparison", "operator", "passed")
    )
    if timestamp is None or not has_processing_fields:
        return
    collection.append(
        {
            "timestamp": timestamp,
            "step": entry.get("step")
            or entry.get("stage")
            or entry.get("message")
            or default_step
            or "step",
            "metric": entry.get("metric"),
            "threshold": entry.get("threshold"),
            "comparison": entry.get("comparison") or entry.get("operator"),
            "passed": entry.get("passed"),
            "stage": entry.get("stage") or default_stage,
            "details": entry.get("details"),
        }
    )


class StrategyCreateRequest(BaseModel):
    """Payload accepted when creating a new strategy instance."""

    strategy_id: str = Field(..., description="Unique identifier for the strategy instance")
    strategy_type: str = Field(..., description="Registered strategy template identifier")
    title: str = Field(..., description="Human readable strategy name")
    description: str | None = Field(None, description="Optional description for the strategy")
    file_path: str | None = Field(
        None, description="Filesystem path of the backing strategy source file",
    )
    symbol: str | None = Field(
        None, description="Primary trading contract or symbol associated with the strategy"
    )
    instrument: str | None = Field(
        None,
        description="Optional instrument identifier forwarded to downstream services",
    )
    enabled: bool = Field(True, description="Whether the strategy should start enabled")
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Initial parameter overrides to apply",
    )
    schedule: StrategyScheduleConfig | None = Field(
        None,
        description="Optional trading schedule configuration",
    )
    auto_start: bool = Field(False, description="Whether the strategy should start automatically")
    ignore_schedule: bool = Field(
        False,
        description="Start immediately even if outside the configured schedule",
    )

    def to_payload(self) -> dict[str, Any]:
        file_path = self._normalise_file_path(self.file_path)
        payload = {
            "strategy_id": self.strategy_id,
            "strategy_type": self.strategy_type,
            "title": self.title,
            "description": self.description,
            "file_path": file_path,
            "symbol": self.symbol,
            "instrument": self.instrument,
            "enabled": self.enabled,
            "parameters": self.parameters,
            "auto_start": self.auto_start,
            "ignore_schedule": self.ignore_schedule,
        }
        if self.schedule is not None:
            payload["schedule"] = self.schedule.to_payload()
        if file_path is not None:
            payload["filePath"] = file_path
        return payload

    @staticmethod
    def _normalise_file_path(value: str | None) -> str | None:
        if value in (None, "", b""):
            return None
        text = str(value).strip()
        if not text:
            return None
        return text.replace("\\", "/")


class StrategyDeleteResponse(BaseModel):
    """Payload returned when a strategy is deleted."""

    model_config = ConfigDict(extra="ignore")

    status: str = Field(..., description="Deletion status returned by the service")


class StrategyParameterUpdateRequest(BaseModel):
    """Payload accepted when updating strategy parameters."""

    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Parameter overrides to apply",
    )


class StrategyScheduleUpdateRequest(BaseModel):
    """Payload accepted when updating strategy schedules."""

    skip_weekends: bool | None = Field(
        None, description="Optional flag to enable or disable weekend trading"
    )
    windows: list[StrategyScheduleWindow] | None = Field(
        None,
        description="Optional list of windows replacing the existing schedule",
    )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.skip_weekends is not None:
            payload["skip_weekends"] = self.skip_weekends
        if self.windows is not None:
            payload["windows"] = [window.to_payload() for window in self.windows]
        return payload


class StrategySummaryUpdateRequest(BaseModel):
    """Payload accepted when updating summary metadata."""

    model_config = ConfigDict(populate_by_name=True)

    primary_symbol: str | None = Field(
        default=None, alias="primary_symbol", description="Primary symbol override"
    )
    data_source: str | None = Field(
        default=None, alias="data_source", description="Preferred market data source"
    )
    trigger_count: int | None = Field(
        default=None, alias="trigger_count", description="Total trigger count"
    )
    last_triggered_at: datetime | str | None = Field(
        default=None,
        alias="last_triggered_at",
        description="Timestamp of the latest trigger event",
    )
    strategy_origin: str | None = Field(
        default=None,
        alias="strategy_origin",
        description="Strategy origin classification",
    )
    schedule_timezone: str | None = Field(
        default=None,
        alias="schedule_timezone",
        description="Timezone identifier applied to the strategy schedule",
    )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for name, field in self.__class__.model_fields.items():
            if name not in self.model_fields_set:
                continue
            value = getattr(self, name)
            if isinstance(value, datetime):
                value = value.isoformat()
            payload[field.alias or name] = value
        return payload


class StrategyRiskSettingsRequest(BaseModel):
    """Payload accepted when mutating strategy risk settings."""

    model_config = ConfigDict(populate_by_name=True)

    max_position: int | None = Field(
        default=None, alias="max_position", description="Maximum open position size"
    )
    forbid_pyramiding: bool | None = Field(
        default=None,
        alias="forbid_pyramiding",
        description="Whether to forbid pyramiding into positions",
    )
    loss_threshold: float | None = Field(
        default=None, alias="loss_threshold", description="Loss threshold trigger"
    )
    loss_duration_minutes: int | None = Field(
        default=None,
        alias="loss_duration_minutes",
        description="Duration in minutes the loss must persist",
    )
    notify_on_breach: bool | None = Field(
        default=None,
        alias="notify_on_breach",
        description="Whether to notify when a breach occurs",
    )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for name, field in self.__class__.model_fields.items():
            if name not in self.model_fields_set:
                continue
            payload[field.alias or name] = getattr(self, name)
        return payload


class StrategyRiskLogEntry(BaseModel):
    """Structured representation of a downstream risk log entry."""

    timestamp: str | None = Field(
        default=None, description="Timestamp when the risk event was recorded"
    )
    level: str | None = Field(
        default=None, description="Logging level associated with the event"
    )
    action: str | None = Field(
        default=None, description="Risk action that was evaluated or triggered"
    )
    status: str | None = Field(
        default=None, description="Outcome status produced by the risk engine"
    )
    message: str = Field(..., description="Human readable risk log message")
    context: dict[str, Any] | None = Field(
        default=None, description="Optional contextual metadata for the event"
    )


class StrategyRiskLogsResponse(BaseModel):
    """Paginated collection of strategy risk log entries."""

    strategy_id: str | int = Field(
        ..., description="Identifier of the strategy associated with the logs"
    )
    page: int = Field(..., description="Current page number being returned")
    page_size: int = Field(..., description="Maximum number of entries per page")
    total: int = Field(..., description="Total number of log entries available")
    has_next: bool = Field(..., description="Whether additional pages are available")
    generated_at: str = Field(
        ..., description="Timestamp when the downstream service generated the response"
    )
    entries: list[StrategyRiskLogEntry] = Field(
        default_factory=list,
        description="Collection of risk log entries returned by the service",
    )


class ScannerChildSelectionRequest(BaseModel):
    """Payload describing a scanner selection to apply downstream."""

    model_config = ConfigDict(extra="allow")

    symbol: str = Field(..., description="Symbol selected by the scanner")
    rank: int = Field(..., ge=0, description="Rank assigned by the scanner feed")
    score: float | None = Field(
        default=None, description="Optional score returned by the scanner",
    )
    contract_id: int | None = Field(
        default=None, description="Optional contract identifier returned",
    )
    details: dict[str, Any] | None = Field(
        default=None, description="Additional metadata associated with the selection",
    )

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(exclude_none=True)
        extra = getattr(self, "model_extra", None) or {}
        if extra:
            payload.update(extra)
        return payload


class ScannerChildrenUpdateRequest(BaseModel):
    """Payload accepted when synchronising scanner child strategies."""

    model_config = ConfigDict(extra="allow")

    selections: list[ScannerChildSelectionRequest] = Field(
        default_factory=list,
        description="Ordered collection of selections to activate",
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Optional metadata applied to the parent hierarchy entry",
    )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "selections": [selection.to_payload() for selection in self.selections],
        }
        if self.metadata is not None:
            payload["metadata"] = dict(self.metadata)
        extra = getattr(self, "model_extra", None) or {}
        if extra:
            payload.update(extra)
        return payload


class ScannerProfileUpdateRequest(BaseModel):
    """Payload accepted when updating a scanner subscription profile."""

    model_config = ConfigDict(extra="allow")

    instrument: str | None = Field(
        default=None, description="Instrument type requested from the scanner",
    )
    location_code: str | None = Field(
        default=None, description="Scanner location code to query",
    )
    scan_code: str | None = Field(
        default=None, description="Scanner query code to execute",
    )
    number_of_rows: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of rows to request from the scanner",
    )
    filters: dict[str, Any] | None = Field(
        default=None, description="Optional filter overrides applied to the scanner",
    )
    tag_filters: dict[str, Any] | None = Field(
        default=None,
        description="Explicit tag filter mapping persisted with the profile",
    )

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        extra = getattr(self, "model_extra", None) or {}
        if extra:
            payload.update(extra)
        return payload


class ScannerScheduleUpdateRequest(BaseModel):
    """Payload accepted when updating a scanner execution schedule."""

    model_config = ConfigDict(extra="allow")

    frequency: str | None = Field(
        default=None, description="Schedule frequency (daily, weekly, monthly)",
    )
    time_of_day: str | None = Field(
        default=None, description="Time of day the scanner should run",
    )
    timezone: str | None = Field(
        default=None, description="Timezone identifier for the scheduled run",
    )
    weekdays: list[int | str] | None = Field(
        default=None,
        description="Weekday identifiers applied to weekly schedules",
    )
    day_of_month: int | None = Field(
        default=None, description="Day of month used for monthly schedules",
    )
    offset_seconds: int | None = Field(
        default=None,
        description="Number of seconds to offset the scheduled trigger",
    )

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        extra = getattr(self, "model_extra", None) or {}
        if extra:
            payload.update(extra)
        return payload


class ScannerChildConfigUpdateRequest(BaseModel):
    """Payload accepted when updating scanner child template configuration."""

    child_strategy_type: str | None = Field(
        default=None,
        description="Template identifier used for spawned child strategies",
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

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if "child_strategy_type" in self.model_fields_set:
            payload["child_strategy_type"] = self.child_strategy_type
        if "child_parameters" in self.model_fields_set:
            payload["child_parameters"] = self.child_parameters
        if "max_children" in self.model_fields_set:
            payload["max_children"] = self.max_children
        if "selection_limit" in self.model_fields_set:
            payload["selection_limit"] = self.selection_limit
        return payload


def _get_strategy_client(request: Request) -> StrategyServiceClient:
    client = getattr(request.app.state, "strategy_client", None)
    if client is None or not callable(getattr(client, "_request", None)):
        base_url = getattr(request.app.state, "strategy_client_url", None)
        if base_url is None and client is not None:
            base_url = getattr(client, "_base_url", None)
        if not (isinstance(base_url, str) and base_url.strip()):
            settings = getattr(request.app.state, "settings", None)
            settings_url = None
            if settings is not None:
                settings_url = getattr(settings, "strategy_service_url", None)
            if isinstance(settings_url, str) and settings_url.strip():
                base_url = settings_url.rstrip("/")
            else:
                snapshot = getattr(request.app.state, "service_discovery_snapshot", None)
                resolved = snapshot.get("resolved") if isinstance(snapshot, Mapping) else None
                entry = resolved.get("strategy") if isinstance(resolved, Mapping) else None
                url_value = entry.get("url") if isinstance(entry, Mapping) else None
                if isinstance(url_value, str) and url_value.strip():
                    base_url = url_value.rstrip("/")
        timeout_val = getattr(request.app.state, "strategy_client_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            try:
                client = StrategyServiceClient(
                    base_url,
                    timeout=timeout_val or 5.0,
                    long_request_timeout=timeout_val or 5.0,
                )
                request.app.state.strategy_client = client
                request.app.state.strategy_client_url = getattr(client, "_base_url", None)
                if timeout_val is None:
                    request.app.state.strategy_client_timeout = getattr(client, "_timeout", None)
            except Exception as exc:
                try:
                    LOGGER.exception(
                        "strategy.routes.client_init_failed path=%s base_url=%s error=%s",
                        request.url.path,
                        base_url,
                        exc,
                    )
                except Exception:
                    pass
        if not callable(getattr(client, "_request", None)):
            try:
                already_logged = bool(getattr(request.app.state, "strategy_client_stub_logged", False))
            except Exception:
                already_logged = False
            if not already_logged:
                try:
                    LOGGER.warning(
                        "strategy.routes.client_stub_configured path=%s base_url=%s",
                        request.url.path,
                        base_url,
                    )
                except Exception:
                    pass
                try:
                    request.app.state.strategy_client_stub_logged = True
                except Exception:
                    pass
            if isinstance(base_url, str) and base_url.strip():
                try:
                    stub = SimpleNamespace(
                        _base_url=base_url,
                        _timeout=timeout_val or 5.0,
                    )
                    request.app.state.strategy_client = stub
                    client = stub
                except Exception:
                    pass
            else:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Strategy service client is misconfigured",
                )
    try:
        base_url = getattr(client, "_base_url", None)
        LOGGER.debug(
            "strategy.routes.client_ready path=%s base_url=%s",
            request.url.path,
            base_url,
        )
    except Exception:
        pass
    return client


def _handle_response_error(exc: StrategyServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


async def _execute_strategy_command(
    request: Request,
    strategy_id: str,
    *,
    action: Literal["start", "stop"],
    ignore_schedule: bool = False,
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    try:
        if action == "start":
            record = await client.start_strategy(
                strategy_id, ignore_schedule=ignore_schedule
            )
        else:
            record = await client.stop_strategy(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                if action == "start":
                    params = {"ignore_schedule": str(ignore_schedule).lower()} if ignore_schedule else None
                    resp = await hc.post(f"/strategies/{strategy_id}/start", params=params)
                else:
                    resp = await hc.post(f"/strategies/{strategy_id}/stop")
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload = resp.json()
                if isinstance(payload, Mapping):
                    record_map = payload.get("strategy")
                    if isinstance(record_map, Mapping):
                        return StrategyDetailResponse(strategy=StrategyDetailResponse.model_validate({"strategy": record_map}).strategy)
                resp_detail = await hc.get(f"/strategies/{strategy_id}")
                if resp_detail.status_code >= 400:
                    raise HTTPException(status_code=resp_detail.status_code, detail=None)
                detail_payload = resp_detail.json()
                if isinstance(detail_payload, Mapping):
                    record_map = detail_payload.get("strategy")
                    if isinstance(record_map, Mapping):
                        return StrategyDetailResponse(strategy=StrategyDetailResponse.model_validate({"strategy": record_map}).strategy)
                    return StrategyDetailResponse(strategy=StrategyDetailResponse.model_validate({"strategy": detail_payload}).strategy)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc
    return StrategyDetailResponse(strategy=record)


def _merge_strategy_files(
    primary: StrategyFileList, secondary: StrategyFileList
) -> StrategyFileList:
    seen = {entry.path for entry in primary.files}
    combined = list(primary.files)
    for entry in secondary.files:
        if entry.path in seen:
            continue
        combined.append(entry)
        seen.add(entry.path)
    combined.sort(key=lambda entry: entry.path)
    return StrategyFileList(files=combined)


def _merge_strategy_templates(
    primary: StrategyTemplateList, secondary: StrategyTemplateList
) -> StrategyTemplateList:
    entries: dict[str, StrategyTemplatePayload] = {}

    def _add(template: StrategyTemplatePayload) -> None:
        if template.identifier in entries:
            return
        entries[template.identifier] = StrategyTemplatePayload.model_validate(
            template.model_dump()
        )

    for template in primary.templates:
        _add(template)
    for template in secondary.templates:
        _add(template)

    ordered = sorted(
        entries.values(),
        key=lambda template: (template.name or template.identifier).lower(),
    )
    return StrategyTemplateList(templates=ordered)


@router.get(
    "/templates",
    response_model=StrategyTemplateList,
    summary="List available strategy templates",
)
async def list_strategy_templates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyTemplateList:
    local_listing = discover_local_strategy_templates()

    client = getattr(request.app.state, "strategy_client", None)
    if not isinstance(client, StrategyServiceClient):
        return local_listing
    try:
        remote_listing = await client.list_templates()
    except StrategyServiceUnavailable:
        return local_listing
    except StrategyServiceResponseError as exc:
        if exc.status_code >= 500:
            return local_listing
        raise _handle_response_error(exc) from exc

    if not remote_listing.templates:
        return local_listing
    return _merge_strategy_templates(remote_listing, local_listing)


@router.get(
    "/files",
    response_model=StrategyFileList,
    summary="List available strategy files",
)
async def list_strategy_files(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyFileList:
    local_listing = discover_strategy_files()
    client = getattr(request.app.state, "strategy_client", None)
    if not isinstance(client, StrategyServiceClient):
        return local_listing
    try:
        remote_listing = await client.list_strategy_files()
    except StrategyServiceUnavailable:
        return local_listing
    except StrategyServiceResponseError as exc:
        if exc.status_code >= 500:
            return local_listing
        raise _handle_response_error(exc) from exc
    if not remote_listing.files:
        return local_listing
    return _merge_strategy_files(remote_listing, local_listing)


@router.get(
    "/scanner/metadata",
    response_model=ScannerMetadataResponse,
    summary="Fetch available scanner enumerations",
)
async def get_scanner_metadata(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ScannerMetadataResponse:
    client = _get_strategy_client(request)

    cached: _ScannerMetadataCache | None = getattr(
        request.app.state, _SCANNER_METADATA_CACHE_ATTR, None
    )
    now = datetime.now(timezone.utc)
    if (
        isinstance(cached, _ScannerMetadataCache)
        and now - cached.fetched_at <= _SCANNER_METADATA_CACHE_TTL
    ):
        return cached.payload

    async with _SCANNER_METADATA_CACHE_LOCK:
        cached = getattr(request.app.state, _SCANNER_METADATA_CACHE_ATTR, None)
        if (
            isinstance(cached, _ScannerMetadataCache)
            and now - cached.fetched_at <= _SCANNER_METADATA_CACHE_TTL
        ):
            return cached.payload
        try:
            payload = await client.get_scanner_metadata()
        except StrategyServiceUnavailable as exc:
            if isinstance(cached, _ScannerMetadataCache):
                try:
                    LOGGER.warning(
                        "strategy.scanner.metadata.unavailable_using_cache error=%s", exc
                    )
                except Exception:
                    pass
                return cached.payload
            try:
                LOGGER.warning(
                    "strategy.scanner.metadata.unavailable_using_fallback error=%s",
                    exc,
                )
            except Exception:
                pass
            fallback = _build_scanner_metadata_fallback()
            setattr(
                request.app.state,
                _SCANNER_METADATA_CACHE_ATTR,
                _ScannerMetadataCache(payload=fallback, fetched_at=now),
            )
            return fallback
        except StrategyServiceResponseError as exc:
            if exc.status_code >= 500:
                if isinstance(cached, _ScannerMetadataCache):
                    try:
                        LOGGER.warning(
                            "strategy.scanner.metadata.error_using_cache status=%s detail=%s",
                            exc.status_code,
                            exc.detail,
                        )
                    except Exception:
                        pass
                    return cached.payload
                try:
                    LOGGER.warning(
                        "strategy.scanner.metadata.error_using_fallback status=%s detail=%s",
                        exc.status_code,
                        exc.detail,
                    )
                except Exception:
                    pass
                fallback = _build_scanner_metadata_fallback()
                setattr(
                    request.app.state,
                    _SCANNER_METADATA_CACHE_ATTR,
                    _ScannerMetadataCache(payload=fallback, fetched_at=now),
                )
                return fallback
            raise _handle_response_error(exc) from exc
        except Exception as exc:  # pragma: no cover - defensive fallback
            if isinstance(cached, _ScannerMetadataCache):
                try:
                    LOGGER.warning(
                        "strategy.scanner.metadata.unexpected_error_using_cache error=%s",
                        exc,
                    )
                except Exception:
                    pass
                return cached.payload
            try:
                LOGGER.exception(
                    "strategy.scanner.metadata.unexpected_error_using_fallback"
                )
            except Exception:
                pass
            fallback = _build_scanner_metadata_fallback()
            setattr(
                request.app.state,
                _SCANNER_METADATA_CACHE_ATTR,
                _ScannerMetadataCache(payload=fallback, fetched_at=now),
            )
            return fallback

        setattr(
            request.app.state,
            _SCANNER_METADATA_CACHE_ATTR,
            _ScannerMetadataCache(payload=payload, fetched_at=now),
        )
        return payload


@router.post(
    "/scanner/metadata/refresh",
    response_model=ScannerMetadataResponse,
    summary="Force refresh of the scanner metadata cache",
)
async def refresh_scanner_metadata(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ScannerMetadataResponse:
    client = _get_strategy_client(request)
    try:
        payload = await client.refresh_scanner_metadata()
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    setattr(
        request.app.state,
        _SCANNER_METADATA_CACHE_ATTR,
        _ScannerMetadataCache(payload=payload, fetched_at=datetime.now(timezone.utc)),
    )
    return payload


@router.get(
    "",
    response_model=StrategyListResponse,
    summary="List registered strategies",
)
async def list_strategies(
    request: Request,
    compact: bool = Query(False, description="Return compact strategy records"),
    sections: str = Query("", description="Optional comma-separated sections to include (e.g. 'summary,metrics')"),
    period: str = Query("day", description="Performance period for summary and metrics"),
    refresh: bool = Query(False, description="Force realtime recomputation for summary/metrics (bypass caches)"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyListResponse:
    client = _get_strategy_client(request)

    async def _legacy_list_strategies(attr_exc: AttributeError) -> StrategyListResponse:
        base_url = (
            getattr(request.app.state, "strategy_client_url", None)
            or getattr(client, "_base_url", None)
        )
        timeout_val = (
            getattr(request.app.state, "strategy_client_timeout", None)
            or getattr(client, "_timeout", None)
        )
        if not isinstance(base_url, str) or not base_url.strip():
            LOGGER.exception(
                "strategy.routes.list.client_unavailable path=%s status=%s",
                request.url.path,
                status.HTTP_503_SERVICE_UNAVAILABLE,
                exc_info=attr_exc,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Strategy service client is unavailable",
            ) from attr_exc

        try:
            import httpx
            async with httpx.AsyncClient(
                base_url=base_url, timeout=timeout_val or 5.0
            ) as hc:
                resp = await hc.get("/strategies")
                if resp.status_code >= 400:
                    raise StrategyServiceResponseError(resp.status_code, None)
                data = resp.json()
                try:
                    return StrategyListResponse.model_validate(data)
                except Exception as exc:
                    LOGGER.exception(
                        "strategy.routes.list.legacy_invalid_response path=%s status=%s",
                        request.url.path,
                        resp.status_code,
                        exc_info=exc,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail="Invalid response when listing strategies",
                    ) from exc
        except StrategyServiceResponseError:
            raise
        except Exception as exc:
            LOGGER.exception(
                "strategy.routes.list.legacy_failed path=%s status=%s",
                request.url.path,
                status.HTTP_502_BAD_GATEWAY,
                exc_info=exc,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to list strategies via legacy client",
            ) from exc

    try:
        try:
            payload = await client.list_strategies()
        except AttributeError as attr_exc:
            payload = await _legacy_list_strategies(attr_exc)
        except (StrategyServiceUnavailable, StrategyServiceResponseError):
            raise
        except Exception as exc:
            LOGGER.exception(
                "strategy.routes.list.validation_failed path=%s sections=%s period=%s refresh=%s status=%s",
                request.url.path,
                sections,
                period,
                refresh,
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                exc_info=exc,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to list strategies",
            ) from exc
        if not compact:
            return payload
        strategies = []
        include_summary = "summary" in {s.strip() for s in sections.split(",") if s.strip()}
        include_metrics = "metrics" in {s.strip() for s in sections.split(",") if s.strip()}
        snapshot = getattr(request.app.state, "strategy_market_data_snapshot", None)
        snapshot_items: list[Mapping[str, Any]] = []
        if isinstance(snapshot, Mapping):
            items = snapshot.get("subscriptions") or snapshot.get("items") or []
            if isinstance(items, list):
                snapshot_items = [i for i in items if isinstance(i, Mapping)]
        if isinstance(payload, BaseModel):
            payload_data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        elif isinstance(payload, dict):
            payload_data = payload
        else:
            payload_data = {"strategies": []}
        index_id_pairs: list[tuple[int, str]] = []
        for raw in payload_data.get("strategies", []):
            item = (
                raw.model_dump() if isinstance(raw, BaseModel) and hasattr(raw, "model_dump")
                else (raw.dict() if isinstance(raw, BaseModel) else raw)
            )
            if not isinstance(item, dict):
                continue
            strategy_id = item.get("id") or item.get("strategy_id")
            compact_item = {
                "id": item.get("id") or item.get("strategy_id"),
                "name": item.get("name"),
                "title": item.get("title"),
                "symbol": item.get("symbol"),
                "enabled": item.get("enabled"),
                "active": item.get("active"),
                "state": item.get("state"),
                "mode": item.get("mode"),
                "strategy_type": item.get("strategy_type") or item.get("template"),
                "last_signal": item.get("last_signal"),
                "updated_at": item.get("updated_at"),
                "is_kline_strategy": item.get("is_kline_strategy"),
                "data_feed_mode": item.get("data_feed_mode"),
                **({
                    "metrics": item.get("metrics"),
                    "metrics_updated_at": item.get("metrics_updated_at")
                } if include_metrics else {}),
            }
            if include_summary and isinstance(item.get("performance"), dict):
                perf = item["performance"]
                summary = perf.get("summary") if isinstance(perf.get("summary"), dict) else None
                if summary is not None:
                    compact_item["performance"] = {"summary": summary, "period": perf.get("period")}
            if snapshot_items and compact_item.get("symbol"):
                symbol = str(compact_item.get("symbol") or "")
                for si in snapshot_items:
                    s = si.get("symbol") or si.get("id")
                    if s and str(s) == symbol:
                        refreshed = si.get("updatedAt") or si.get("updated_at")
                        timeframe = si.get("timeframe") or si.get("interval")
                        compact_item["subscription_status"] = [{
                            "symbol": symbol,
                            "interval": timeframe if isinstance(timeframe, str) else None,
                            "subscribed_at": si.get("startedAt") or si.get("subscribed_at") or si.get("subscribedAt"),
                            "refreshed_at": refreshed,
                        }]
                        break
            strategies.append(compact_item)
            if strategy_id:
                index_id_pairs.append((len(strategies) - 1, str(strategy_id)))

        if include_metrics and index_id_pairs and not refresh:
            results: list[Any] = []
            try:
                tasks = [client.get_realtime_metrics(i, period=period) for _, i in index_id_pairs]
                results = await asyncio.gather(*tasks, return_exceptions=True)
            except AttributeError:
                base_url = getattr(client, "_base_url", None)
                timeout_val = getattr(client, "_timeout", None)
                if isinstance(base_url, str) and base_url.strip():
                    try:
                        import httpx
                        async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                            for _, sid in index_id_pairs:
                                try:
                                    r = await hc.get(f"/strategies/{sid}/metrics", params={"period": period})
                                    results.append(r.json())
                                except Exception as item_exc:
                                    results.append(item_exc)
                    except Exception as exc:
                        results = [exc for _ in index_id_pairs]
                else:
                    results = [Exception("strategy client unavailable") for _ in index_id_pairs]
            for (idx, _), res in zip(index_id_pairs, results):
                if isinstance(res, Exception):
                    try:
                        LOGGER.warning(
                            "strategy.routes.metrics.realtime_failed index=%s error=%s",
                            idx,
                            res,
                        )
                    except Exception:
                        pass
                    continue
                data = res.model_dump() if hasattr(res, "model_dump") else (
                    res.dict() if hasattr(res, "dict") else res
                )
                if isinstance(data, Mapping):
                    metrics_payload = data.get("metrics")
                    updated = data.get("updated_at") or data.get("updatedAt")
                    if metrics_payload is not None:
                        strategies[idx]["metrics"] = metrics_payload
                    if updated is not None:
                        strategies[idx]["metrics_updated_at"] = updated

        if include_summary and index_id_pairs:
            if refresh:
                try:
                    now = datetime.now(timezone.utc)
                    start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
                    params: dict[str, Any] = {
                        "start_date": start,
                        "end_date": now,
                        "strategy_ids": [int(i) if str(i).isdigit() else i for _, i in index_id_pairs],
                    }
                    eval_response: Any
                    try:
                        eval_response = await client._request(
                            "GET",
                            "/strategies/performance/evaluate",
                            params=params,
                        )
                    except AttributeError:
                        base_url = getattr(client, "_base_url", None)
                        timeout_val = getattr(client, "_timeout", None)
                        import httpx
                        async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                            resp = await hc.get("/strategies/performance/evaluate", params=params)
                            if resp.status_code >= 400:
                                raise StrategyServiceResponseError(resp.status_code, None)
                            eval_response = resp.json()
                    if isinstance(eval_response, Mapping):
                        entries = eval_response.get("strategies")
                        if isinstance(entries, list):
                            id_to_index: dict[str, int] = {str(i): idx for (idx, i) in index_id_pairs}
                            for entry in entries:
                                if not isinstance(entry, Mapping):
                                    continue
                                sid = entry.get("strategy_id") or entry.get("id")
                                if sid is None:
                                    continue
                                idx = id_to_index.get(str(sid))
                                if idx is None:
                                    continue
                                summary = entry.get("summary") if isinstance(entry.get("summary"), Mapping) else None
                                if summary is not None:
                                    strategies[idx]["performance"] = {"summary": summary, "period": period}
                except Exception as exc:
                    try:
                        LOGGER.warning(
                            "strategy.routes.summary.refresh_failed count=%s period=%s error=%s",
                            len(index_id_pairs),
                            period,
                            exc,
                        )
                    except Exception:
                        pass
            else:
                results: list[Any] = []
                try:
                    tasks = [client.get_performance(i, period=period, page=1, page_size=1) for _, i in index_id_pairs]
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                except AttributeError:
                    base_url = getattr(client, "_base_url", None)
                    timeout_val = getattr(client, "_timeout", None)
                    if isinstance(base_url, str) and base_url.strip():
                        try:
                            import httpx
                            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                                for _, sid in index_id_pairs:
                                    try:
                                        r = await hc.get(f"/strategies/{sid}/performance", params={"period": period, "page": 1, "page_size": 1})
                                        results.append(r.json())
                                    except Exception as item_exc:
                                        results.append(item_exc)
                        except Exception as exc:
                            results = [exc for _ in index_id_pairs]
                    else:
                        results = [Exception("strategy client unavailable") for _ in index_id_pairs]
                for (idx, _), res in zip(index_id_pairs, results):
                    if isinstance(res, Exception):
                        try:
                            LOGGER.warning(
                                "strategy.routes.summary.fetch_failed index=%s period=%s error=%s",
                                idx,
                                period,
                                res,
                            )
                        except Exception:
                            pass
                        continue
                    data = res.model_dump() if hasattr(res, "model_dump") else (
                        res.dict() if hasattr(res, "dict") else res
                    )
                    if isinstance(data, Mapping):
                        summary = data.get("summary") if isinstance(data.get("summary"), Mapping) else None
                        if summary is not None:
                            strategies[idx]["performance"] = {"summary": summary, "period": period}
        if index_id_pairs:
            try:
                risk_results: list[Any] = []
                try:
                    risk_tasks = [client.get_risk_settings(i) for _, i in index_id_pairs]
                    risk_results = await asyncio.gather(*risk_tasks, return_exceptions=True)
                except AttributeError:
                    base_url = getattr(client, "_base_url", None)
                    timeout_val = getattr(client, "_timeout", None)
                    if isinstance(base_url, str) and base_url.strip():
                        import httpx
                        async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                            for _, sid in index_id_pairs:
                                try:
                                    r = await hc.get(f"/strategies/{sid}/risk-settings")
                                    risk_results.append(r.json())
                                except Exception as item_exc:
                                    risk_results.append(item_exc)
                    else:
                        risk_results = [Exception("strategy client unavailable") for _ in index_id_pairs]
                for (idx, _), res in zip(index_id_pairs, risk_results):
                    if isinstance(res, Exception):
                        try:
                            LOGGER.warning(
                                "strategy.routes.risk.fetch_failed index=%s error=%s",
                                idx,
                                res,
                            )
                        except Exception:
                            pass
                        continue
                    r = res.model_dump() if hasattr(res, "model_dump") else (
                        res.dict() if hasattr(res, "dict") else res
                    )
                    if not isinstance(r, Mapping):
                        continue
                    sl = r.get("stop_loss_price")
                    tp = r.get("take_profit_price")
                    metrics_map = strategies[idx].get("metrics")
                    if not isinstance(metrics_map, Mapping):
                        metrics_map = {}
                    if sl is not None:
                        metrics_map["stop_loss_price"] = sl
                        if metrics_map.get("sl_price") is None:
                            metrics_map["sl_price"] = sl
                    if tp is not None:
                        metrics_map["take_profit_price"] = tp
                        if metrics_map.get("tp_price") is None:
                            metrics_map["tp_price"] = tp
                    strategies[idx]["metrics"] = metrics_map
            except Exception as exc:
                try:
                    LOGGER.warning(
                        "strategy.routes.risk.aggregate_failed count=%s error=%s",
                        len(index_id_pairs),
                        exc,
                    )
                except Exception:
                    pass
            await _attach_runtime_stop_levels(client, strategies, index_id_pairs)
        return {"strategies": strategies}
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=list_strategies path=%s compact=%s sections=%s period=%s refresh=%s error=%s",
                request.url.path,
                compact,
                sections,
                period,
                refresh,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        try:
            LOGGER.warning(
                "strategy.routes.response_error endpoint=list_strategies path=%s compact=%s sections=%s period=%s refresh=%s status=%s detail=%s",
                request.url.path,
                compact,
                sections,
                period,
                refresh,
                exc.status_code,
                exc.detail,
            )
        except Exception:
            pass
        raise _handle_response_error(exc) from exc
    except HTTPException as exc:
        LOGGER.exception(
            "strategy.routes.list.http_error path=%s status=%s detail=%s",
            request.url.path,
            exc.status_code,
            exc.detail,
        )
        raise
    except Exception as exc:
        LOGGER.exception(
            "strategy.routes.list.unhandled_error path=%s status=%s",
            request.url.path,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            exc_info=exc,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error when listing strategies",
        ) from exc


@router.get(
    "/{strategy_id}",
    summary="Fetch complete strategy detail",
)
async def get_strategy_detail(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.get_strategy_detail(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            try:
                import httpx
                async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                    resp = await hc.get(f"/strategies/{strategy_id}")
                    if resp.status_code >= 400:
                        raise HTTPException(status_code=resp.status_code, detail=None)
                    payload = resp.json()
                    return payload if isinstance(payload, Mapping) else {"strategy": payload}
            except Exception as req_exc:
                try:
                    LOGGER.warning(
                        "strategy.routes.detail.fallback_failed strategy_id=%s path=%s error=%s",
                        strategy_id,
                        request.url.path,
                        req_exc,
                    )
                except Exception:
                    pass
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Strategy service fallback failed") from req_exc
        try:
            LOGGER.warning(
                "strategy.routes.detail.client_unavailable strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=StrategyDetailResponse,
    summary="Create a new strategy",
)
async def create_strategy(
    request: Request,
    payload: StrategyCreateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    try:
        record = await client.create_strategy(payload.to_payload())
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.post("/strategies", json=payload.to_payload())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                data = resp.json()
                record_map = data.get("strategy") if isinstance(data, Mapping) else None
                if isinstance(record_map, Mapping):
                    return StrategyDetailResponse.model_validate({"strategy": record_map})
                return StrategyDetailResponse.model_validate({"strategy": data})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc
    return StrategyDetailResponse(strategy=record)


@router.put(
    "/{strategy_id}",
    response_model=StrategyDetailResponse,
    summary="Update an existing strategy",
)
async def update_strategy(
    strategy_id: str,
    request: Request,
    payload: StrategyCreateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    try:
        record = await client.update_strategy(strategy_id, payload.to_payload())
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.put(f"/strategies/{strategy_id}", json=payload.to_payload())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                data = resp.json()
                record_map = data.get("strategy") if isinstance(data, Mapping) else None
                if isinstance(record_map, Mapping):
                    return StrategyDetailResponse.model_validate({"strategy": record_map})
                return StrategyDetailResponse.model_validate({"strategy": data})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc
    return StrategyDetailResponse(strategy=record)


@router.post(
    "/{strategy_id}/summary",
    summary="Update strategy summary metadata",
)
async def update_strategy_summary(
    strategy_id: str,
    request: Request,
    payload: StrategySummaryUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        body = payload.to_payload()
        # Extract schedule timezone if provided and apply it via the schedule endpoint
        schedule_tz = body.pop("schedule_timezone", None)
        if isinstance(schedule_tz, str) and schedule_tz:
            await client.update_schedule(strategy_id, {"timezone": schedule_tz})
        # Proceed with summary updates and return the downstream response
        return await client.update_summary(strategy_id, body)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        body = payload.to_payload()
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                schedule_tz = body.pop("schedule_timezone", None)
                if isinstance(schedule_tz, str) and schedule_tz:
                    resp_sched = await hc.post(f"/strategies/{strategy_id}/schedule", json={"timezone": schedule_tz})
                    if resp_sched.status_code >= 400:
                        raise HTTPException(status_code=resp_sched.status_code, detail=None)
                resp = await hc.post(f"/strategies/{strategy_id}/summary", json=body)
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                data = resp.json()
                return data if isinstance(data, Mapping) else {"status": "ok"}
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.get(
    "/{strategy_id}/children",
    response_model=ScannerChildrenResponse,
    summary="List scanner child strategies",
)
async def get_scanner_children(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ScannerChildrenResponse:
    client = _get_strategy_client(request)
    try:
        return await client.get_scanner_children(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(f"/strategies/{strategy_id}/children")
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload = resp.json()
                return ScannerChildrenResponse.model_validate(payload)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.post(
    "/{strategy_id}/children",
    response_model=ScannerChildrenResponse,
    summary="Synchronise scanner child strategies",
)
async def sync_scanner_children(
    strategy_id: str,
    request: Request,
    payload: ScannerChildrenUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ScannerChildrenResponse:
    client = _get_strategy_client(request)
    try:
        return await client.sync_scanner_children(
            strategy_id, payload.to_payload()
        )
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.post(f"/strategies/{strategy_id}/children", json=payload.to_payload())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload_data = resp.json()
                return ScannerChildrenResponse.model_validate(payload_data)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.get(
    "/{strategy_id}/scanner/summary",
    response_model=ScannerSummaryResponse,
    summary="Fetch latest scanner run summary",
)
async def get_scanner_summary(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ScannerSummaryResponse:
    client = _get_strategy_client(request)
    try:
        return await client.get_scanner_summary(strategy_id)
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=scanner.summary strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(f"/strategies/{strategy_id}/scanner/summary")
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload = resp.json()
                return ScannerSummaryResponse.model_validate(payload)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.api_route(
    "/{strategy_id}/scanner/profile",
    methods=["PATCH", "PUT"],
    summary="Update scanner subscription profile",
)
async def update_scanner_profile(
    strategy_id: str,
    request: Request,
    payload: ScannerProfileUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.update_scanner_profile(
            strategy_id, payload.to_payload()
        )
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.patch(f"/strategies/{strategy_id}/scanner/profile", json=payload.to_payload())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                return resp.json()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.api_route(
    "/{strategy_id}/scanner/schedule",
    methods=["PATCH", "PUT"],
    summary="Update scanner execution schedule",
)
async def update_scanner_schedule(
    strategy_id: str,
    request: Request,
    payload: ScannerScheduleUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.update_scanner_schedule(
            strategy_id, payload.to_payload()
        )
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.patch(f"/strategies/{strategy_id}/scanner/schedule", json=payload.to_payload())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                return resp.json()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc

@router.post(
    "/{strategy_id}/subscription/resync",
    summary="Trigger a strategy market data subscription refresh",
)
async def resync_strategy_subscription(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.resync_subscription(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.post(f"/strategies/{strategy_id}/subscription/resync")
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                return resp.json()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.api_route(
    "/{strategy_id}/scanner/child-config",
    methods=["PATCH", "PUT"],
    summary="Update scanner child template configuration",
)
@router.patch(
    "/{strategy_id}/scanner/template",
    summary="Update scanner child template configuration",
)
async def update_scanner_template(
    strategy_id: str,
    request: Request,
    payload: ScannerChildConfigUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.update_scanner_child_config(
            strategy_id, payload.to_payload()
        )
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.patch(f"/strategies/{strategy_id}/scanner/template", json=payload.to_payload())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                return resp.json()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.post(
    "/{strategy_id}/start",
    response_model=StrategyDetailResponse,
    summary="Start a registered strategy",
)
async def start_strategy(
    strategy_id: str,
    request: Request,
    ignore_schedule: bool = Query(
        False,
        description="Ignore the configured schedule when starting",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    return await _execute_strategy_command(
        request,
        strategy_id,
        action="start",
        ignore_schedule=ignore_schedule,
    )


@router.post(
    "/{strategy_id}/stop",
    response_model=StrategyDetailResponse,
    summary="Stop a running strategy",
)
async def stop_strategy(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    return await _execute_strategy_command(
        request,
        strategy_id,
        action="stop",
    )


@router.delete(
    "/{strategy_id}",
    response_model=StrategyDeleteResponse,
    summary="Delete a strategy",
)
async def delete_strategy(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDeleteResponse:
    client = _get_strategy_client(request)
    try:
        payload = await client.delete_strategy(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.delete(f"/strategies/{strategy_id}")
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload = resp.json()
        else:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc

    status_value = str(payload.get("status", "deleted"))
    return StrategyDeleteResponse(status=status_value)


@router.post(
    "/{strategy_id}/parameters",
    response_model=StrategyParametersResponse,
    summary="Update strategy parameters",
)
async def update_strategy_parameters(
    strategy_id: str,
    request: Request,
    payload: StrategyParameterUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyParametersResponse:
    client = _get_strategy_client(request)
    try:
        return await client.update_parameters(strategy_id, payload.model_dump())
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.post(f"/strategies/{strategy_id}/parameters", json=payload.model_dump())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload_data = resp.json()
                return StrategyParametersResponse.model_validate(payload_data)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.post(
    "/{strategy_id}/schedule",
    response_model=StrategyDetailResponse,
    summary="Update strategy schedule",
)
async def update_strategy_schedule(
    strategy_id: str,
    request: Request,
    payload: StrategyScheduleUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyDetailResponse:
    client = _get_strategy_client(request)
    body = payload.to_payload()
    try:
        record = await client.update_schedule(strategy_id, body)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.post(f"/strategies/{strategy_id}/schedule", json=body)
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                data = resp.json()
                record_map = data.get("strategy") if isinstance(data, Mapping) else None
                if isinstance(record_map, Mapping):
                    return StrategyDetailResponse.model_validate({"strategy": record_map})
                return StrategyDetailResponse.model_validate({"strategy": data})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc
    return StrategyDetailResponse(strategy=record)


@router.get(
    "/{strategy_id}/runtime",
    summary="Fetch strategy runtime snapshot",
)
async def get_strategy_runtime(
    strategy_id: str,
    request: Request,
    refresh: bool = Query(False, description="Force refresh the runtime snapshot"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.get_runtime_detail(strategy_id, refresh=refresh)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            try:
                import httpx
                params = {"refresh": "true"} if refresh else None
                async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                    resp = await hc.get(f"/strategies/{strategy_id}/runtime", params=params)
                    if resp.status_code >= 400:
                        raise HTTPException(status_code=resp.status_code, detail=None)
                    payload = resp.json()
                    return payload if isinstance(payload, Mapping) else {"runtime": payload}
            except Exception as req_exc:
                try:
                    LOGGER.warning(
                        "strategy.routes.runtime.fallback_failed strategy_id=%s path=%s error=%s",
                        strategy_id,
                        request.url.path,
                        req_exc,
                    )
                except Exception:
                    pass
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Strategy runtime fallback failed") from req_exc
        try:
            LOGGER.warning(
                "strategy.routes.runtime.client_unavailable strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.get(
    "/{strategy_id}/telemetry",
    response_model=StrategyTelemetryResponse,
    summary="Fetch structured runtime telemetry slices",
)
async def get_strategy_telemetry(
    strategy_id: str,
    request: Request,
    refresh: bool = Query(False, description="Force refresh telemetry before returning"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyTelemetryResponse:
    client = _get_strategy_client(request)
    try:
        runtime_payload = await client.get_runtime_detail(strategy_id, refresh=refresh)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            params = {"refresh": "true"} if refresh else None
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(f"/strategies/{strategy_id}/runtime", params=params)
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                runtime_payload = resp.json()
        else:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc

    containers = _collect_telemetry_containers(runtime_payload)
    fallback_interval = _find_interval_from_containers(containers)

    subscriptions_source = _first_list_from_containers(
        ("subscriptions", "subscription_status", "subscriptionStatus"), containers
    )
    if not subscriptions_source:
        subscriptions_source = _derive_subscription_entries(
            containers, fallback_interval=fallback_interval
        )
    subscriptions = _map_subscription_entries(
        subscriptions_source, fallback_interval=fallback_interval
    )

    signals_source = _first_list_from_containers(
        ("signals", "signal_timeline", "signalTimeline"), containers
    )
    if not signals_source:
        signals_source = _derive_signal_entries(containers)
    signals = _map_signal_entries(signals_source)

    processing_source = _first_list_from_containers(
        ("processing_log", "processingLog", "processing_log_entries"), containers
    )
    if not processing_source:
        processing_source = _derive_processing_log_entries(containers)
    processing_log = _map_processing_log(processing_source)

    refreshed_at_value: Any = None
    for container in containers:
        refreshed_at_value = (
            container.get("refreshed_at")
            or container.get("refreshedAt")
            or container.get("updated_at")
            or container.get("updatedAt")
        )
        timestamp = _timestamp_or_none(refreshed_at_value)
        if timestamp is not None:
            refreshed_at_value = timestamp
            break

    refreshed_at = _timestamp_or_none(refreshed_at_value)

    try:
        LOGGER.debug(
            "strategy.telemetry.refreshed_at normalized input=%r output=%r",
            refreshed_at_value,
            refreshed_at,
        )
    except Exception:
        pass

    return StrategyTelemetryResponse(
        strategy_id=str(strategy_id),
        refreshed_at=refreshed_at,
        subscriptions=subscriptions,
        signals=signals,
        processing_log=processing_log,
    )


@router.get(
    "/{strategy_id}/performance",
    response_model=StrategyPerformancePayload,
    summary="Retrieve strategy performance summary",
)
async def get_strategy_performance(
    strategy_id: str,
    request: Request,
    period: str = Query("day", description="Performance period to summarise"),
    page: int = Query(1, ge=1, description="Page number for order history"),
    page_size: int = Query(50, ge=1, le=500, description="Page size for order history"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyPerformancePayload:
    client = _get_strategy_client(request)
    try:
        return await client.get_performance(
            strategy_id,
            period=period,
            page=page,
            page_size=page_size,
        )
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=performance strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(
                    f"/strategies/{strategy_id}/performance",
                    params={"period": period, "page": page, "page_size": page_size},
                )
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload = resp.json()
                return StrategyPerformancePayload.model_validate(payload)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.get(
    "/{strategy_id}/performance/summary",
    summary="Retrieve strategy performance summary (compatibility endpoint)",
)
async def get_strategy_performance_summary(
    strategy_id: str,
    request: Request,
    period: str = Query("day", description="Performance period to summarise"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Compatibility endpoint that returns performance summary in the format expected by the frontend."""
    client = _get_strategy_client(request)
    try:
        # Call the strategy service's performance/summary endpoint with fallback
        response: Any
        try:
            response = await client._request(
                "GET",
                f"/strategies/{strategy_id}/performance/summary",
                params={"period": period}
            )
        except AttributeError:
            base_url = getattr(request.app.state, "strategy_client_url", None) or getattr(client, "_base_url", None)
            timeout_val = getattr(request.app.state, "strategy_client_timeout", None) or getattr(client, "_timeout", None)
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(
                    f"/strategies/{strategy_id}/performance/summary",
                    params={"period": period}
                )
                if resp.status_code >= 400:
                    raise StrategyServiceResponseError(resp.status_code, None)
                response = resp.json()
        return response
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=performance.summary strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/{strategy_id}/performance/orders",
    summary="Retrieve strategy performance orders (compatibility endpoint)",
)
async def get_strategy_performance_orders(
    strategy_id: str,
    request: Request,
    period: str = Query("day", description="Performance period to summarise"),
    page: int = Query(1, ge=1, description="Page number for order history"),
    page_size: int = Query(50, ge=1, le=500, description="Page size for order history"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Compatibility endpoint that returns performance orders in the format expected by the frontend."""
    client = _get_strategy_client(request)
    try:
        perf = await client.get_performance(
            strategy_id,
            period=period,
            page=page,
            page_size=page_size,
        )
        payload = perf.model_dump() if hasattr(perf, "model_dump") else (
            perf.dict() if hasattr(perf, "dict") else perf
        )
        orders = payload.get("orders") if isinstance(payload, Mapping) else None
        return orders or {}
    except AttributeError:
        base_url = getattr(request.app.state, "strategy_client_url", None) or getattr(client, "_base_url", None)
        timeout_val = getattr(request.app.state, "strategy_client_timeout", None) or getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(
                    f"/strategies/{strategy_id}/performance/orders",
                    params={"period": period, "page": page, "page_size": page_size},
                )
                if resp.status_code >= 400:
                    raise StrategyServiceResponseError(resp.status_code, None)
                return resp.json()
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=performance.orders strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/{strategy_id}/performance/charts",
    summary="Retrieve strategy performance charts (compatibility endpoint)",
)
async def get_strategy_performance_charts(
    strategy_id: str,
    request: Request,
    period: str = Query("day", description="Performance period to summarise"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Compatibility endpoint that returns performance charts in the format expected by the frontend."""
    client = _get_strategy_client(request)
    try:
        response: Any
        try:
            response = await client._request(
                "GET",
                f"/strategies/{strategy_id}/performance/charts",
                params={"period": period},
            )
        except AttributeError:
            base_url = getattr(request.app.state, "strategy_client_url", None) or getattr(client, "_base_url", None)
            timeout_val = getattr(request.app.state, "strategy_client_timeout", None) or getattr(client, "_timeout", None)
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(
                    f"/strategies/{strategy_id}/performance/charts",
                    params={"period": period},
                )
                if resp.status_code >= 400:
                    raise StrategyServiceResponseError(resp.status_code, None)
                response = resp.json()
        return response
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=performance.charts strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/{strategy_id}/performance/calendar",
    summary="Retrieve strategy performance calendar (compatibility endpoint)",
)
async def get_strategy_performance_calendar(
    strategy_id: str,
    request: Request,
    period: str = Query("day", description="Performance period to summarise"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    """Compatibility endpoint that returns performance calendar in the format expected by the frontend."""
    client = _get_strategy_client(request)
    try:
        response: Any
        try:
            response = await client._request(
                "GET",
                f"/strategies/{strategy_id}/performance/calendar",
                params={"period": period},
            )
        except AttributeError:
            base_url = getattr(request.app.state, "strategy_client_url", None) or getattr(client, "_base_url", None)
            timeout_val = getattr(request.app.state, "strategy_client_timeout", None) or getattr(client, "_timeout", None)
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(
                    f"/strategies/{strategy_id}/performance/calendar",
                    params={"period": period},
                )
                if resp.status_code >= 400:
                    raise StrategyServiceResponseError(resp.status_code, None)
                response = resp.json()
        return response
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=performance.calendar strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/{strategy_id}/metrics",
    response_model=StrategyMetricsPayload,
    summary="Fetch latest realtime metrics",
)
async def get_strategy_metrics(
    strategy_id: str,
    request: Request,
    period: str = Query(
        "day",
        description="Aggregation period applied when computing metrics",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyMetricsPayload:
    client = _get_strategy_client(request)
    try:
        return await client.get_realtime_metrics(strategy_id, period=period)
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=metrics strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            try:
                import httpx
                params = {"period": period} if period else None
                async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                    resp = await hc.get(f"/strategies/{strategy_id}/metrics", params=params)
                    if resp.status_code >= 400:
                        raise HTTPException(status_code=resp.status_code, detail=None)
                    payload = resp.json()
                    try:
                        return StrategyMetricsPayload.model_validate(payload)
                    except Exception as val_exc:
                        try:
                            LOGGER.warning(
                                "strategy.routes.metrics.validation_failed strategy_id=%s path=%s error=%s",
                                strategy_id,
                                request.url.path,
                                val_exc,
                            )
                        except Exception:
                            pass
                        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Invalid metrics payload") from val_exc
            except Exception as req_exc:
                try:
                    LOGGER.warning(
                        "strategy.routes.metrics.fallback_failed strategy_id=%s path=%s error=%s",
                        strategy_id,
                        request.url.path,
                        req_exc,
                    )
                except Exception:
                    pass
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Strategy metrics fallback failed") from req_exc
        try:
            LOGGER.warning(
                "strategy.routes.metrics.client_unavailable strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.post(
    "/{strategy_id}/metrics/reset",
    summary="Reset cached metrics for a specific period",
)
async def reset_strategy_metrics(
    strategy_id: str,
    request: Request,
    period: str = Query(
        "day",
        description="Aggregation period to clear (day, week, month, year, all)",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.reset_metrics_cache(strategy_id, period=period)
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=metrics.reset strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                params = {"period": period} if period else None
                resp = await hc.post(f"/strategies/{strategy_id}/metrics/reset", params=params)
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                return resp.json()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.get(
    "/{strategy_id}/risk-settings",
    summary="Fetch strategy risk settings",
)
async def get_strategy_risk_settings(
    strategy_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.get_risk_settings(strategy_id)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(f"/strategies/{strategy_id}/risk-settings")
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload = resp.json()
                return payload if isinstance(payload, Mapping) else {"risk_settings": payload}
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.get(
    "/{strategy_id}/risk-logs",
    response_model=StrategyRiskLogsResponse,
    summary="Fetch recent risk management events",
)
async def get_strategy_risk_logs(
    strategy_id: str,
    request: Request,
    page: int = Query(1, ge=1, description="Page of results to return"),
    page_size: int = Query(
        50,
        ge=1,
        le=500,
        description="Number of entries to include in a single page",
    ),
    limit: int | None = Query(
        None,
        ge=1,
        le=500,
        description="Optional override limiting the number of returned entries",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StrategyRiskLogsResponse:
    client = _get_strategy_client(request)
    try:
        return await client.get_risk_logs(
            strategy_id,
            page=page,
            page_size=page_size,
            limit=limit,
        )
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=risk_logs strategy_id=%s path=%s error=%s",
                strategy_id,
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            params = {"page": page, "page_size": page_size}
            if isinstance(limit, int):
                params["limit"] = limit
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(f"/strategies/{strategy_id}/risk-logs", params=params)
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                payload = resp.json()
                try:
                    return StrategyRiskLogsResponse.model_validate(payload)
                except Exception:
                    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Invalid risk logs payload")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.post(
    "/{strategy_id}/risk-settings",
    summary="Persist strategy risk settings",
)
async def update_strategy_risk_settings(
    strategy_id: str,
    request: Request,
    payload: StrategyRiskSettingsRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        body = payload.to_payload()
        return await client.save_risk_settings(strategy_id, body)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.post(f"/strategies/{strategy_id}/risk-settings", json=payload.to_payload())
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                data = resp.json()
                return data if isinstance(data, Mapping) else {"status": "ok"}
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc


@router.get(
    "/{strategy_id}/candles",
    summary="Retrieve aggregated candles for visualisation",
)
async def get_strategy_candles(
    strategy_id: str,
    request: Request,
    interval: str = Query("5m", description="Requested candle interval"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        return await client.get_candles(strategy_id, interval=interval)
    except StrategyServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except AttributeError as exc:
        base_url = getattr(client, "_base_url", None)
        timeout_val = getattr(client, "_timeout", None)
        if isinstance(base_url, str) and base_url.strip():
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(f"/strategies/{strategy_id}/candles", params={"interval": interval})
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=None)
                return resp.json()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Strategy client unavailable") from exc




compat_router.include_router(router)
@router.get(
    "/performance/evaluate",
    summary="Evaluate performance across strategies within date range (compatibility endpoint)",
)
async def evaluate_performance_range(
    request: Request,
    start_date: datetime | None = Query(None, description="Start date (ISO-8601 UTC)"),
    end_date: datetime | None = Query(None, description="End date (ISO-8601 UTC)"),
    strategy_ids: list[int] = Query(default_factory=list, description="Target strategy ids; empty means all"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_strategy_client(request)
    try:
        params: dict[str, Any] = {}
        if start_date is not None:
            params["start_date"] = start_date
        if end_date is not None:
            params["end_date"] = end_date
        if strategy_ids:
            params["strategy_ids"] = strategy_ids
        response: Any
        try:
            response = await client._request(
                "GET",
                "/strategies/performance/evaluate",
                params=params,
            )
        except AttributeError:
            base_url = getattr(request.app.state, "strategy_client_url", None) or getattr(client, "_base_url", None)
            timeout_val = getattr(request.app.state, "strategy_client_timeout", None) or getattr(client, "_timeout", None)
            import httpx
            async with httpx.AsyncClient(base_url=base_url, timeout=timeout_val or 5.0) as hc:
                resp = await hc.get(
                    "/strategies/performance/evaluate",
                    params=params,
                )
                if resp.status_code >= 400:
                    raise StrategyServiceResponseError(resp.status_code, None)
                response = resp.json()
        return response
    except StrategyServiceUnavailable as exc:
        try:
            LOGGER.warning(
                "strategy.routes.unavailable endpoint=performance.evaluate path=%s error=%s",
                request.url.path,
                exc,
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except StrategyServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
