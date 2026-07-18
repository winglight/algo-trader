"""HTTP client and payload schemas for the Strategy service proxy layer."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import inspect
import random
from datetime import datetime, time
from typing import Any, AsyncIterator, Mapping
from contextlib import suppress
import time as time_module

from urllib.parse import quote, urlsplit, urlunsplit
import logging

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
try:
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager
except Exception:  # pragma: no cover
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager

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
        close_timeout: float = 5.0,
        retry_attempts: int = 2,
        retry_backoff: float = 0.25,
        retry_max_backoff: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: callable | None = None,
        unavailable_handler: callable | None = None,
    ) -> None:
        self._base_url = self._normalize_base_url(base_url)
        self._timeout = timeout
        self._long_request_timeout = (
            long_request_timeout if long_request_timeout is not None else timeout
        )
        self._close_timeout = close_timeout
        self._retry_attempts = max(0, retry_attempts)
        self._retry_backoff = max(0.0, retry_backoff)
        self._retry_max_backoff = max(0.0, retry_max_backoff)
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()
        self._unavailable_handler = unavailable_handler
        self._unavailable_until = 0.0
        self._unavailable_base_backoff = max(0.5, self._retry_backoff)
        self._unavailable_backoff = self._unavailable_base_backoff
        self._request_id_manager = ContextRequestIdManager()
        self._unavailable_max_backoff = 30.0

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
                future = None
                coro = None
                try:
                    coro = _close()
                    future = asyncio.run_coroutine_threadsafe(coro, client_loop)
                    future.result(timeout=self._close_timeout)
                except Exception:
                    try:
                        if future is not None:
                            future.cancel()
                        if coro is not None:
                            coro.close()
                    except Exception:
                        pass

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

    async def list_runtime_simulations(
        self,
        *,
        limit: int = 50,
        symbol: str | None = None,
        strategy: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if symbol:
            params["symbol"] = symbol
        if strategy:
            params["strategy"] = strategy
        if status:
            params["status"] = status
        payload = await self._request("GET", "/strategies/runtime-simulations", params=params)
        return dict(payload) if isinstance(payload, Mapping) else {}

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url(self, base_url: str | None) -> bool:
        normalized = self._normalize_base_url(base_url)
        if normalized == self._base_url:
            return False
        self._base_url = normalized
        self._unavailable_until = 0.0
        self._unavailable_backoff = self._unavailable_base_backoff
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
                future = None
                coro = None
                try:
                    coro = _close()
                    future = asyncio.run_coroutine_threadsafe(coro, client_loop)
                    future.result(timeout=self._close_timeout)
                except Exception:
                    try:
                        if future is not None:
                            future.cancel()
                        if coro is not None:
                            coro.close()
                    except Exception:
                        pass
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

    def set_unavailable_handler(self, handler: callable | None) -> None:
        self._unavailable_handler = handler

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

    async def get_screener_metadata(self) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            "/strategies/screener/metadata",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def get_llm_config(self) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            "/strategies/llm/config",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def update_llm_config(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = await self._request(
            "PUT",
            "/strategies/llm/config",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def check_llm_health(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            "/strategies/llm/healthz",
            json=dict(body),
            timeout=self._long_request_timeout,
            retry_attempts=0,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def get_guardrails_config(self) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            "/strategies/guardrails/config",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def update_guardrails_config(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = await self._request(
            "PUT",
            "/strategies/guardrails/config",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def list_llm_templates(self) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            "/strategies/llm/templates",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def update_llm_templates(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = await self._request(
            "PUT",
            "/strategies/llm/templates",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def list_llm_logs(
        self,
        *,
        limit: int = 20,
        day: str | None = None,
        module: str | None = None,
        group: str | None = None,
        template_id: str | None = None,
    ) -> Mapping[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if day:
            params["day"] = day
        if module:
            params["module"] = module
        if group:
            params["group"] = group
        if template_id:
            params["template_id"] = template_id
        payload = await self._request(
            "GET",
            "/strategies/llm/logs",
            params=params,
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def get_llm_log(self, log_id: str) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            f"/strategies/llm/logs/{log_id}",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def run_llm(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        llm_timeout = httpx.Timeout(
            connect=max(float(self._timeout), 1.0),
            read=None,
            write=max(float(self._timeout), 1.0),
            pool=max(float(self._timeout), 1.0),
        )
        payload = await self._request(
            "POST",
            "/strategies/llm/run",
            json=dict(body),
            timeout=llm_timeout,
            retry_attempts=0,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def get_screener_ai_config(self) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            "/strategies/screener/ai/config",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def update_screener_ai_config(
        self, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "PUT",
            "/strategies/screener/ai/config",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def list_screener_ai_logs(
        self, *, limit: int = 10, day: str | None = None
    ) -> Mapping[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if day:
            params["day"] = day
        payload = await self._request(
            "GET",
            "/strategies/screener/ai/logs",
            params=params,
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def stream_screener_ai_generate(
        self, body: Mapping[str, Any]
    ) -> AsyncIterator[bytes]:
        stream_timeout = httpx.Timeout(
            connect=max(float(self._timeout), 1.0),
            read=None,
            write=max(float(self._timeout), 1.0),
            pool=max(float(self._timeout), 1.0),
        )
        return await self._stream_request(
            "POST",
            "/strategies/screener/ai/generate",
            json=dict(body),
            timeout=stream_timeout,
        )

    async def run_screener(self, strategy_id: StrategyIdentifier) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            f"/strategies/{self._encode_id(strategy_id)}/run",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def list_screener_results(
        self, strategy_id: StrategyIdentifier
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/screener/results",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def get_screener_result(
        self, strategy_id: StrategyIdentifier, run_id: str
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/screener/results/{quote(str(run_id), safe='')}",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def list_watchlist(self) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            "/strategies/watchlist",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def create_watchlist_group(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            "/strategies/watchlist/groups",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def update_watchlist_group(
        self, group_id: int, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "PATCH",
            f"/strategies/watchlist/groups/{int(group_id)}",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def delete_watchlist_group(self, group_id: int) -> Mapping[str, Any]:
        payload = await self._request(
            "DELETE",
            f"/strategies/watchlist/groups/{int(group_id)}",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def reorder_watchlist_groups(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            "/strategies/watchlist/groups/reorder",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def create_watchlist_item(
        self, group_id: int, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            f"/strategies/watchlist/groups/{int(group_id)}/items",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def update_watchlist_item(
        self, item_id: int, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "PATCH",
            f"/strategies/watchlist/items/{int(item_id)}",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def delete_watchlist_item(self, item_id: int) -> Mapping[str, Any]:
        payload = await self._request(
            "DELETE",
            f"/strategies/watchlist/items/{int(item_id)}",
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

    async def move_watchlist_item(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = await self._request(
            "POST",
            "/strategies/watchlist/items/move",
            json=dict(body),
            timeout=self._long_request_timeout,
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return dict(payload)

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

    async def get_market_data_snapshot(self) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            "/strategies/market-data/snapshot",
        )
        if not isinstance(payload, Mapping):
            raise StrategyServiceResponseError(
                502, "Strategy service returned an unexpected payload"
            )
        return payload

    async def get_market_data_targets(
        self,
        strategy_id: StrategyIdentifier,
    ) -> Mapping[str, Any]:
        payload = await self._request(
            "GET",
            f"/strategies/{self._encode_id(strategy_id)}/market-data/targets",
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
            timeout=self._long_request_timeout,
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
        offset: int = 0,
        limit: int = 500,
    ) -> Mapping[str, Any]:
        params: dict[str, Any] = {"interval": interval, "offset": max(int(offset or 0), 0), "limit": max(int(limit or 500), 1)}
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

    async def _stream_request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> AsyncIterator[bytes]:
        await self._maybe_refresh_base_url()
        if not self._base_url:
            raise StrategyServiceUnavailable(
                "Strategy service base URL is not configured"
            )
        now = time_module.monotonic()
        if now < self._unavailable_until:
            retry_after = max(0.0, self._unavailable_until - now)
            raise StrategyServiceUnavailable(
                "Strategy service temporarily unavailable "
                f"(retry_after={retry_after:.1f}s)"
            )
        client = await self._ensure_client()
        request_kwargs: dict[str, Any] = {}
        if params is not None:
            request_kwargs["params"] = params
        if json is not None:
            request_kwargs["json"] = json
        if timeout is not None:
            request_kwargs["timeout"] = timeout
        stream_ctx = client.stream(method, path, **request_kwargs)
        try:
            response = await stream_ctx.__aenter__()
        except httpx.RequestError as exc:
            self._unavailable_until = time_module.monotonic() + self._unavailable_backoff
            self._unavailable_backoff = min(
                self._unavailable_max_backoff,
                max(self._unavailable_base_backoff, self._unavailable_backoff * 2.0),
            )
            raise StrategyServiceUnavailable(
                "Strategy service request failed "
                f"(method={method} path={path} base_url={self._base_url}): {exc}"
            ) from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            await stream_ctx.__aexit__(None, None, None)
            raise StrategyServiceResponseError(response.status_code, detail)

        self._unavailable_until = 0.0
        self._unavailable_backoff = self._unavailable_base_backoff

        async def iterator() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_raw():
                    if chunk:
                        yield chunk
            finally:
                await stream_ctx.__aexit__(None, None, None)

        return iterator()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        timeout: float | httpx.Timeout | None = None,
        retry_attempts: int | None = None,
    ) -> Any:
        await self._maybe_refresh_base_url()
        if not self._base_url:
            raise StrategyServiceUnavailable(
                "Strategy service base URL is not configured"
            )
        now = time_module.monotonic()
        if now < self._unavailable_until:
            retry_after = max(0.0, self._unavailable_until - now)
            raise StrategyServiceUnavailable(
                "Strategy service temporarily unavailable "
                f"(retry_after={retry_after:.1f}s)"
            )
        client = await self._ensure_client()
        request_kwargs: dict[str, Any] = {}
        if params is not None:
            request_kwargs["params"] = params
        if json is not None:
            request_kwargs["json"] = json
        if timeout is not None:
            request_kwargs["timeout"] = timeout
        request_headers = dict(request_kwargs.get("headers") or {})
        request_id = self._request_id_manager.get_request_id()
        if request_id and "X-Request-ID" not in request_headers:
            request_headers["X-Request-ID"] = request_id
        if request_headers:
            request_kwargs["headers"] = request_headers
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
        normalized_method = method.upper().strip()
        if retry_attempts is not None:
            effective_retries = max(0, int(retry_attempts))
        elif normalized_method in {"GET", "HEAD", "OPTIONS"}:
            effective_retries = self._retry_attempts
        else:
            # Non-idempotent requests should not be retried automatically.
            effective_retries = 0
        response: httpx.Response | None = None
        for attempt in range(effective_retries + 1):
            try:
                response = await client.request(method, path, **request_kwargs)
                break
            except httpx.RequestError as exc:
                if attempt >= effective_retries:
                    handler = self._unavailable_handler
                    if handler is not None:
                        try:
                            result = handler(method, path, exc)
                            if inspect.isawaitable(result):
                                await result
                        except Exception:
                            try:
                                LOGGER.debug(
                                    "strategy.client.unavailable_handler_failed method=%s path=%s",
                                    method,
                                    path,
                                    exc_info=True,
                                )
                            except Exception:
                                pass
                    try:
                        LOGGER.warning(
                            "strategy.client.unavailable method=%s path=%s base_url=%s error=%s",
                            method,
                            path,
                            self._base_url,
                            type(exc).__name__,
                        )
                    except Exception:
                        pass
                    self._unavailable_until = (
                        time_module.monotonic() + self._unavailable_backoff
                    )
                    self._unavailable_backoff = min(
                        self._unavailable_max_backoff,
                        max(self._unavailable_base_backoff, self._unavailable_backoff * 2.0),
                    )
                    error_message = (
                        "Strategy service request failed "
                        f"(method={method} path={path} base_url={self._base_url}): {exc}"
                    )
                    raise StrategyServiceUnavailable(error_message) from exc
                delay = min(
                    self._retry_max_backoff,
                    self._retry_backoff * (2**attempt),
                )
                if delay > 0:
                    delay += random.uniform(0, delay * 0.2)
                try:
                    await self._maybe_refresh_base_url()
                except Exception:
                    pass
                try:
                    LOGGER.warning(
                        "strategy.client.retry method=%s path=%s attempt=%s delay=%.2f error=%s",
                        method,
                        path,
                        attempt + 1,
                        delay,
                        type(exc).__name__,
                    )
                except Exception:
                    pass
                if delay > 0:
                    await asyncio.sleep(delay)
        if response is not None:
            self._unavailable_until = 0.0
            self._unavailable_backoff = self._unavailable_base_backoff
        if response is None:
            raise StrategyServiceUnavailable("Strategy service request failed")

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            try:
                snippet = (response.text or "")[:200]
                if response.status_code == 404:
                    LOGGER.debug(
                        "strategy.client.http_error method=%s path=%s status=%s detail=%s body_snippet=%s",
                        method,
                        path,
                        response.status_code,
                        detail,
                        snippet,
                    )
                else:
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
            text = self._normalize_base_url(resolved)
            if text and text != self._base_url:
                await self.aclose()
                self._base_url = text

    def set_base_url_resolver(self, resolver: callable | None) -> None:
        self._base_url_resolver = resolver

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str:
        text = (base_url or "").strip()
        if not text:
            return ""
        normalized = text
        if "://" not in normalized:
            stripped = normalized.lstrip("/")
            if not stripped:
                return ""
            normalized = f"http://{stripped}"
        parsed = urlsplit(normalized)
        path = parsed.path or ""
        if path.rstrip("/").lower() == "/api":
            parsed = parsed._replace(path="")
            normalized = urlunsplit(parsed)
        return normalized.rstrip("/")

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
