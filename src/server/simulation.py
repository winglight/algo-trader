"""HTTP client and schema definitions for the Simulation service proxy layer."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Awaitable, Callable, Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict, Field
from .service_client_retry import await_service_readiness, request_with_retry

try:
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager
except Exception:  # pragma: no cover
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager

__all__ = [
    "SimEstimateRequest",
    "SimEstimateResponse",
    "SimRunCreateRequest",
    "SimRunDetailResponse",
    "SimRunStatusResponse",
    "SimRunResultResponse",
    "SimTemplatePayload",
    "SimulationServiceClient",
    "SimulationServiceError",
    "SimulationServiceResponseError",
    "SimulationServiceUnavailable",
]


class SimEstimateRequest(BaseModel):
    """Request payload accepted by the Simulation service."""

    model_config = ConfigDict(extra="ignore")

    correlation_id: str
    decision_trace_id: str | None = None
    run_mode: str = "sync"
    timeout_ms: int | None = Field(default=None, ge=1)
    budget: Mapping[str, Any] = Field(default_factory=dict)
    model_versions: Mapping[str, str] = Field(default_factory=dict)
    trade_candidate: Mapping[str, Any] = Field(default_factory=dict)
    payoff_spec: Mapping[str, Any] = Field(default_factory=dict)


class SimEstimateResponse(BaseModel):
    """Synchronous estimate response."""

    model_config = ConfigDict(extra="ignore")

    status: str
    sim_run_id: str
    cache_hit: bool = False
    summary: Mapping[str, Any] = Field(default_factory=dict)
    recommendations: Mapping[str, Any] = Field(default_factory=dict)
    diagnostics: Mapping[str, Any] = Field(default_factory=dict)
    exec_plan_id: str | None = None


class SimRunCreateRequest(BaseModel):
    """Payload used to submit an async simulation run."""

    model_config = ConfigDict(extra="ignore")

    request: SimEstimateRequest
    priority: int | None = Field(default=0, ge=0)


class SimRunStatusResponse(BaseModel):
    """Status payload for an async simulation run."""

    model_config = ConfigDict(extra="ignore")

    sim_run_id: str
    status: str
    created_at: datetime
    updated_at: datetime


class SimRunDetailResponse(BaseModel):
    """Detailed status payload for recent simulation runs."""

    model_config = ConfigDict(extra="ignore")

    sim_run_id: str
    status: str
    created_at: datetime
    updated_at: datetime
    decision_trace_id: str | None = None
    exec_plan_id: str | None = None
    trade_candidate: Mapping[str, Any] = Field(default_factory=dict)
    result: SimEstimateResponse | None = None


class SimRunResultResponse(BaseModel):
    """Completed simulation result payload."""

    model_config = ConfigDict(extra="ignore")

    sim_run_id: str
    status: str
    result: SimEstimateResponse | None = None


class SimTemplatePayload(BaseModel):
    """Template definition stored by the Simulation service."""

    model_config = ConfigDict(extra="ignore")

    template_id: str
    name: str
    enabled: bool = True
    config: Mapping[str, Any] = Field(default_factory=dict)


class SimulationServiceError(RuntimeError):
    """Base class for Simulation proxy failures."""


class SimulationServiceUnavailable(SimulationServiceError):
    """Raised when the Simulation service cannot be reached."""


class SimulationServiceResponseError(SimulationServiceError):
    """Raised when the Simulation service returns an invalid response."""

    def __init__(self, status_code: int, detail: Any = None) -> None:
        message = f"Simulation service returned HTTP {status_code}"
        if isinstance(detail, str) and detail.strip():
            message = detail.strip()
        elif isinstance(detail, Mapping):
            candidate = detail.get("message")
            if not isinstance(candidate, str) or not candidate.strip():
                candidate = detail.get("detail")
            if isinstance(candidate, str) and candidate.strip():
                message = candidate.strip()
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class SimulationServiceClient:
    """HTTP client wrapper for communicating with the Simulation microservice."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        retry_attempts: int = 2,
        retry_backoff: float = 0.25,
        retry_max_backoff: float = 2.0,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._request_id_manager = ContextRequestIdManager()
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()
        self._retry_attempts = max(0, int(retry_attempts))
        self._retry_backoff = max(0.0, float(retry_backoff))
        self._retry_max_backoff = max(0.0, float(retry_max_backoff))
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(self._readiness_timeout, float(readiness_max_wait))
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    @property
    def base_url(self) -> str:
        """Return the current upstream base URL."""

        return self._base_url

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it was created."""

        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    async def _refresh_base_url(self) -> None:
        if self._base_url_resolver is None:
            return
        async with self._base_url_lock:
            try:
                resolved = await self._base_url_resolver()
            except Exception:
                return
            if not resolved:
                return
            normalized = resolved.strip().rstrip("/")
            if not normalized or normalized == self._base_url:
                return
            self._base_url = normalized
            if self._client is not None:
                await self._client.aclose()
                self._client = None

    async def estimate(self, payload: SimEstimateRequest) -> SimEstimateResponse:
        data = await self._request(
            "POST",
            "/sim/estimate",
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        return SimEstimateResponse.model_validate(data or {})

    async def create_run(self, payload: SimRunCreateRequest) -> SimRunStatusResponse:
        data = await self._request(
            "POST",
            "/sim/runs",
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        return SimRunStatusResponse.model_validate(data or {})

    async def list_runs(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunStatusResponse]:
        params: dict[str, Any] = {"limit": limit}
        if sim_run_id:
            params["sim_run_id"] = sim_run_id
        if decision_trace_id:
            params["decision_trace_id"] = decision_trace_id
        if status:
            params["status"] = status
        if symbol:
            params["symbol"] = symbol
        if strategy_id:
            params["strategy_id"] = strategy_id
        if created_from:
            params["created_from"] = created_from
        if created_to:
            params["created_to"] = created_to
        data = await self._request("GET", "/sim/runs", params=params)
        if data is None:
            return []
        items: Sequence[Any]
        if isinstance(data, Sequence) and not isinstance(data, (str, bytes, bytearray)):
            items = data
        else:
            raise SimulationServiceResponseError(
                200,
                "Simulation service returned an unexpected payload",
            )
        return [
            SimRunStatusResponse.model_validate(item)
            for item in items
            if isinstance(item, Mapping)
        ]

    async def list_run_details(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunDetailResponse]:
        params: dict[str, Any] = {"limit": limit}
        if sim_run_id:
            params["sim_run_id"] = sim_run_id
        if decision_trace_id:
            params["decision_trace_id"] = decision_trace_id
        if status:
            params["status"] = status
        if symbol:
            params["symbol"] = symbol
        if strategy_id:
            params["strategy_id"] = strategy_id
        if created_from:
            params["created_from"] = created_from
        if created_to:
            params["created_to"] = created_to
        data = await self._request("GET", "/sim/runs/detailed", params=params)
        if data is None:
            return []
        items: Sequence[Any]
        if isinstance(data, Sequence) and not isinstance(data, (str, bytes, bytearray)):
            items = data
        else:
            raise SimulationServiceResponseError(
                200,
                "Simulation service returned an unexpected payload",
            )
        return [
            SimRunDetailResponse.model_validate(item)
            for item in items
            if isinstance(item, Mapping)
        ]

    async def get_run(self, sim_run_id: str) -> SimRunStatusResponse:
        data = await self._request("GET", f"/sim/runs/{sim_run_id}")
        return SimRunStatusResponse.model_validate(data or {})

    async def get_run_result(self, sim_run_id: str) -> SimRunResultResponse:
        data = await self._request("GET", f"/sim/runs/{sim_run_id}/result")
        return SimRunResultResponse.model_validate(data or {})

    async def cancel_run(self, sim_run_id: str) -> SimRunStatusResponse:
        data = await self._request("POST", f"/sim/runs/{sim_run_id}/cancel")
        return SimRunStatusResponse.model_validate(data or {})

    async def list_templates(self) -> list[SimTemplatePayload]:
        data = await self._request("GET", "/sim/templates")
        if data is None:
            return []
        items: Sequence[Any]
        if isinstance(data, Sequence) and not isinstance(data, (str, bytes, bytearray)):
            items = data
        else:
            raise SimulationServiceResponseError(
                200,
                "Simulation service returned an unexpected payload",
            )
        return [
            SimTemplatePayload.model_validate(item)
            for item in items
            if isinstance(item, Mapping)
        ]

    async def upsert_template(self, payload: SimTemplatePayload) -> SimTemplatePayload:
        data = await self._request(
            "POST",
            "/sim/templates",
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        return SimTemplatePayload.model_validate(data or {})

    async def delete_template(self, template_id: str) -> None:
        await self._request("DELETE", f"/sim/templates/{template_id}")

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> Any:
        await self._refresh_base_url()
        await self._wait_until_ready()
        request_headers: dict[str, str] = {}
        request_id = self._request_id_manager.get_request_id()
        if request_id:
            request_headers["X-Request-ID"] = request_id
        normalized_method = method.upper().strip()
        effective_retries = (
            self._retry_attempts if normalized_method in {"GET", "HEAD", "OPTIONS"} else 0
        )
        try:
            response = await request_with_retry(
                send_request=lambda: self._send_request(
                    method=method,
                    path=path,
                    params=params,
                    json=json,
                    headers=request_headers or None,
                ),
                refresh_base_url=self._refresh_base_url,
                retry_attempts=effective_retries,
                retry_backoff=self._retry_backoff,
                retry_max_backoff=self._retry_max_backoff,
            )
        except httpx.RequestError as exc:
            raise SimulationServiceUnavailable(
                f"Simulation service request failed: base_url={self._base_url} path={path} error={exc}"
            ) from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise SimulationServiceResponseError(response.status_code, detail)

        if response.status_code == 204 or not response.content:
            return None

        try:
            data = response.json()
        except ValueError as exc:
            raise SimulationServiceResponseError(
                response.status_code,
                "Simulation service returned invalid JSON",
            ) from exc

        if isinstance(data, Mapping):
            return data
        if isinstance(data, Sequence) and not isinstance(data, (str, bytes, bytearray)):
            return data
        raise SimulationServiceResponseError(
            response.status_code,
            "Simulation service returned an unexpected payload",
        )

    async def is_ready(self) -> bool:
        try:
            await self._refresh_base_url()
            return await self._probe_ready()
        except Exception:
            return False

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(
            ready_until=self._ready_until,
            refresh_base_url=self._refresh_base_url,
            probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,
            readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda: SimulationServiceUnavailable("Simulation service is not ready"),
        )

    async def _probe_ready(self) -> bool:
        if not self._base_url:
            return False
        timeout_value = self._readiness_timeout
        timeout = httpx.Timeout(
            connect=timeout_value,
            read=timeout_value,
            write=timeout_value,
            pool=timeout_value,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=timeout,
                transport=self._transport,
            ) as probe:
                response = await probe.get("/healthz")
        except Exception:
            return False
        if response.status_code >= 500:
            return False
        try:
            payload = response.json()
        except ValueError:
            return False
        if not isinstance(payload, Mapping):
            return False
        return str(payload.get("status") or "").strip().lower() == "ok"

    async def _send_request(
        self,
        *,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        client = await self._ensure_client()
        return await client.request(
            method,
            path,
            params=params,
            json=json,
            headers=headers,
        )

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> Any:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None
        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            normalized: dict[str, Any] = {}
            if isinstance(detail, str):
                text = detail.strip()
                if text:
                    normalized["message"] = text
            elif isinstance(detail, Mapping):
                normalized.update(detail)
            elif detail is not None:
                normalized["detail"] = detail
            stacktrace = payload.get("stacktrace")
            if not isinstance(stacktrace, str) or not stacktrace.strip():
                stacktrace = payload.get("traceback")
            if isinstance(stacktrace, str) and stacktrace.strip():
                normalized["stacktrace"] = stacktrace
            if not normalized:
                message = payload.get("message")
                if not isinstance(message, str) or not message.strip():
                    message = payload.get("error")
                if isinstance(message, str) and message.strip():
                    normalized["message"] = message.strip()
            if normalized:
                if set(normalized.keys()) == {"message"}:
                    return normalized["message"]
                return normalized
        return response.text or None
