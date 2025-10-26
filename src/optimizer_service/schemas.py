"""Pydantic schemas for the optimizer service API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator

from .generation import StrategyGenerationRequest, StrategyGenerationResult
from .models import (
    OptimizerJobRequest,
    OptimizerJobResult,
    OptimizerJobSnapshot,
    OptimizerJobStatus,
    OptimizerParameterSpace,
)
from .plan_store import OptimizerPlan, OptimizerPlanReport
from .chunk_utils import normalise_chunk_payload
from .report_utils import (
    TOP_COMBINATION_LIMIT,
    ensure_uri,
    normalise_fail_reasons,
    normalise_mapping,
    normalise_summary,
    normalise_top_combinations,
)

PLAN_REPORT_SCHEMA_VERSION = "optimizer-plan-report.v2"
PLAN_REPORT_COMPATIBILITY: Mapping[str, Any] = {
    "minimum_client_version": "2024.05",
    "notes": "Responses always include 'top_combinations' and 'combinations_uri' fields.",
}

__all__ = [
    "StrategyGenerationPayload",
    "StrategyGenerationResponse",
    "OptimizerJobSubmission",
    "OptimizerJobModel",
    "OptimizerJobListResponse",
    "OptimizerJobResponse",
    "OptimizerJobResultModel",
    "OptimizerJobResultResponse",
    "OptimizerMetadataResponse",
    "OptimizerPlanPayload",
    "OptimizerPlanModel",
    "OptimizerPlanResponse",
    "OptimizerPlanListResponse",
    "OptimizerPlanDataRangeResponse",
    "OptimizerPlanReportModel",
    "OptimizerPlanReportListResponse",
    "OptimizerPlanRunResponse",
    "PLAN_REPORT_SCHEMA_VERSION",
    "PLAN_REPORT_COMPATIBILITY",
    "PlanCombinationEntry",
    "PlanCombinationListResponse",
    "OptimizerParameterSpaceModel",
    "OptimizerParameterGroupCombination",
    "OptimizerParameterGroupEntry",
    "OptimizerParameterGroupMetrics",
    "OptimizerParameterGroupRankings",
    "OptimizerParameterGroupsResponse",
    "OptimizerStrategyCreation",
    "OptimizerTaskStopResponse",
    "OptimizerTaskDeleteResponse",
    "OptimizerChunkStateModel",
    "OptimizerChunkResultModel",
    "OptimizerChunkStagingModel",
    "OptimizerTaskChunkProgressModel",
    "OptimizerTaskChunkListResponse",
]


class ParameterSpaceModel(RootModel[Mapping[str, Sequence[Any]]]):
    """Represents the search space for optimizer jobs."""

    root: Mapping[str, Sequence[Any]]

    @field_validator("root")
    @classmethod
    def validate_space(cls, value: Mapping[str, Sequence[Any]]):  # noqa: ANN001
        cleaned: dict[str, list[Any]] = {}
        for key, values in value.items():
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                cleaned[str(key)] = list(values)
            else:
                cleaned[str(key)] = [values]
        return cleaned

    def as_request_mapping(self) -> Mapping[str, Sequence[Any]]:
        return self.root


def _empty_space() -> ParameterSpaceModel:
    return ParameterSpaceModel.model_validate({})


def _load_chunk_state(value: Any) -> "OptimizerChunkStateModel | None":
    if isinstance(value, OptimizerChunkStateModel):
        return value
    payload = normalise_chunk_payload(value)
    if payload is None:
        return None
    return OptimizerChunkStateModel.model_validate(payload)


def _normalise_report_payload(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None

    summary = normalise_summary(value.get("summary"))
    details = normalise_summary(value.get("details"))
    horizons = normalise_mapping(value.get("horizons"))

    top_candidates: Any = value.get("top_combinations")
    if top_candidates is None:
        top_candidates = summary.get("top_combinations")
    if top_candidates is None:
        top_candidates = value.get("results")
    if top_candidates is None:
        top_candidates = value.get("combinations")

    top_combinations = normalise_top_combinations(
        top_candidates, limit=TOP_COMBINATION_LIMIT
    )

    summary.pop("top_combinations", None)
    if details is not None:
        details.pop("top_combinations", None)

    payload: dict[str, Any] = {}
    if summary:
        payload["summary"] = summary

    if top_combinations:
        payload["top_combinations"] = top_combinations
        payload["results"] = list(top_combinations)
    else:
        payload["top_combinations"] = []
        payload["results"] = []

    best_parameters = normalise_mapping(value.get("best_parameters"))
    payload["best_parameters"] = best_parameters

    if details:
        payload["details"] = details
    if horizons:
        payload["horizons"] = horizons

    combinations_uri = ensure_uri(value.get("combinations_uri"))
    payload["combinations_uri"] = combinations_uri

    payload["schema_version"] = PLAN_REPORT_SCHEMA_VERSION
    payload["compatibility"] = dict(PLAN_REPORT_COMPATIBILITY)

    fail_reasons = normalise_fail_reasons(value.get("fail_reasons"))
    if not fail_reasons and summary:
        fail_reasons = normalise_fail_reasons(summary.pop("fail_reasons", None))
    if not fail_reasons and details:
        fail_reasons = normalise_fail_reasons(details.pop("fail_reasons", None))
    if fail_reasons:
        payload["fail_reasons"] = fail_reasons

    return payload


class OptimizerChunkResultModel(BaseModel):
    """Metadata describing a completed chunk result."""

    best_parameters: Mapping[str, Any] = Field(default_factory=dict)
    summary: Mapping[str, Any] = Field(default_factory=dict)
    horizons: Mapping[str, Mapping[str, Any]] = Field(default_factory=dict)
    samples: int | None = None
    completed_at: datetime | None = None
    combinations: Sequence[Mapping[str, Any]] = Field(default_factory=list)
    combinations_uri: str | Sequence[str] | None = None

    model_config = ConfigDict(extra="allow")

    @field_validator("horizons", mode="before")
    @classmethod
    def _validate_horizons(cls, value: Any) -> Mapping[str, Mapping[str, Any]]:
        if not isinstance(value, Mapping):
            return {}
        return {
            str(horizon): dict(metrics)
            for horizon, metrics in value.items()
            if isinstance(metrics, Mapping)
        }

    @field_validator("combinations", mode="before")
    @classmethod
    def _validate_combinations(cls, value: Any) -> Sequence[Mapping[str, Any]]:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            cleaned: list[Mapping[str, Any]] = []
            for entry in value:
                if isinstance(entry, Mapping):
                    cleaned.append({str(key): val for key, val in entry.items()})
            return cleaned
        return []


class OptimizerChunkStagingModel(BaseModel):
    """Aggregated staging state for in-flight chunk processing."""

    best_parameters: Mapping[str, Any] = Field(default_factory=dict)
    summary: Mapping[str, Any] = Field(default_factory=dict)
    horizons: Mapping[str, Mapping[str, Any]] = Field(default_factory=dict)
    samples: int | None = None
    combinations: Sequence[Mapping[str, Any]] = Field(default_factory=list)
    combinations_uri: Sequence[str] | str | None = None

    model_config = ConfigDict(extra="allow")

    @field_validator("horizons", mode="before")
    @classmethod
    def _validate_horizons(cls, value: Any) -> Mapping[str, Mapping[str, Any]]:
        if not isinstance(value, Mapping):
            return {}
        return {
            str(horizon): dict(metrics)
            for horizon, metrics in value.items()
            if isinstance(metrics, Mapping)
        }

    @field_validator("combinations", mode="before")
    @classmethod
    def _validate_combinations(cls, value: Any) -> Sequence[Mapping[str, Any]]:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            cleaned: list[Mapping[str, Any]] = []
            for entry in value:
                if isinstance(entry, Mapping):
                    cleaned.append({str(key): val for key, val in entry.items()})
            return cleaned
        return []


class OptimizerChunkStateModel(BaseModel):
    """Structured representation of chunk execution state."""

    count: int | None = None
    completed: int | None = None
    completed_chunks: Sequence[int] = Field(default_factory=list)
    active: int | None = None
    size: int | None = None
    progress: Mapping[str, Mapping[str, Any]] = Field(default_factory=dict)
    results: Mapping[str, OptimizerChunkResultModel] = Field(default_factory=dict)
    staging: OptimizerChunkStagingModel | None = None

    model_config = ConfigDict(extra="allow")

    @field_validator("completed_chunks", mode="before")
    @classmethod
    def _validate_completed_chunks(cls, value: Any) -> Sequence[int]:
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
            return []
        cleaned: list[int] = []
        for entry in value:
            try:
                cleaned.append(int(entry))
            except (TypeError, ValueError):
                continue
        return cleaned

    @field_validator("progress", mode="before")
    @classmethod
    def _validate_progress(cls, value: Any) -> Mapping[str, Mapping[str, Any]]:
        if not isinstance(value, Mapping):
            return {}
        cleaned: dict[str, Mapping[str, Any]] = {}
        for key, entry in value.items():
            if isinstance(entry, Mapping):
                cleaned[str(key)] = dict(entry)
        return cleaned

    @field_validator("results", mode="before")
    @classmethod
    def _validate_results(cls, value: Any) -> Mapping[str, Mapping[str, Any]]:
        if not isinstance(value, Mapping):
            return {}
        cleaned: dict[str, Mapping[str, Any]] = {}
        for key, entry in value.items():
            if isinstance(entry, Mapping):
                cleaned[str(key)] = dict(entry)
        return cleaned

    @classmethod
    def from_raw(cls, value: Any) -> "OptimizerChunkStateModel | None":
        return _load_chunk_state(value)


class OptimizerTaskChunkProgressModel(BaseModel):
    """Represents progress information for a single chunk."""

    chunk_id: int = Field(alias="chunkId")
    status: Literal["pending", "running", "completed"]
    detail: Mapping[str, Any] = Field(default_factory=dict)
    result: OptimizerChunkResultModel | None = None

    model_config = ConfigDict(populate_by_name=True)


class OptimizerTaskChunkListResponse(BaseModel):
    """Aggregated chunk execution progress for an optimizer task."""

    job_id: str = Field(alias="jobId")
    plan_id: str = Field(alias="planId")
    total_chunks: int = Field(alias="totalChunks")
    completed: int
    completed_chunks: Sequence[int] = Field(default_factory=list, alias="completedChunks")
    chunks: Sequence[OptimizerTaskChunkProgressModel]
    staging: OptimizerChunkStagingModel | None = None

    model_config = ConfigDict(populate_by_name=True)

class OptimizerParameterSpaceModel(BaseModel):
    """Structured parameter space with shared and feature-specific ranges."""

    base: ParameterSpaceModel = Field(default_factory=_empty_space)
    features: Mapping[str, ParameterSpaceModel] = Field(default_factory=dict)

    @field_validator("features", mode="before")
    @classmethod
    def validate_features(cls, value: Any) -> Mapping[str, Mapping[str, Sequence[Any]]]:
        if not isinstance(value, Mapping):
            return {}
        cleaned: dict[str, Mapping[str, Sequence[Any]]] = {}
        for key, payload in value.items():
            if isinstance(payload, ParameterSpaceModel):
                cleaned[str(key)] = payload.as_request_mapping()
            elif isinstance(payload, Mapping):
                cleaned[str(key)] = ParameterSpaceModel.model_validate(payload).as_request_mapping()
        return cleaned

    @field_validator("features", mode="after")
    @classmethod
    def convert_features(
        cls, value: Mapping[str, Mapping[str, Sequence[Any]]]
    ) -> Mapping[str, ParameterSpaceModel]:
        return {
            key: ParameterSpaceModel.model_validate(payload) for key, payload in value.items()
        }

    @classmethod
    def from_domain(cls, space: OptimizerParameterSpace) -> "OptimizerParameterSpaceModel":
        return cls(
            base=ParameterSpaceModel.model_validate(space.base),
            features={
                feature: ParameterSpaceModel.model_validate(params)
                for feature, params in space.features.items()
            },
        )

    @classmethod
    def from_legacy(cls, mapping: Mapping[str, Sequence[Any]]) -> "OptimizerParameterSpaceModel":
        return cls(base=ParameterSpaceModel.model_validate(mapping))

    def to_domain(self) -> OptimizerParameterSpace:
        return OptimizerParameterSpace(
            base=self.base.as_request_mapping(),
            features={
                feature: space.as_request_mapping() for feature, space in self.features.items()
            },
        )

    def flatten(self) -> Mapping[str, Sequence[Any]]:
        flat: dict[str, Sequence[Any]] = dict(self.base.as_request_mapping())
        for feature, space in self.features.items():
            for key, values in space.as_request_mapping().items():
                flat[f"{feature}.{key}"] = values
        return flat

    def iter_combinations(self) -> Iterable[Mapping[str, Any]]:
        for combination in self.to_domain().iter_combinations():
            yield dict(combination.parameters)


class OptimizerJobSubmission(BaseModel):
    """Payload submitted to create a new optimizer job."""

    strategy_id: str = Field(..., description="Strategy identifier to optimise")
    parameter_space: OptimizerParameterSpaceModel = Field(
        default_factory=OptimizerParameterSpaceModel,
        description="Parameter ranges grouped by field",
    )
    objective: str = Field(default="sharpe", description="Optimisation objective key")
    metadata: Mapping[str, Any] = Field(default_factory=dict)
    plan_id: str | None = Field(None, description="Optional optimizer plan identifier")
    job_id: str | None = Field(None, description="Optional client-supplied job identifier")

    def to_request(self) -> OptimizerJobRequest:
        return OptimizerJobRequest(
            strategy_id=self.strategy_id,
            parameter_space=self.parameter_space.to_domain(),
            objective=self.objective,
            metadata=dict(self.metadata),
            plan_id=self.plan_id,
            job_id=self.job_id,
        )


class OptimizerJobResultModel(BaseModel):
    """Representation of an optimizer job result."""

    best_parameters: Mapping[str, Any]
    summary: Mapping[str, Any] = Field(default_factory=dict)
    horizons: Mapping[str, Mapping[str, Any]] = Field(default_factory=dict)
    combinations_uri: str | None = None
    samples: int
    completed_at: datetime
    chunks: OptimizerChunkStateModel | None = None

    @classmethod
    def from_domain(
        cls,
        result: OptimizerJobResult,
        *,
        chunks: Any | None = None,
    ) -> "OptimizerJobResultModel":
        chunk_state = _load_chunk_state(chunks)
        return cls(
            best_parameters=dict(result.best_parameters),
            summary=dict(result.summary),
            horizons={
                str(horizon): dict(values)
                for horizon, values in result.horizons.items()
            },
            combinations_uri=result.combinations_uri,
            samples=result.samples,
            completed_at=result.completed_at,
            chunks=chunk_state,
        )


class OptimizerJobModel(BaseModel):
    """Serializer for optimizer job snapshots."""

    id: str
    legacy_job_id: str | None = None
    plan_id: str = Field(..., description="Identifier of the plan associated with the job")
    strategy_id: str
    objective: str
    status: OptimizerJobStatus
    progress: float
    created_at: datetime
    updated_at: datetime
    metadata: Mapping[str, Any]
    parameter_space: OptimizerParameterSpaceModel
    result: OptimizerJobResultModel | None = None
    error: str | None = None
    chunks: OptimizerChunkStateModel | None = None
    processed_combinations: int | None = None
    total_combinations: int | None = None
    eta_seconds: float | None = None

    @classmethod
    def from_snapshot(cls, snapshot: OptimizerJobSnapshot) -> "OptimizerJobModel":
        chunk_state = None
        if isinstance(snapshot.metadata, Mapping):
            chunk_state = _load_chunk_state(snapshot.metadata.get("_chunks"))
        result = None
        if snapshot.result is not None:
            result = OptimizerJobResultModel.from_domain(
                snapshot.result,
                chunks=chunk_state,
            )
        return cls(
            id=snapshot.id,
            legacy_job_id=snapshot.legacy_job_id,
            plan_id=snapshot.plan_id,
            strategy_id=snapshot.strategy_id,
            objective=snapshot.objective,
            status=snapshot.status,
            progress=snapshot.progress,
            created_at=snapshot.created_at,
            updated_at=snapshot.updated_at,
            metadata=dict(snapshot.metadata),
            parameter_space=OptimizerParameterSpaceModel.from_domain(
                snapshot.parameter_space
            ),
            result=result,
            error=snapshot.error,
            chunks=chunk_state,
            processed_combinations=snapshot.processed_combinations,
            total_combinations=snapshot.total_combinations,
            eta_seconds=snapshot.eta_seconds,
        )


class OptimizerJobResponse(BaseModel):
    job: OptimizerJobModel


class OptimizerJobListResponse(BaseModel):
    items: Sequence[OptimizerJobModel]


class OptimizerJobResultResponse(BaseModel):
    id: str
    plan_id: str
    status: OptimizerJobStatus
    result: OptimizerJobResultModel
    error: str | None = None
    chunks: OptimizerChunkStateModel | None = None
    processed_combinations: int | None = None
    total_combinations: int | None = None
    eta_seconds: float | None = None

    @classmethod
    def from_snapshot(cls, snapshot: OptimizerJobSnapshot) -> "OptimizerJobResultResponse":
        if snapshot.result is None:
            raise ValueError("Snapshot does not contain a result")
        chunk_state = None
        if isinstance(snapshot.metadata, Mapping):
            chunk_state = _load_chunk_state(snapshot.metadata.get("_chunks"))
        return cls(
            id=snapshot.id,
            plan_id=snapshot.plan_id,
            status=snapshot.status,
            result=OptimizerJobResultModel.from_domain(
                snapshot.result,
                chunks=chunk_state,
            ),
            error=snapshot.error,
            chunks=chunk_state,
            processed_combinations=snapshot.processed_combinations,
            total_combinations=snapshot.total_combinations,
            eta_seconds=snapshot.eta_seconds,
        )


class StrategyGenerationPayload(BaseModel):
    """Request payload for generating a strategy file."""

    template: Literal["dom", "candle"] = Field(..., description="Template identifier to render")
    class_name: str | None = Field(None, description="Optional class name override")
    strategy_type: str | None = Field(None, description="Strategy type identifier")
    file_name: str | None = Field(None, description="Optional Python module file name")
    description: str | None = Field(None, description="Optional class docstring")
    symbol: str | None = Field(None, description="Primary trading symbol")
    overwrite: bool = Field(False, description="Whether to overwrite existing files")

    def to_domain(self) -> StrategyGenerationRequest:
        return StrategyGenerationRequest(
            template=self.template,
            class_name=self.class_name,
            strategy_type=self.strategy_type,
            file_name=self.file_name,
            description=self.description,
            symbol=self.symbol,
            overwrite=self.overwrite,
        )


class StrategyGenerationResponse(BaseModel):
    """Response payload describing a generated strategy module."""

    class_name: str
    file_path: str
    module: str
    template: str
    strategy_type: str
    compliant: bool
    diagnostics: list[str] = Field(default_factory=list)

    @classmethod
    def from_domain(cls, result: StrategyGenerationResult) -> "StrategyGenerationResponse":
        return cls(
            class_name=result.class_name,
            file_path=str(result.file_path),
            module=result.module,
            template=result.template,
            strategy_type=result.strategy_type,
            compliant=result.compliant,
            diagnostics=list(result.diagnostics),
        )


class OptimizerMetadataResponse(BaseModel):
    """Describes available metrics and algorithms for optimisation."""

    base_metrics: list[str] = Field(default_factory=list)
    feature_metrics: list[str] = Field(default_factory=list)
    algorithms: list[str] = Field(default_factory=list)
    defaults: Mapping[str, Any] = Field(default_factory=dict)


class OptimizerPlanPayload(BaseModel):
    """Payload accepted when creating or updating a plan."""

    name: str | None = None
    symbol: str | None = None
    algorithm: str | None = None
    base_metrics: Sequence[str] | None = None
    feature_metrics: Sequence[str] | None = None
    parameters: Mapping[str, Any] | None = None
    start_date: str | None = None
    end_date: str | None = None
    frequency_minutes: int | None = None
    iterations: int | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for field_name in (
            "name",
            "symbol",
            "algorithm",
            "base_metrics",
            "feature_metrics",
            "parameters",
            "start_date",
            "end_date",
            "frequency_minutes",
            "iterations",
        ):
            value = getattr(self, field_name)
            if value is not None:
                payload[field_name] = value
        return payload


class OptimizerPlanModel(BaseModel):
    id: str
    name: str
    symbol: str
    algorithm: str
    base_metrics: list[str]
    feature_metrics: list[str]
    parameters: Mapping[str, Any]
    start_date: str | None
    end_date: str | None
    frequency_minutes: int | None
    iterations: int | None
    created_at: datetime
    updated_at: datetime
    is_active: bool
    last_run_at: datetime | None

    @classmethod
    def from_domain(cls, plan: OptimizerPlan) -> "OptimizerPlanModel":
        return cls(
            id=plan.id,
            name=plan.name,
            symbol=plan.symbol,
            algorithm=plan.algorithm,
            base_metrics=list(plan.base_metrics),
            feature_metrics=list(plan.feature_metrics),
            parameters=dict(plan.parameters),
            start_date=plan.start_date,
            end_date=plan.end_date,
            frequency_minutes=plan.frequency_minutes,
            iterations=plan.iterations,
            created_at=plan.created_at,
            updated_at=plan.updated_at,
            is_active=plan.is_active,
            last_run_at=plan.last_run_at,
        )


class OptimizerPlanResponse(BaseModel):
    plan: OptimizerPlanModel


class OptimizerPlanListResponse(BaseModel):
    plans: list[OptimizerPlanModel]


class OptimizerPlanDataRangeResponse(BaseModel):
    start_date: str | None
    end_date: str | None


def _build_report_meta(
    *, service_version: str | None = None, top_limit: int | None = None
) -> Mapping[str, Any]:
    meta: dict[str, Any] = {"schema_version": PLAN_REPORT_SCHEMA_VERSION}
    if service_version:
        meta["service_version"] = service_version
    if top_limit is not None:
        try:
            meta["top_combination_limit"] = int(top_limit)
        except (TypeError, ValueError):
            pass
    meta["compatibility"] = dict(PLAN_REPORT_COMPATIBILITY)
    return meta


class OptimizerPlanReportModel(BaseModel):
    task_id: str
    state: str
    job_id: str | None = None
    created_at: datetime
    completed_at: datetime | None
    report: Mapping[str, Any] | None = None
    runtime: Mapping[str, Any] | None = None
    message: str | None = None
    chunks: OptimizerChunkStateModel | None = None
    meta: Mapping[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_domain(
        cls,
        report: OptimizerPlanReport,
        *,
        service_version: str | None = None,
        top_limit: int | None = None,
    ) -> "OptimizerPlanReportModel":
        raw_report_payload = dict(report.report) if report.report else None
        runtime_payload = dict(report.runtime) if report.runtime else None

        chunk_state = None
        if runtime_payload and "chunks" in runtime_payload:
            chunk_state = _load_chunk_state(runtime_payload.get("chunks"))
        if chunk_state is None and raw_report_payload and "chunks" in raw_report_payload:
            chunk_state = _load_chunk_state(raw_report_payload.get("chunks"))
        if chunk_state is not None:
            chunk_dump = chunk_state.model_dump(mode="json")
            if runtime_payload and "chunks" in runtime_payload:
                runtime_payload["chunks"] = chunk_dump
            if raw_report_payload and "chunks" in raw_report_payload:
                raw_report_payload["chunks"] = chunk_dump
        else:
            if runtime_payload and "chunks" in runtime_payload:
                normalised_runtime = normalise_chunk_payload(runtime_payload.get("chunks"))
                if normalised_runtime is not None:
                    runtime_payload["chunks"] = normalised_runtime
            if raw_report_payload and "chunks" in raw_report_payload:
                normalised_report = normalise_chunk_payload(
                    raw_report_payload.get("chunks")
                )
                if normalised_report is not None:
                    raw_report_payload["chunks"] = normalised_report

        report_payload = (
            _normalise_report_payload(raw_report_payload)
            if raw_report_payload
            else None
        )
        if report_payload is not None:
            if chunk_state is not None:
                report_payload["chunks"] = chunk_state.model_dump(mode="json")
            elif raw_report_payload and "chunks" in raw_report_payload:
                report_payload["chunks"] = raw_report_payload["chunks"]

        return cls(
            task_id=report.task_id,
            state=report.state,
            job_id=report.job_id,
            created_at=report.created_at,
            completed_at=report.completed_at,
            report=report_payload,
            runtime=runtime_payload,
            message=report.message,
            chunks=chunk_state,
            meta=_build_report_meta(
                service_version=service_version, top_limit=top_limit
            ),
        )


class OptimizerPlanReportListResponse(BaseModel):
    reports: list[OptimizerPlanReportModel]


class OptimizerPlanRunResponse(BaseModel):
    plan: OptimizerPlanModel
    report: OptimizerPlanReportModel


class PlanCombinationEntry(BaseModel):
    """Aggregated combination record reconstructed from persisted Parquet rows."""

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

    model_config = ConfigDict(populate_by_name=True)


class PlanCombinationListResponse(BaseModel):
    """Response payload for plan combination listing."""

    plan_id: str = Field(alias="planId")
    total: int
    offset: int
    limit: int
    sort_by: str = Field(alias="sortBy")
    sort_order: Literal["asc", "desc"] = Field(alias="sortOrder")
    metrics: Sequence[str] = Field(default_factory=list)
    summary_fields: Sequence[str] = Field(default_factory=list, alias="summaryFields")
    horizon_fields: Mapping[str, Sequence[str]] = Field(default_factory=dict, alias="horizonFields")
    entries: Sequence[PlanCombinationEntry] = Field(default_factory=list)

    model_config = ConfigDict(populate_by_name=True)


class OptimizerParameterGroupCombination(BaseModel):
    """Summary of a single parameter combination for comparison tables."""

    combination_index: int | None = Field(default=None, alias="combinationIndex")
    feature: str | None = None
    parameters: Mapping[str, Any] = Field(default_factory=dict)
    sharpe: float | None = Field(default=None, alias="sharpe")
    total_return: float | None = Field(default=None, alias="totalReturn")
    max_drawdown: float | None = Field(default=None, alias="maxDrawdown")
    horizon_average_return: float | None = Field(default=None, alias="horizonAverageReturn")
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
    metrics: OptimizerParameterGroupMetrics = Field(default_factory=OptimizerParameterGroupMetrics)
    rankings: OptimizerParameterGroupRankings = Field(default_factory=OptimizerParameterGroupRankings)

    model_config = ConfigDict(populate_by_name=True)


class OptimizerParameterGroupsResponse(BaseModel):
    groups: dict[str, list[OptimizerParameterGroupEntry]] = Field(default_factory=dict)


class OptimizerTaskStopResponse(BaseModel):
    accepted: bool


class OptimizerTaskDeleteResponse(BaseModel):
    """Response payload returned when deleting an optimizer task."""

    deleted: bool
    status: str | None = Field(default=None, description="Human readable deletion state")


class OptimizerStrategyCreation(BaseModel):
    """Payload accepted when generating a strategy from optimisation output."""

    strategy_name: str
    plan_id: str | None = None
    task_id: str | None = None
    base_parameters: Mapping[str, Any] = Field(default_factory=dict)
    feature_parameters: Mapping[str, Any] = Field(default_factory=dict)

    def to_generation_request(self) -> StrategyGenerationRequest:
        description = f"Auto-generated strategy derived from plan {self.plan_id or 'N/A'}."
        return StrategyGenerationRequest(
            template="dom",
            class_name=self.strategy_name,
            description=description,
            symbol=str(self.base_parameters.get("symbol") or "ES"),
            overwrite=True,
        )
