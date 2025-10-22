"""HTTP client and schema definitions for the Optimizer service proxy layer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

__all__ = [
    "OptimizerDomCoveragePayload",
    "OptimizerParameterGroupCombination",
    "OptimizerParameterGroupEntry",
    "OptimizerParameterGroupMetrics",
    "OptimizerParameterGroupRankings",
    "OptimizerParameterGroupsResponse",
    "OptimizerMetadataResponse",
    "OptimizerJobPayload",
    "OptimizerJobListResponse",
    "OptimizerJobResponse",
    "OptimizerJobResultPayload",
    "OptimizerJobResultResponse",
    "OptimizerTaskStopResponse",
    "OptimizerTaskDeleteResponse",
    "OptimizerParameterSpacePayload",
    "OptimizerPlanPayload",
    "OptimizerPlanListResponse",
    "OptimizerPlanDataRangePayload",
    "OptimizerPlanReportPayload",
    "OptimizerPlanReportListResponse",
    "OptimizerPlanResponse",
    "OptimizerPlanRunResponse",
    "OptimizerPlanCombinationEntry",
    "OptimizerPlanCombinationListResponse",
    "OptimizerServiceClient",
    "OptimizerServiceError",
    "OptimizerServiceResponseError",
    "OptimizerServiceUnavailable",
]


class OptimizerDomCoveragePayload(BaseModel):
    """Representation of depth-of-market coverage statistics."""

    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(..., description="Market symbol associated with the coverage report")
    status: str = Field(..., description="Current availability status of the DOM dataset")
    samples: int = Field(
        default=0,
        ge=0,
        description="Total number of DOM samples considered for the coverage report",
    )
    start_at: datetime | None = Field(
        None,
        description="Earliest timestamp included in the DOM coverage interval",
    )
    end_at: datetime | None = Field(
        None,
        description="Latest timestamp included in the DOM coverage interval",
    )
    generated_at: datetime | None = Field(
        None,
        description="Timestamp when the downstream service produced the coverage snapshot",
    )

    @classmethod
    def from_summary(cls, payload: Mapping[str, Any]) -> "OptimizerDomCoveragePayload":
        """Create a payload from a raw DOM storage summary."""

        if isinstance(payload, cls):  # pragma: no cover - defensive
            return payload

        if any(key in payload for key in ("status", "samples", "start_at", "end_at")):
            return cls.model_validate(payload)

        status = cls._derive_status(payload)
        samples = cls._coerce_non_negative_int(payload.get("total_rows"))
        start_at = cls._parse_datetime(payload.get("earliest_iso"))
        end_at = cls._parse_datetime(payload.get("latest_iso"))
        generated_at = cls._extract_generated_at(payload.get("files"))
        symbol_raw = payload.get("symbol")
        if isinstance(symbol_raw, str):
            symbol = symbol_raw.strip() or "UNKNOWN"
        elif symbol_raw is None:
            symbol = "UNKNOWN"
        else:
            symbol = str(symbol_raw)

        normalised = {
            "symbol": symbol,
            "status": status,
            "samples": samples,
            "start_at": start_at,
            "end_at": end_at,
            "generated_at": generated_at,
        }
        return cls.model_validate(normalised)

    @staticmethod
    def _derive_status(payload: Mapping[str, Any]) -> str:
        error = payload.get("error")
        if isinstance(error, str) and error:
            return "error"
        file_count = OptimizerDomCoveragePayload._coerce_int(payload.get("file_count"))
        if file_count is None:
            return "unknown"
        return "missing" if file_count <= 0 else "available"

    @staticmethod
    def _coerce_int(value: Any) -> int | None:
        if isinstance(value, bool):  # pragma: no cover - defensive
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if value != value:  # NaN check
                return None
            return int(value)
        if value is None:
            return None
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return None

    @staticmethod
    def _coerce_non_negative_int(value: Any) -> int:
        coerced = OptimizerDomCoveragePayload._coerce_int(value)
        if coerced is None:
            return 0
        return max(0, coerced)

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = f"{text[:-1]}+00:00"
            try:
                return datetime.fromisoformat(text)
            except ValueError:
                return None
        return None

    @staticmethod
    def _extract_generated_at(files: Any) -> datetime | None:
        if isinstance(files, Sequence):
            for entry in files:
                if isinstance(entry, Mapping):
                    candidate = OptimizerDomCoveragePayload._parse_datetime(
                        entry.get("modified_iso")
                    )
                    if candidate is not None:
                        return candidate
        if isinstance(files, Mapping):  # pragma: no cover - defensive
            return OptimizerDomCoveragePayload._parse_datetime(files.get("modified_iso"))
        return None


class OptimizerParameterSpacePayload(BaseModel):
    """Structured representation of parameter space payloads."""

    model_config = ConfigDict(extra="ignore")

    base: dict[str, list[Any]] = Field(default_factory=dict)
    features: dict[str, dict[str, list[Any]]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def normalise(cls, value: Any) -> dict[str, Any]:
        if isinstance(value, cls):  # pragma: no cover - defensive
            return value.model_dump()
        if not isinstance(value, Mapping):
            return {"base": {}, "features": {}}
        has_nested = "base" in value or "features" in value
        base_raw = value.get("base") if has_nested else value
        features_raw = value.get("features") if has_nested else {}
        base = cls._normalise_space(base_raw)
        features: dict[str, dict[str, list[Any]]] = {}
        if isinstance(features_raw, Mapping):
            for feature, payload in features_raw.items():
                features[str(feature)] = cls._normalise_space(payload)
        return {"base": base, "features": features}

    @staticmethod
    def _normalise_space(raw: Any) -> dict[str, list[Any]]:
        if not isinstance(raw, Mapping):
            return {}
        space: dict[str, list[Any]] = {}
        for key, values in raw.items():
            if isinstance(values, list):
                space[str(key)] = values
            elif isinstance(values, tuple):
                space[str(key)] = list(values)
            elif values is None:
                space[str(key)] = []
            else:
                space[str(key)] = [values]
        return space

    def to_serializable(self) -> dict[str, Any]:
        return {
            "base": {key: list(values) for key, values in self.base.items()},
            "features": {
                feature: {key: list(values) for key, values in payload.items()}
                for feature, payload in self.features.items()
            },
        }

    def flatten(self) -> dict[str, list[Any]]:
        flat = dict(self.base)
        for feature, payload in self.features.items():
            for key, values in payload.items():
                flat[f"{feature}.{key}"] = list(values)
        return flat


class OptimizerJobResultPayload(BaseModel):
    """Representation of an optimizer job result."""

    model_config = ConfigDict(extra="ignore")

    best_parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Parameter set that achieved the best score",
    )
    summary: dict[str, Any] = Field(
        default_factory=dict,
        description="Aggregated metrics reported by the optimizer",
    )
    horizons: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Per-horizon statistics for the best combination",
    )
    combinations: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Sampled combinations included directly in the payload",
    )
    combinations_uri: str | None = Field(
        None,
        description="Optional URI referencing the persisted combinations dataset",
    )
    samples: int = Field(..., ge=0, description="Number of samples evaluated")
    completed_at: datetime = Field(
        ..., description="Timestamp when the optimizer finished running"
    )


class OptimizerJobPayload(BaseModel):
    """Serializer for optimizer job snapshots."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., description="Canonical identifier for the optimizer job")
    legacy_job_id: str | None = Field(
        None,
        description="Legacy identifier previously exposed as job_id",
    )
    plan_id: str = Field(..., description="Identifier of the plan associated with the job")
    strategy_id: str | None = Field(
        None, description="Strategy identifier referenced by the job, when available"
    )
    objective: str = Field(..., description="Objective key used for optimisation")
    status: str = Field(..., description="Current job status as reported downstream")
    progress: float = Field(..., ge=0.0, le=1.0, description="Completion percentage")
    created_at: datetime = Field(..., description="Job creation timestamp")
    updated_at: datetime = Field(..., description="Timestamp of the last update")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary metadata supplied when the job was created",
    )
    parameter_space: OptimizerParameterSpacePayload = Field(
        default_factory=OptimizerParameterSpacePayload,
        description="Parameter ranges explored by the optimizer",
    )
    result: OptimizerJobResultPayload | None = Field(
        None, description="Result payload when the job completed successfully"
    )
    error: str | None = Field(None, description="Error message when the job failed")

    @model_validator(mode="before")
    @classmethod
    def _normalise_identifiers(cls, value: Any) -> Any:
        if isinstance(value, cls):  # pragma: no cover - defensive
            return value
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        job_id = data.pop("job_id", None)
        identifier = data.get("id")
        legacy = data.get("legacy_job_id")
        if identifier is None and isinstance(job_id, str):
            data["id"] = job_id
        if legacy is None and isinstance(job_id, str):
            data["legacy_job_id"] = job_id
        return data

    @model_serializer(mode="wrap")
    def _serialise_with_legacy(self, handler: Any) -> Any:
        payload = handler(self)
        legacy_identifier = payload.get("legacy_job_id")
        canonical_identifier = payload.get("id")
        if legacy_identifier is not None:
            payload.setdefault("job_id", legacy_identifier)
        elif canonical_identifier is not None:
            payload.setdefault("job_id", canonical_identifier)
        return payload

    @property
    def job_id(self) -> str:
        """Return the preferred identifier for backwards compatibility."""

        return self.legacy_job_id or self.id


class OptimizerJobResponse(BaseModel):
    """Envelope returned for single job queries."""

    job: OptimizerJobPayload


class OptimizerJobListResponse(BaseModel):
    """Response payload when listing optimizer jobs."""

    items: list[OptimizerJobPayload] = Field(
        default_factory=list,
        description="Collection of job snapshots",
    )


class OptimizerJobResultResponse(BaseModel):
    """Result payload returned for completed jobs."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., description="Canonical identifier of the optimizer job")
    legacy_job_id: str | None = Field(
        None,
        description="Legacy identifier previously exposed as job_id",
    )
    plan_id: str = Field(..., description="Identifier of the plan associated with the job")
    status: str = Field(..., description="Latest status of the job")
    result: OptimizerJobResultPayload = Field(
        ..., description="Result data returned by the optimizer service"
    )
    error: str | None = Field(None, description="Optional failure description")

    @model_validator(mode="before")
    @classmethod
    def _normalise_identifiers(cls, value: Any) -> Any:
        if isinstance(value, cls):  # pragma: no cover - defensive
            return value
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        job_id = data.pop("job_id", None)
        identifier = data.get("id")
        legacy = data.get("legacy_job_id")
        if identifier is None and isinstance(job_id, str):
            data["id"] = job_id
        if legacy is None and isinstance(job_id, str):
            data["legacy_job_id"] = job_id
        return data

    @model_serializer(mode="wrap")
    def _serialise_with_legacy(self, handler: Any) -> Any:
        payload = handler(self)
        legacy_identifier = payload.get("legacy_job_id")
        canonical_identifier = payload.get("id")
        if legacy_identifier is not None:
            payload.setdefault("job_id", legacy_identifier)
        elif canonical_identifier is not None:
            payload.setdefault("job_id", canonical_identifier)
        return payload

    @property
    def job_id(self) -> str:
        """Return the preferred identifier for backwards compatibility."""

        return self.legacy_job_id or self.id


class OptimizerTaskStopResponse(BaseModel):
    """Response payload confirming a stop request for an optimizer task."""

    accepted: bool = Field(
        ...,
        description="Indicates whether the downstream service accepted the stop request",
    )
    status: str = Field(
        ...,
        description="Downstream status describing the resulting task state",
    )


class OptimizerTaskDeleteResponse(BaseModel):
    """Response payload describing the outcome of a delete request."""

    deleted: bool = Field(..., description="Whether the job was deleted downstream")
    status: str | None = Field(
        None,
        description="Optional downstream status associated with the deletion",
    )


class OptimizerMetadataResponse(BaseModel):
    """Describes available metrics, algorithms and defaults for optimisation."""

    model_config = ConfigDict(extra="ignore")

    base_metrics: list[str] = Field(
        default_factory=list,
        description="Collection of base metrics supported by the optimizer",
    )
    feature_metrics: list[str] = Field(
        default_factory=list,
        description="Collection of feature metrics supported by the optimizer",
    )
    algorithms: list[str] = Field(
        default_factory=list,
        description="Optimisation algorithms exposed by the downstream service",
    )
    defaults: dict[str, Any] = Field(
        default_factory=dict,
        description="Default configuration values advertised by the optimizer",
    )


class OptimizerParameterGroupCombination(BaseModel):
    """Summary of a single parameter combination for comparison tables."""

    combination_index: int | None = Field(default=None, alias="combinationIndex")
    feature: str | None = None
    parameters: Mapping[str, Any] = Field(default_factory=dict)
    sharpe: float | None = Field(default=None, alias="sharpe")
    total_return: float | None = Field(default=None, alias="totalReturn")
    max_drawdown: float | None = Field(default=None, alias="maxDrawdown")
    horizon_average_return: float | None = Field(
        default=None, alias="horizonAverageReturn"
    )
    horizon_total_return: float | None = Field(default=None, alias="horizonTotalReturn")
    horizon_hit_rate: float | None = Field(default=None, alias="horizonHitRate")
    horizon_sharpe_ratio: float | None = Field(default=None, alias="horizonSharpeRatio")
    horizon_max_drawdown: float | None = Field(default=None, alias="horizonMaxDrawdown")
    score: float | None = Field(default=None, alias="score")

    model_config = ConfigDict(populate_by_name=True)


class OptimizerParameterGroupMetrics(BaseModel):
    """Aggregated performance metrics for a plan/horizon pair."""

    sharpe_ratio: float | None = Field(default=None, alias="sharpeRatio")
    total_return: float | None = Field(default=None, alias="totalReturn")
    max_drawdown: float | None = Field(default=None, alias="maxDrawdown")
    score: float | None = Field(default=None, alias="score")

    model_config = ConfigDict(populate_by_name=True)


class OptimizerParameterGroupRankings(BaseModel):
    """Rankings of a plan relative to others for key metrics."""

    sharpe_ratio: int | None = Field(default=None, alias="sharpeRatio")
    total_return: int | None = Field(default=None, alias="totalReturn")
    max_drawdown: int | None = Field(default=None, alias="maxDrawdown")

    model_config = ConfigDict(populate_by_name=True)


class OptimizerParameterGroupEntry(BaseModel):
    """Aggregated optimiser results for a plan at a specific horizon."""

    plan_id: str = Field(alias="planId")
    plan_name: str = Field(alias="planName")
    symbol: str
    horizon: str
    top_by_sharpe: OptimizerParameterGroupCombination | None = Field(
        default=None, alias="topBySharpe"
    )
    top_by_return: OptimizerParameterGroupCombination | None = Field(
        default=None, alias="topByReturn"
    )
    top_by_drawdown: OptimizerParameterGroupCombination | None = Field(
        default=None, alias="topByDrawdown"
    )
    metrics: OptimizerParameterGroupMetrics = Field(
        default_factory=OptimizerParameterGroupMetrics
    )
    rankings: OptimizerParameterGroupRankings = Field(
        default_factory=OptimizerParameterGroupRankings
    )

    model_config = ConfigDict(populate_by_name=True)


class OptimizerParameterGroupsResponse(BaseModel):
    """Response payload containing optimiser comparison groups."""

    groups: dict[str, list[OptimizerParameterGroupEntry]] = Field(default_factory=dict)


class OptimizerPlanPayload(BaseModel):
    """Representation of optimisation plan metadata."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., description="Unique identifier of the optimisation plan")
    name: str = Field(..., description="Display name of the plan")
    symbol: str = Field(..., description="Primary trading symbol for the plan")
    algorithm: str = Field(..., description="Optimisation algorithm to execute")
    base_metrics: list[str] = Field(default_factory=list, description="Base metrics to track")
    feature_metrics: list[str] = Field(
        default_factory=list,
        description="Feature metrics used for extended evaluation",
    )
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Optimiser parameter overrides for the plan",
    )
    start_date: str | None = Field(None, description="Inclusive backtest start date")
    end_date: str | None = Field(None, description="Inclusive backtest end date")
    frequency_minutes: int | None = Field(
        None, description="Minutes between successive plan executions"
    )
    iterations: int | None = Field(None, description="Maximum number of optimisation iterations")
    created_at: datetime = Field(..., description="Plan creation timestamp")
    updated_at: datetime = Field(..., description="Timestamp of the last plan modification")
    is_active: bool = Field(..., description="Whether the plan is currently scheduled")
    last_run_at: datetime | None = Field(
        None, description="Timestamp of the most recent plan execution"
    )


class OptimizerPlanResponse(BaseModel):
    """Envelope returned when querying a single plan."""

    plan: OptimizerPlanPayload


class OptimizerPlanListResponse(BaseModel):
    """Response payload returned when listing plans."""

    plans: list[OptimizerPlanPayload] = Field(default_factory=list)


class OptimizerPlanDataRangePayload(BaseModel):
    """Available market data window for an optimisation symbol."""

    model_config = ConfigDict(extra="ignore")

    start_date: str | None = Field(
        None,
        description="Inclusive earliest trading date available for the symbol",
    )
    end_date: str | None = Field(
        None,
        description="Inclusive latest trading date available for the symbol",
    )


class OptimizerPlanReportPayload(BaseModel):
    """Representation of an optimisation plan execution report."""

    model_config = ConfigDict(extra="ignore")

    task_id: str = Field(..., description="Identifier of the execution task")
    state: str = Field(..., description="Current task state")
    created_at: datetime = Field(..., description="Task creation timestamp")
    completed_at: datetime | None = Field(None, description="Task completion timestamp")
    report: dict[str, Any] | None = Field(None, description="Structured optimisation result")
    runtime: dict[str, Any] | None = Field(None, description="Runtime metrics snapshot")
    message: str | None = Field(None, description="Optional status message")


class OptimizerPlanReportListResponse(BaseModel):
    """Envelope wrapping a collection of plan execution reports."""

    reports: list[OptimizerPlanReportPayload] = Field(default_factory=list)


class OptimizerPlanRunResponse(BaseModel):
    """Response payload returned when triggering a plan execution."""

    plan: OptimizerPlanPayload
    report: OptimizerPlanReportPayload


class OptimizerPlanCombinationEntry(BaseModel):
    """Representation of a persisted plan combination entry."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    task_id: str = Field(alias="taskId")
    job_id: str | None = Field(default=None, alias="jobId")
    combination_index: int | None = Field(default=None, alias="combinationIndex")
    feature: str | None = None
    completed_at: datetime | None = Field(default=None, alias="completedAt")
    score: float | None = Field(default=None, alias="score")
    metrics: Mapping[str, Any] = Field(default_factory=dict)
    summary: Mapping[str, Any] = Field(default_factory=dict)
    horizons: Mapping[str, Mapping[str, Any]] = Field(default_factory=dict)
    horizon_columns: Mapping[str, Any] = Field(default_factory=dict, alias="horizonColumns")
    parameters_json: str = Field(default="{}", alias="parametersJson")
    parameters: Mapping[str, Any] = Field(default_factory=dict)


class OptimizerPlanCombinationListResponse(BaseModel):
    """Envelope returned when listing plan combinations."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    plan_id: str = Field(alias="planId")
    total: int
    offset: int
    limit: int
    sort_by: str = Field(alias="sortBy")
    sort_order: str = Field(alias="sortOrder")
    metrics: Sequence[str] = Field(default_factory=list)
    summary_fields: Sequence[str] = Field(default_factory=list, alias="summaryFields")
    horizon_fields: Mapping[str, Sequence[str]] = Field(default_factory=dict, alias="horizonFields")
    entries: Sequence[OptimizerPlanCombinationEntry] = Field(default_factory=list)


class OptimizerServiceError(RuntimeError):
    """Base exception raised for optimizer proxy failures."""


@dataclass(slots=True)
class OptimizerServiceResponseError(OptimizerServiceError):
    """Raised when the downstream optimizer service responds with an error."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - formatting helper
        message = self.detail or "Optimizer service returned an error"
        return f"{message} (status={self.status_code})"


class OptimizerServiceUnavailable(OptimizerServiceError):
    """Raised when the optimizer service cannot be reached."""


class OptimizerServiceClient:
    """HTTP client wrapper used to communicate with the optimizer service."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it was created."""

        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def submit_job(self, payload: Mapping[str, Any]) -> OptimizerJobPayload:
        """Submit a new optimizer job and return its snapshot."""

        response = await self._request("POST", "/optimizer/tasks", json=dict(payload))
        job = response.get("job") if isinstance(response, Mapping) else None
        if not isinstance(job, Mapping):
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )
        return OptimizerJobPayload.model_validate(job)

    async def list_jobs(self) -> OptimizerJobListResponse:
        """Retrieve all optimizer jobs."""

        response = await self._request("GET", "/optimizer/tasks")
        return OptimizerJobListResponse.model_validate(response)

    async def get_job(self, job_id: str) -> OptimizerJobPayload:
        """Fetch a single optimizer job snapshot."""

        response = await self._request("GET", f"/optimizer/tasks/{job_id}")
        job = response.get("job") if isinstance(response, Mapping) else None
        if not isinstance(job, Mapping):
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )
        return OptimizerJobPayload.model_validate(job)

    async def get_job_result(self, job_id: str) -> OptimizerJobResultResponse:
        """Fetch the result for a completed optimizer job."""

        response = await self._request(
            "GET", f"/optimizer/tasks/{job_id}/result"
        )
        return OptimizerJobResultResponse.model_validate(response)

    async def stop_job(self, job_id: str) -> OptimizerTaskStopResponse:
        """Request termination of an optimizer job."""

        response = await self._request("POST", f"/optimizer/tasks/{job_id}/stop")
        if not isinstance(response, Mapping):
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )
        return OptimizerTaskStopResponse.model_validate(response)

    async def delete_job(self, job_id: str) -> bool:
        """Delete an optimizer job by identifier."""

        response = await self._request("DELETE", f"/optimizer/tasks/{job_id}")
        if isinstance(response, Mapping):
            deleted = response.get("deleted")
            if isinstance(deleted, bool):
                return deleted
        raise OptimizerServiceResponseError(
            502,
            "Optimizer service returned an unexpected payload",
        )

    async def get_dom_coverage(
        self, symbol: str, *, limit: int | None = None
    ) -> list[OptimizerDomCoveragePayload]:
        """Fetch DOM coverage statistics for a given symbol."""

        params: dict[str, Any] = {"symbol": symbol}
        if limit is not None:
            params["limit"] = limit

        response = await self._request("GET", "/optimize/dom/coverage", params=params)

        items: list[Any]
        if isinstance(response, list):
            items = response
        elif isinstance(response, Mapping):
            collection = response.get("items")
            if isinstance(collection, list):
                items = collection
            else:
                items = [response]
        else:
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )

        coverage: list[OptimizerDomCoveragePayload] = []
        for item in items:
            if isinstance(item, Mapping):
                coverage.append(OptimizerDomCoveragePayload.from_summary(item))
        return coverage

    async def get_metadata(self) -> OptimizerMetadataResponse:
        """Fetch optimizer configuration metadata from the downstream service."""

        response = await self._request("GET", "/optimize/metadata")
        return OptimizerMetadataResponse.model_validate(response)

    async def list_plans(self) -> OptimizerPlanListResponse:
        """Retrieve all optimisation plans."""

        response = await self._request("GET", "/optimize/plans")
        return OptimizerPlanListResponse.model_validate(response)

    async def create_plan(self, payload: Mapping[str, Any]) -> OptimizerPlanPayload:
        """Create a new optimisation plan."""

        response = await self._request("POST", "/optimize/plans", json=dict(payload))
        plan = response.get("plan") if isinstance(response, Mapping) else None
        if not isinstance(plan, Mapping):
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )
        return OptimizerPlanPayload.model_validate(plan)

    async def update_plan(
        self, plan_id: str, payload: Mapping[str, Any]
    ) -> OptimizerPlanPayload:
        """Update an existing optimisation plan."""

        response = await self._request(
            "PATCH", f"/optimize/plans/{plan_id}", json=dict(payload)
        )
        plan = response.get("plan") if isinstance(response, Mapping) else None
        if not isinstance(plan, Mapping):
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )
        return OptimizerPlanPayload.model_validate(plan)

    async def delete_plan(self, plan_id: str) -> bool:
        """Delete a plan by identifier."""

        response = await self._request("DELETE", f"/optimize/plans/{plan_id}")
        if isinstance(response, Mapping):
            deleted = response.get("deleted")
            if isinstance(deleted, bool):
                return deleted
        raise OptimizerServiceResponseError(
            502,
            "Optimizer service returned an unexpected payload",
        )

    async def start_plan(self, plan_id: str) -> OptimizerPlanPayload:
        """Mark a plan as active."""

        response = await self._request("POST", f"/optimize/plans/{plan_id}/start")
        plan = response.get("plan") if isinstance(response, Mapping) else None
        if not isinstance(plan, Mapping):
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )
        return OptimizerPlanPayload.model_validate(plan)

    async def stop_plan(self, plan_id: str) -> OptimizerPlanPayload:
        """Mark a plan as inactive."""

        response = await self._request("POST", f"/optimize/plans/{plan_id}/stop")
        plan = response.get("plan") if isinstance(response, Mapping) else None
        if not isinstance(plan, Mapping):
            raise OptimizerServiceResponseError(
                502,
                "Optimizer service returned an unexpected payload",
            )
        return OptimizerPlanPayload.model_validate(plan)

    async def run_plan(self, plan_id: str) -> OptimizerPlanRunResponse:
        """Trigger plan execution and return the resulting snapshot."""

        response = await self._request("POST", f"/optimize/plans/{plan_id}/run")
        return OptimizerPlanRunResponse.model_validate(response)

    async def list_plan_reports(self, plan_id: str) -> OptimizerPlanReportListResponse:
        """List execution reports for a plan."""

        response = await self._request(
            "GET", f"/optimize/plans/{plan_id}/reports"
        )
        return OptimizerPlanReportListResponse.model_validate(response)

    async def list_plan_combinations(
        self,
        plan_id: str,
        *,
        offset: int | None = None,
        limit: int | None = None,
        sort: str | None = None,
        order: str | None = None,
        sort_by: str | None = None,
        sort_order: str | None = None,
    ) -> OptimizerPlanCombinationListResponse:
        """Fetch persisted plan combinations for ``plan_id``."""

        params: dict[str, Any] = {}
        if offset is not None:
            params["offset"] = offset
        if limit is not None:
            params["limit"] = limit
        if sort:
            params["sort"] = sort
        if order:
            params["order"] = order
        if sort_by:
            params["sortBy"] = sort_by
        if sort_order:
            params["sortOrder"] = sort_order

        response = await self._request(
            "GET",
            f"/optimize/plans/{plan_id}/combinations",
            params=params or None,
        )
        return OptimizerPlanCombinationListResponse.model_validate(response)

    async def get_plan_data_range(self, symbol: str) -> OptimizerPlanDataRangePayload:
        """Retrieve available market data bounds for ``symbol``."""

        response = await self._request(
            "GET",
            "/optimize/plans/data-range",
            params={"symbol": symbol},
        )
        return OptimizerPlanDataRangePayload.model_validate(response)

    async def list_parameter_groups(self) -> OptimizerParameterGroupsResponse:
        """Fetch optimiser parameter comparison groups from the downstream service."""

        response = await self._request("GET", "/optimize/parameter-groups")
        return OptimizerParameterGroupsResponse.model_validate(response)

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
        client = await self._ensure_client()
        try:
            response = await client.request(method, path, params=params, json=json)
        except httpx.RequestError as exc:
            raise OptimizerServiceUnavailable(
                "Optimizer service request failed"
            ) from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise OptimizerServiceResponseError(response.status_code, detail)

        try:
            return response.json()
        except ValueError as exc:
            raise OptimizerServiceResponseError(
                response.status_code,
                "Optimizer service returned invalid JSON",
            ) from exc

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
