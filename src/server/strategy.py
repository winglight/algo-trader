"""HTTP client and payload schemas for the Strategy service proxy layer."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
from datetime import datetime, time, timezone
from typing import Any, Literal, Mapping
from contextlib import suppress

from urllib.parse import quote
import logging

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

StrategyIdentifier = int | str

__all__ = [
    "StrategyTemplatePayload",
    "StrategyTemplateList",
    "StrategyFileEntry",
    "StrategyFileMetadata",
    "StrategyFileList",
    "StrategyScheduleWindow",
    "StrategyScheduleConfig",
    "StrategyRecordPayload",
    "StrategyListResponse",
    "StrategyDetailResponse",
    "StrategyParametersResponse",
    "StrategyPerformancePayload",
    "StrategyMetricsPayload",
    "ScannerChildStatusPayload",
    "ScannerChildrenResponse",
    "ScannerFilterDefinition",
    "ScannerFilterOption",
    "ScannerMetadataResponse",
    "ScannerSummaryResponse",
    "StrategyProcessingLogEntry",
    "StrategyServiceClient",
    "StrategyServiceError",
    "StrategyServiceResponseError",
    "StrategyServiceUnavailable",
    "StrategySignalTimelineEntry",
    "StrategySubscriptionStatus",
    "StrategyTelemetryResponse",
    "extract_stop_levels_from_runtime",
    "merge_stop_levels_into_metrics",
]

LOGGER = logging.getLogger(__name__)


class StrategyTemplatePayload(BaseModel):
    """Representation of an available downstream strategy template."""

    identifier: str = Field(..., description="Template identifier registered downstream")
    name: str = Field(..., description="Human readable template name")
    description: str | None = Field(
        None, description="Optional description of the strategy template"
    )
    parameters: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Parameter definitions exposed by the template",
    )


class StrategyTemplateList(BaseModel):
    """Response payload returned when listing strategy templates."""

    templates: list[StrategyTemplatePayload] = Field(
        default_factory=list,
        description="Collection of available strategy templates",
    )


class StrategyFileMetadata(BaseModel):
    """Supplementary metadata extracted from a strategy source file."""

    class_name: str | None = Field(
        None, description="Primary strategy class defined within the file"
    )
    qualified_name: str | None = Field(
        None, description="Fully qualified name of the strategy class"
    )
    base_class: str | None = Field(
        None, description="Name of the base template the strategy derives from"
    )
    base_class_path: str | None = Field(
        None, description="Fully qualified dotted path of the base template class"
    )
    strategy_type: str | None = Field(
        None, description="Strategy template identifier declared by the class"
    )
    strategy_name: str | None = Field(
        None, description="Default human readable name provided by the strategy"
    )
    file_path: str | None = Field(
        None, description="Absolute path stored on the strategy instance, if any"
    )
    description: str | None = Field(
        None, description="Description extracted from the strategy instance"
    )
    parameters: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Parameter definitions returned by describe_parameters()",
    )
    schedule: dict[str, Any] | None = Field(
        None,
        description="Default schedule configuration (skip_weekends & windows)",
    )
    summary_points: list[str] | None = Field(
        default=None, description="Optional highlight bullet points provided"
    )


class StrategyFileEntry(BaseModel):
    """Metadata describing a locally available strategy file."""

    path: str = Field(..., description="Path relative to the configured strategy root")
    name: str = Field(..., description="File name without extension")
    module: str = Field(..., description="Dotted module path importable by Python")
    metadata: StrategyFileMetadata | None = Field(
        None, description="Introspected strategy metadata where available"
    )


class StrategyFileList(BaseModel):
    """Payload returned when listing local strategy source files."""

    files: list[StrategyFileEntry] = Field(
        default_factory=list,
        description="Collection of discovered strategy files",
    )


class StrategyScheduleWindow(BaseModel):
    """Represents a trading window used by the schedule payload."""

    start: time | str = Field(..., description="Start of the trading window")
    end: time | str = Field(..., description="End of the trading window")

    def to_payload(self) -> dict[str, str]:
        """Serialise the window into a JSON payload accepted by the service."""

        def _to_string(value: time | str) -> str:
            if isinstance(value, time):
                return value.strftime("%H:%M:%S")
            return str(value)

        return {"start": _to_string(self.start), "end": _to_string(self.end)}


class StrategyScheduleConfig(BaseModel):
    """Schedule configuration forwarded to the downstream service."""

    skip_weekends: bool = Field(True, description="Whether weekends are disabled")
    windows: list[StrategyScheduleWindow] = Field(
        default_factory=list,
        description="Trading windows defined for the schedule",
    )

    def to_payload(self) -> dict[str, Any]:
        payload = {"skip_weekends": self.skip_weekends}
        if self.windows:
            payload["windows"] = [window.to_payload() for window in self.windows]
        else:
            payload["windows"] = []
        return payload


class StrategyRecordPayload(BaseModel):
    """Representation of a strategy instance returned by the service."""

    model_config = ConfigDict(extra="allow")

    id: StrategyIdentifier = Field(
        ..., description="Unique identifier of the strategy instance"
    )
    name: str = Field(..., description="Slug identifier of the strategy instance")
    description: str | None = Field(None, description="Optional description")
    file_path: str | None = Field(
        None, description="Filesystem path of the strategy implementation",
    )
    enabled: bool = Field(..., description="Whether the strategy is enabled")
    active: bool = Field(
        False,
        description=(
            "Whether the strategy is currently running. Defaults to ``False`` when "
            "the upstream payload omits the field."
        ),
    )
    skip_weekends: bool | None = Field(
        None, description="Whether weekends are skipped by the schedule"
    )
    windows: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Trading windows configured for the strategy",
    )
    parameters: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Editable parameter descriptions with current values",
    )

    @field_validator("parameters", mode="before")
    @classmethod
    def _coerce_parameters(
        cls, value: Any
    ) -> list[dict[str, Any]] | list[Mapping[str, Any]] | Any:
        """Normalise parameter payloads returned by the downstream service.

        Historical versions of the strategy service returned parameter data as a
        mapping of parameter name to value. Recent versions expose a list of
        dictionaries containing metadata for each parameter. This validator
        coerces the legacy mapping format into the list-based representation
        expected by the rest of the application while remaining a no-op for the
        modern payload structure.
        """

        if isinstance(value, Mapping):
            normalised: list[dict[str, Any]] = []
            for key, entry in value.items():
                if isinstance(entry, Mapping):
                    payload = dict(entry)
                    payload.setdefault("name", key)
                    normalised.append(payload)
                    continue
                normalised.append({"name": key, "value": entry})
            return normalised
        return value


class StrategyListResponse(BaseModel):
    """Envelope returned when listing registered strategies."""

    strategies: list[StrategyRecordPayload] = Field(
        default_factory=list,
        description="Collection of registered strategies",
    )


class StrategyDetailResponse(BaseModel):
    """Envelope returned for single-strategy operations."""

    strategy: StrategyRecordPayload


class StrategyParametersResponse(BaseModel):
    """Envelope returned when updating strategy parameters."""

    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Parameter values applied to the strategy",
    )
    exit_config: list[dict[str, Any]] | None = Field(
        default=None,
        description="Exit configuration parameter definitions and current values",
    )


class StrategyPerformancePayload(BaseModel):
    """Envelope describing downstream performance payloads."""

    model_config = ConfigDict(extra="allow")

    summary: Mapping[str, Any] = Field(
        default_factory=dict,
        description="Aggregated performance summary",
    )
    orders: Mapping[str, Any] = Field(
        default_factory=dict,
        description="Paginated order history for the selected period",
    )
    realtime: Mapping[str, Any] | None = Field(
        default=None,
        description="Latest realtime metrics recorded for the strategy",
    )


class StrategyMetricsPayload(BaseModel):
    """Envelope for realtime metrics responses."""

    model_config = ConfigDict(extra="allow")

    metrics: Mapping[str, Any] = Field(
        default_factory=dict,
        description="Realtime metrics keyed by indicator name",
    )
    period: str | None = Field(
        default=None,
        description="Aggregation period used when computing the metrics snapshot",
    )
    updated_at: str | None = Field(
        default=None,
        description="Timestamp when the metrics snapshot was generated",
    )
    last_updated_at: str | None = Field(
        default=None,
        description="Timestamp of the most recent fill contributing to the snapshot",
    )


class ScannerChildStatusPayload(BaseModel):
    """Representation of a scanner managed child strategy."""

    model_config = ConfigDict(extra="ignore")

    key: str = Field(..., description="Runtime key used to identify the child strategy")
    strategy_id: str | None = Field(
        default=None,
        description="Normalised identifier associated with the child strategy",
    )
    parent_key: str | None = Field(
        default=None, description="Runtime key of the parent strategy",
    )
    parent_id: str | None = Field(
        default=None, description="Identifier of the parent strategy",
    )
    symbol: str | None = Field(
        default=None, description="Symbol associated with the child strategy",
    )
    name: str | None = Field(
        default=None, description="Runtime name reported by the child strategy",
    )
    title: str | None = Field(
        default=None, description="Optional descriptive title for the child",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional metadata captured for the child strategy",
    )
    metrics_owner_id: str | None = Field(
        default=None,
        description="Identifier used when aggregating metrics for the child",
    )
    status: dict[str, Any] | None = Field(
        default=None, description="Runtime status flags for the child strategy",
    )


class ScannerChildrenResponse(BaseModel):
    """Envelope returned when listing scanner child strategies."""

    strategy_id: int = Field(..., description="Identifier of the parent strategy")
    name: str | None = Field(
        default=None, description="Runtime name of the parent strategy",
    )
    parent: dict[str, Any] | None = Field(
        default=None,
        description="Metadata describing the parent strategy",
    )
    refreshed_at: str = Field(
        ..., description="Timestamp when the response payload was generated",
    )
    children: list[ScannerChildStatusPayload] = Field(
        default_factory=list,
        description="Current set of active child strategies",
    )
    total: int = Field(0, description="Total number of tracked child strategies")


class ScannerFilterOption(BaseModel):
    """Enumeration option presented for a scanner filter definition."""

    value: str | int | float | bool = Field(
        ..., description="Concrete value that can be supplied for the option"
    )
    label: str | None = Field(
        default=None, description="Human readable label describing the option"
    )


class ScannerFilterDefinition(BaseModel):
    """Structured description of a configurable scanner filter."""

    model_config = ConfigDict(populate_by_name=True)

    key: str = Field(..., description="Unique identifier of the filter definition")
    label: str | None = Field(
        default=None, description="Optional human readable filter label"
    )
    type: str | None = Field(
        default=None,
        description=(
            "Datatype of the filter value as provided by the upstream IB metadata"
        ),
    )
    description: str | None = Field(
        default=None, description="Optional help text describing the filter"
    )
    placeholder: str | None = Field(
        default=None, description="Placeholder text suggested by the metadata"
    )
    default_value: Any | None = Field(
        default=None,
        alias="defaultValue",
        description="Default value recommended for the filter, if any",
    )
    options: list[ScannerFilterOption] | None = Field(
        default=None,
        description="Enumerated option set when the filter is constrained to choices",
    )
    min: float | None = Field(
        default=None, description="Lower bound for numeric filter values, if provided"
    )
    max: float | None = Field(
        default=None, description="Upper bound for numeric filter values, if provided"
    )
    step: float | None = Field(
        default=None,
        description="Increment step recommended for numeric filter adjustments",
    )
    required: bool | None = Field(
        default=None,
        description="Whether the filter is required when submitting scanner requests",
    )


class ScannerMetadataResponse(BaseModel):
    """Enumeration payload describing available scanner options."""

    instruments: list[str] = Field(
        default_factory=list,
        description="Available instrument identifiers recognised by the scanner",
    )
    locations: list[str] = Field(
        default_factory=list,
        description="Available location codes supported by the scanner",
    )
    scanCodes: list[str] = Field(
        default_factory=list,
        description="Available scan codes that can be requested from the scanner",
    )
    filterDefinitions: list[ScannerFilterDefinition] = Field(
        default_factory=list,
        description="Structured filter definitions supported by the scanner",
    )
    source: Literal["live", "cache"] = Field(
        default="cache",
        description="Indicates whether the payload was sourced from IB or the fallback cache",
    )
    fetched_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        alias="fetchedAt",
        description="UTC timestamp when the metadata snapshot was generated",
    )


class ScannerSummaryResponse(BaseModel):
    """Runtime snapshot summarising the latest scanner execution."""

    strategy_id: int = Field(..., description="Identifier of the parent strategy")
    name: str | None = Field(
        default=None, description="Runtime name of the parent strategy",
    )
    refreshed_at: str | None = Field(
        default=None, description="Timestamp of the latest scanner snapshot",
    )
    scanner: dict[str, Any] | None = Field(
        default=None,
        description="Latest scanner execution metadata returned by the runtime",
    )


class StrategySubscriptionStatus(BaseModel):
    """Represents a market data subscription status entry."""

    symbol: str | None = Field(None, description="Instrument or ticker symbol")
    interval: str | None = Field(None, description="Requested market data interval")
    subscribed_at: str | None = Field(None, description="Timestamp of the subscription request")
    refreshed_at: str | None = Field(None, description="Latest refresh timestamp")


class StrategySignalTimelineEntry(BaseModel):
    """Represents a structured signal emitted by a strategy."""

    stage: str | None = Field(None, description="Execution stage of the signal")
    side: str = Field(..., description="Signal side such as BUY or SELL")
    quantity: float | None = Field(None, description="Quantity associated with the signal")
    timestamp: str = Field(..., description="Timestamp of the signal event")
    risk: dict[str, Any] | None = Field(
        default=None, description="Optional risk assessment metadata for the signal"
    )
    notes: str | None = Field(None, description="Free-form annotation for the signal")


class StrategyProcessingLogEntry(BaseModel):
    """Represents a processing step recorded during signal evaluation."""

    step: str = Field(..., description="Name of the processing step or check performed")
    metric: float | str | None = Field(
        None, description="Observed metric value during the processing step"
    )
    threshold: float | str | None = Field(
        None, description="Threshold the metric was compared against"
    )
    comparison: str | None = Field(
        None, description="Comparison operator used for the threshold evaluation"
    )
    passed: bool | None = Field(None, description="Whether the check passed")
    stage: str | None = Field(None, description="Lifecycle stage associated with the step")
    timestamp: str = Field(..., description="Timestamp of the processing step")
    details: dict[str, Any] | None = Field(
        default=None, description="Additional context captured alongside the step"
    )


class StrategyTelemetryResponse(BaseModel):
    """Structured runtime telemetry slices for a strategy."""

    strategy_id: str = Field(..., description="Canonical strategy identifier")
    refreshed_at: str | None = Field(
        None, description="Timestamp of the latest telemetry refresh"
    )
    subscriptions: list[StrategySubscriptionStatus] = Field(
        default_factory=list,
        description="Recent subscription events for market data streams",
    )
    signals: list[StrategySignalTimelineEntry] = Field(
        default_factory=list,
        description="Normalized signal timeline entries",
    )
    processing_log: list[StrategyProcessingLogEntry] = Field(
        default_factory=list,
        description="Ordered processing log entries from runtime signal handling",
    )


class StrategyServiceError(RuntimeError):
    """Base exception raised for proxy errors."""


@dataclass(slots=True)
class StrategyServiceResponseError(StrategyServiceError):
    """Raised when the downstream strategy service responds with an error."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial formatting helper
        message = self.detail or "Strategy service returned an error"
        return f"{message} (status={self.status_code})"


class StrategyServiceUnavailable(StrategyServiceError):
    """Raised when the downstream service cannot be reached."""


class StrategyServiceClient:
    """HTTP client wrapper used to communicate with the strategy microservice."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        long_request_timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: callable | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._long_request_timeout = (
            long_request_timeout if long_request_timeout is not None else timeout
        )
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()

    async def aclose(self) -> None:
        client = self._client
        if client is None:
            return
        client_loop = self._client_loop
        self._client = None
        self._client_loop = None
        async def _close() -> None:
            with suppress(Exception):
                await client.aclose()
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if client_loop is not None and not client_loop.is_closed():
            if running_loop is client_loop:
                try:
                    await _close()
                except Exception:
                    pass
            elif client_loop.is_running():
                try:
                    future = asyncio.run_coroutine_threadsafe(_close(), client_loop)
                    future.result()
                except Exception:
                    pass
            else:
                try:
                    await _close()
                except Exception:
                    pass
        else:
            try:
                await _close()
            except Exception:
                pass

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url(self, base_url: str | None) -> bool:
        normalized = (base_url or "").rstrip("/")
        if normalized == self._base_url:
            return False
        self._base_url = normalized
        client = self._client
        client_loop = self._client_loop
        self._client = None
        self._client_loop = None
        if client is None:
            return True
        async def _close() -> None:
            with suppress(Exception):
                await client.aclose()
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if client_loop is not None and not client_loop.is_closed():
            if running_loop is client_loop:
                try:
                    coro = _close()
                    try:
                        running_loop.create_task(coro)
                    except Exception:
                        try:
                            coro.close()
                        except Exception:
                            pass
                except Exception:
                    pass
            elif client_loop.is_running():
                try:
                    future = asyncio.run_coroutine_threadsafe(_close(), client_loop)
                    future.result()
                except Exception:
                    pass
            else:
                try:
                    asyncio.run(_close())
                except RuntimeError:
                    try:
                        running_loop = asyncio.get_running_loop()
                    except RuntimeError:
                        running_loop = None
                    if running_loop is not None:
                        coro = _close()
                        try:
                            running_loop.create_task(coro)
                        except Exception:
                            try:
                                coro.close()
                            except Exception:
                                pass
        else:
            try:
                asyncio.run(_close())
            except RuntimeError:
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is not None:
                    running_loop.create_task(_close())
        return True

    async def list_templates(self) -> StrategyTemplateList:
        payload = await self._request("GET", "/strategies/templates")
        try:
            return StrategyTemplateList.model_validate(payload)
        except Exception as exc:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/templates payload_type=%s error=%s",
                    type(payload).__name__,
                    exc,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid templates payload") from exc

    async def list_strategy_files(self) -> StrategyFileList:
        payload = await self._request("GET", "/strategies/files")
        try:
            return StrategyFileList.model_validate(payload)
        except Exception as exc:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/files payload_type=%s error=%s",
                    type(payload).__name__,
                    exc,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid files payload") from exc

    async def list_strategies(
        self,
        *,
        compact: bool = False,
        sections: str | None = None,
        period: str | None = None,
        refresh: bool = False,
    ) -> StrategyListResponse:
        params: dict[str, str] | None = None
        if compact or sections or period or refresh:
            params = {}
            if compact:
                params["compact"] = "true"
            if sections:
                params["sections"] = sections
            if period:
                params["period"] = period
            if refresh:
                params["refresh"] = "true"
        payload = await self._request("GET", "/strategies", params=params)
        try:
            return StrategyListResponse.model_validate(payload)
        except AttributeError:
            try:
                return StrategyListResponse.parse_obj(payload)  # Pydantic v1 compatibility
            except Exception as exc:
                try:
                    strategies_field = payload.get("strategies") if isinstance(payload, Mapping) else None
                    count = len(strategies_field) if isinstance(strategies_field, list) else None
                    LOGGER.warning(
                        "strategy.client.validation_failed endpoint=/strategies payload_type=%s strategies_count=%s error=%s",
                        type(payload).__name__,
                        count,
                        exc,
                    )
                except Exception:
                    pass
                raise

    async def get_strategy_detail(
        self, strategy_id: StrategyIdentifier
    ) -> StrategyRecordPayload:
        payload = await self._request("GET", f"/strategies/{self._encode_id(strategy_id)}")
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        record = self._parse_strategy_record(payload)
        if record is None:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/{id} payload_type=%s error=%s",
                    type(payload).__name__,
                    "missing 'strategy' field",
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid strategy payload")
        return record

    async def get_strategy_detail_payload(
        self, strategy_id: StrategyIdentifier
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "GET", f"/strategies/{self._encode_id(strategy_id)}"
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def create_strategy(self, body: Mapping[str, Any]) -> StrategyRecordPayload:
        payload = await self._request(
            "POST",
            "/strategies",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        record = payload.get("strategy") if isinstance(payload, Mapping) else None
        if not isinstance(record, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return StrategyRecordPayload.model_validate(record)

    async def update_strategy(
        self, strategy_id: StrategyIdentifier, body: Mapping[str, Any]
    ) -> StrategyRecordPayload:
        payload = await self._request(
            "PUT",
            f"/strategies/{self._encode_id(strategy_id)}",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        record = payload.get("strategy") if isinstance(payload, Mapping) else None
        if not isinstance(record, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return StrategyRecordPayload.model_validate(record)

    async def start_strategy(
        self, strategy_id: StrategyIdentifier, *, ignore_schedule: bool = False
    ) -> StrategyRecordPayload:
        params = {"ignore_schedule": str(ignore_schedule).lower()} if ignore_schedule else None
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/start",
            params=params,
            timeout=self._long_request_timeout,
        )
        record = self._parse_strategy_record(payload)
        if record is not None:
            return record

        detail_payload = await self.get_strategy_detail(strategy_id)
        record = self._parse_strategy_record(detail_payload)
        if record is None:
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return record

    async def stop_strategy(
        self, strategy_id: StrategyIdentifier
    ) -> StrategyRecordPayload:
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/stop",
            timeout=self._long_request_timeout,
        )
        record = self._parse_strategy_record(payload)
        if record is not None:
            return record

        detail_payload = await self.get_strategy_detail(strategy_id)
        record = self._parse_strategy_record(detail_payload)
        if record is None:
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return record

    async def delete_strategy(
        self, strategy_id: StrategyIdentifier
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "DELETE",
            f"/strategies/{self._encode_id(strategy_id)}",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def update_parameters(
        self, strategy_id: StrategyIdentifier, updates: Mapping[str, Any]
    ) -> StrategyParametersResponse:
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/parameters",
            json=dict(updates),
            timeout=self._long_request_timeout,
        )
        return StrategyParametersResponse.model_validate(payload)

    async def update_schedule(
        self, strategy_id: StrategyIdentifier, updates: Mapping[str, Any]
    ) -> StrategyRecordPayload:
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/schedule",
            json=dict(updates),
            timeout=self._long_request_timeout,
        )
        record = payload.get("strategy") if isinstance(payload, Mapping) else None
        if not isinstance(record, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return StrategyRecordPayload.model_validate(record)

    async def resync_subscription(
        self, strategy_id: StrategyIdentifier
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/subscription/resync",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def get_performance(
        self,
        strategy_id: StrategyIdentifier,
        *,
        period: str = "day",
        page: int = 1,
        page_size: int = 50,
    ) -> StrategyPerformancePayload:
        params = {
            "period": period,
            "page": str(page),
            "page_size": str(page_size),
        }
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/performance",
            params=params,
            timeout=self._long_request_timeout,
        )
        try:
            return StrategyPerformancePayload.model_validate(payload)
        except Exception as exc:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/{id}/performance payload_type=%s error=%s",
                    type(payload).__name__,
                    exc,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid performance payload") from exc

    async def evaluate_performance(
        self,
        *,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        strategy_ids: list[int] | None = None,
    ) -> Mapping[str, Any]:
        params = {}
        if start_date:
            params["start_date"] = start_date.isoformat()
        if end_date:
            params["end_date"] = end_date.isoformat()
        if strategy_ids:
            params["strategy_ids"] = strategy_ids

        payload = await self._request(
            "GET",
            "/strategies/performance/evaluate",
            params=params,
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def get_performance_summary(
        self,
        strategy_id: StrategyIdentifier,
        *,
        period: str = "day",
    ) -> Mapping[str, Any]:
        params = {"period": period} if period else None
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/performance/summary",
            params=params,
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(502, "Strategy service returned an unexpected payload")
        return payload

    async def get_performance_orders(
        self,
        strategy_id: StrategyIdentifier,
        *,
        period: str = "day",
        page: int = 1,
        page_size: int = 50,
    ) -> Mapping[str, Any]:
        params = {
            "period": period,
            "page": page,
            "page_size": page_size,
        }
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/performance/orders",
            params=params,
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(502, "Strategy service returned an unexpected payload")
        return payload

    async def get_performance_charts(
        self,
        strategy_id: StrategyIdentifier,
        *,
        period: str = "day",
    ) -> Mapping[str, Any]:
        params = {"period": period} if period else None
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/performance/charts",
            params=params,
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(502, "Strategy service returned an unexpected payload")
        return payload

    async def get_performance_calendar(
        self,
        strategy_id: StrategyIdentifier,
        *,
        period: str = "day",
    ) -> Mapping[str, Any]:
        params = {"period": period} if period else None
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/performance/calendar",
            params=params,
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(502, "Strategy service returned an unexpected payload")
        return payload

    async def get_realtime_metrics(
        self,
        strategy_id: StrategyIdentifier,
        *,
        period: str | None = None,
    ) -> StrategyMetricsPayload:
        params = {"period": period} if period else None
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/metrics",
            params=params,
        )
        try:
            return StrategyMetricsPayload.model_validate(payload)
        except Exception as exc:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/{id}/metrics payload_type=%s error=%s",
                    type(payload).__name__,
                    exc,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid metrics payload") from exc

    async def reset_metrics_cache(
        self,
        strategy_id: StrategyIdentifier,
        *,
        period: str = "day",
    ) -> Mapping[str, Any]:
        params = {"period": period} if period else None
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/metrics/reset",
            params=params,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def get_scanner_children(
        self, strategy_id: StrategyIdentifier
    ) -> ScannerChildrenResponse:
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/children",
        )
        try:
            return ScannerChildrenResponse.model_validate(payload)
        except Exception as exc:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/{id}/children payload_type=%s error=%s",
                    type(payload).__name__,
                    exc,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid children payload") from exc

    async def sync_scanner_children(
        self, strategy_id: StrategyIdentifier, payload: Mapping[str, Any]
    ) -> ScannerChildrenResponse:
        response = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/children",
            json=dict(payload),
            timeout=self._long_request_timeout,
        )
        try:
            return ScannerChildrenResponse.model_validate(response)
        except Exception as exc:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/{id}/children(POST) payload_type=%s error=%s",
                    type(response).__name__,
                    exc,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid children payload") from exc

    async def get_scanner_summary(
        self, strategy_id: StrategyIdentifier
    ) -> ScannerSummaryResponse:
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/scanner/summary",
        )
        try:
            return ScannerSummaryResponse.model_validate(payload)
        except Exception as exc:
            try:
                LOGGER.warning(
                    "strategy.client.validation_failed endpoint=/strategies/{id}/scanner/summary payload_type=%s error=%s",
                    type(payload).__name__,
                    exc,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(502, "Invalid scanner summary payload") from exc

    async def get_scanner_metadata(self) -> ScannerMetadataResponse:
        payload = await self._request("GET", "/strategy/scanner/metadata")
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return ScannerMetadataResponse.model_validate(payload)

    async def refresh_scanner_metadata(self) -> ScannerMetadataResponse:
        payload = await self._request("POST", "/strategy/scanner/metadata/refresh")
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return ScannerMetadataResponse.model_validate(payload)

    async def update_scanner_profile(
        self, strategy_id: StrategyIdentifier, updates: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "PATCH",
            f"/strategies/{self._encode_id(strategy_id)}/scanner/profile",
            json=dict(updates),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def update_scanner_schedule(
        self, strategy_id: StrategyIdentifier, updates: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "PATCH",
            f"/strategies/{self._encode_id(strategy_id)}/scanner/schedule",
            json=dict(updates),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def update_scanner_child_config(
        self, strategy_id: StrategyIdentifier, updates: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "PATCH",
            f"/strategies/{self._encode_id(strategy_id)}/scanner/template",
            json=dict(updates),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def get_runtime_detail(
        self, strategy_id: StrategyIdentifier, *, refresh: bool = False
    ) -> Mapping[str, Any]:
        params = {"refresh": "true"} if refresh else None
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/runtime",
            params=params,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def update_summary(
        self, strategy_id: StrategyIdentifier, updates: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/summary",
            json=dict(updates),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload


    def _coerce_float(value: Any) -> float | None:
        try:
            if value is None:
                return None
            return float(value)
        except (TypeError, ValueError):
            return None


    def _coerce_bool(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "1", "yes", "on"}:
                return True
            if lowered in {"false", "0", "no", "off"}:
                return False
        return None

    async def get_risk_settings(
        self, strategy_id: StrategyIdentifier
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/risk-settings",
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def get_risk_logs(
        self,
        strategy_id: StrategyIdentifier,
        *,
        page: int | None = None,
        page_size: int | None = None,
        limit: int | None = None,
    ) -> Mapping[str, Any]:
        params: dict[str, Any] = {}
        if page is not None:
            params["page"] = page
        if page_size is not None:
            params["page_size"] = page_size
        if limit is not None:
            params["limit"] = limit

        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/risk-logs",
            params=params or None,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return self._validate_risk_logs_payload(payload)

    async def save_risk_settings(
        self, strategy_id: StrategyIdentifier, updates: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/risk-settings",
            json=dict(updates),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def get_candles(
        self,
        strategy_id: StrategyIdentifier,
        *,
        interval: str = "5m",
    ) -> Mapping[str, Any]:
        params: dict[str, Any] = {"interval": interval}
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/candles",
            params=params,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    @staticmethod
    def _parse_strategy_record(payload: Any) -> StrategyRecordPayload | None:
        if isinstance(payload, Mapping):
            record = payload.get("strategy")
            if isinstance(record, Mapping):
                return StrategyRecordPayload.model_validate(record)
        return None

    @staticmethod
    def _validate_risk_logs_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        required_scalar_fields: dict[str, type] = {
            "page": int,
            "page_size": int,
            "total": int,
            "has_next": bool,
            "generated_at": str,
        }
        for field, expected_type in required_scalar_fields.items():
            value = payload.get(field)
            if not isinstance(value, expected_type):
                raise StrategyServiceResponseError(
                    502, "Strategy service returned an unexpected payload"
                )

        strategy_identifier = payload.get("strategy_id")
        if not isinstance(strategy_identifier, (str, int)):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )

        entries = payload.get("entries")
        if not isinstance(entries, list):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )

        normalised_entries: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise StrategyServiceResponseError(
                    502, "Strategy service returned an unexpected payload"
                )
            message = entry.get("message")
            if not isinstance(message, str):
                raise StrategyServiceResponseError(
                    502, "Strategy service returned an unexpected payload"
                )

            normalised_entry = dict(entry)

            timestamp = normalised_entry.get("timestamp")
            if timestamp is not None and not isinstance(timestamp, str):
                raise StrategyServiceResponseError(
                    502, "Strategy service returned an unexpected payload"
                )

            level = normalised_entry.get("level")
            if level is not None and not isinstance(level, str):
                raise StrategyServiceResponseError(
                    502, "Strategy service returned an unexpected payload"
                )

            action = normalised_entry.get("action")
            if action is not None and not isinstance(action, str):
                raise StrategyServiceResponseError(
                    502, "Strategy service returned an unexpected payload"
                )

            status = normalised_entry.get("status")
            if status is not None and not isinstance(status, str):
                raise StrategyServiceResponseError(
                    502, "Strategy service returned an unexpected payload"
                )

            context = normalised_entry.get("context")
            if context is not None:
                if not isinstance(context, Mapping):
                    raise StrategyServiceResponseError(
                        502, "Strategy service returned an unexpected payload"
                    )
                normalised_entry["context"] = dict(context)

            normalised_entries.append(normalised_entry)

        normalised_payload = dict(payload)
        normalised_payload["entries"] = normalised_entries
        return normalised_payload

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
            try:
                self._client_loop = asyncio.get_running_loop()
            except RuntimeError:
                self._client_loop = None
            try:
                LOGGER.info(
                    "strategy.client.configured base_url=%s timeout=%s",
                    self._base_url,
                    self._timeout,
                )
            except Exception:
                # Defensive: never break client init due to logging
                pass
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> Any:
        await self._maybe_refresh_base_url()
        if not self._base_url:
            raise StrategyServiceUnavailable(
                "Strategy service base URL is not configured"
            )
        client = await self._ensure_client()
        try:
            request_kwargs: dict[str, Any] = {}
            if params is not None:
                request_kwargs["params"] = params
            if json is not None:
                request_kwargs["json"] = json
            if timeout is not None:
                request_kwargs["timeout"] = timeout
            try:
                json_keys = list(json.keys())[:10] if isinstance(json, Mapping) else None
                LOGGER.debug(
                    "strategy.client.request method=%s path=%s params=%s json_keys=%s timeout=%s",
                    method,
                    path,
                    params,
                    json_keys,
                    timeout or self._timeout,
                )
            except Exception:
                pass
            response = await client.request(method, path, **request_kwargs)
        except httpx.RequestError as exc:
            try:
                LOGGER.exception(
                    "strategy.client.unavailable method=%s path=%s base_url=%s",
                    method,
                    path,
                    self._base_url,
                )
            except Exception:
                pass
            error_message = (
                "Strategy service request failed "
                f"(method={method} path={path} base_url={self._base_url}): {exc}"
            )
            raise StrategyServiceUnavailable(error_message) from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            try:
                snippet = (response.text or "")[:200]
                LOGGER.warning(
                    "strategy.client.http_error method=%s path=%s status=%s detail=%s body_snippet=%s",
                    method,
                    path,
                    response.status_code,
                    detail,
                    snippet,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(response.status_code, detail)

        try:
            data = response.json()
        except ValueError as exc:
            try:
                snippet = (response.text or "")[:200]
                LOGGER.exception(
                    "strategy.client.invalid_json method=%s path=%s status=%s body_snippet=%s",
                    method,
                    path,
                    response.status_code,
                    snippet,
                )
            except Exception:
                pass
            raise StrategyServiceResponseError(
                response.status_code,
                "Strategy service returned invalid JSON",
            ) from exc

        return data

    async def _maybe_refresh_base_url(self) -> None:
        resolver = self._base_url_resolver
        if resolver is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            if resolver is None:
                return
            try:
                resolved = await resolver()
            except Exception:
                return
            text = (resolved or "").strip().rstrip("/")
            if text and text != self._base_url:
                await self.aclose()
                self._base_url = text

    def set_base_url_resolver(self, resolver: callable | None) -> None:
        self._base_url_resolver = resolver

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None
        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            if isinstance(detail, str):
                return detail
        return response.text or None

    @staticmethod
    def _encode_id(strategy_id: StrategyIdentifier) -> str:
        text = str(strategy_id).strip()
        if not text:
            raise ValueError("strategy identifier cannot be empty")
        return quote(text, safe="")

def extract_stop_levels_from_runtime(
    runtime_payload: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Extract stop loss / take profit details from a runtime snapshot payload."""

    if not isinstance(runtime_payload, Mapping):
        return None

    snapshot: Mapping[str, Any] | None = runtime_payload.get("snapshot")
    if not isinstance(snapshot, Mapping):
        runtime_section = runtime_payload.get("runtime")
        if isinstance(runtime_section, Mapping):
            telemetry = runtime_section.get("telemetry")
            if isinstance(telemetry, Mapping):
                snapshot = telemetry
            else:
                snapshot_candidate = runtime_section.get("snapshot")
                if isinstance(snapshot_candidate, Mapping):
                    snapshot = snapshot_candidate
        if snapshot is None:
            runtime_snapshot = runtime_payload.get("runtime_snapshot")
            if isinstance(runtime_snapshot, Mapping):
                snapshot = runtime_snapshot
    stop_levels = None
    if isinstance(snapshot, Mapping):
        stop_levels = snapshot.get("stop_levels") or snapshot.get("stopLevels")
    if not isinstance(stop_levels, Mapping):
        return None

    stop_loss_price = _coerce_float(
        stop_levels.get("stop_loss_price") or stop_levels.get("stopLossPrice")
    )
    take_profit_price = _coerce_float(
        stop_levels.get("take_profit_price") or stop_levels.get("takeProfitPrice")
    )
    stop_loss_enabled = _coerce_bool(
        stop_levels.get("stop_loss_enabled") or stop_levels.get("stopLossEnabled")
    )
    take_profit_enabled = _coerce_bool(
        stop_levels.get("take_profit_enabled") or stop_levels.get("takeProfitEnabled")
    )
    if (
        stop_loss_price is None
        and take_profit_price is None
        and stop_loss_enabled is None
        and take_profit_enabled is None
    ):
        return None
    return {
        "stop_loss_price": stop_loss_price,
        "take_profit_price": take_profit_price,
        "stop_loss_enabled": stop_loss_enabled,
        "take_profit_enabled": take_profit_enabled,
    }


def merge_stop_levels_into_metrics(
    existing_metrics: Mapping[str, Any] | None,
    stop_levels: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge extracted stop level info into a metrics snapshot."""

    metrics_map = dict(existing_metrics) if isinstance(existing_metrics, Mapping) else {}
    payload = {
        "stop_loss_price": stop_levels.get("stop_loss_price"),
        "take_profit_price": stop_levels.get("take_profit_price"),
        "stop_loss_enabled": stop_levels.get("stop_loss_enabled"),
        "take_profit_enabled": stop_levels.get("take_profit_enabled"),
    }
    metrics_map["stop_levels"] = payload
    sl_price = stop_levels.get("stop_loss_price")
    tp_price = stop_levels.get("take_profit_price")
    if sl_price is not None:
        metrics_map["stop_loss_price"] = sl_price
        metrics_map.setdefault("sl_price", sl_price)
    if tp_price is not None:
        metrics_map["take_profit_price"] = tp_price
        metrics_map.setdefault("tp_price", tp_price)
    return metrics_map
