"""Async client wrappers for the AI Model Ops gateway service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Sequence

import httpx
from urllib.parse import urlencode
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "FusionConfigPayload",
    "TrainingJobRequestPayload",
    "OptimizeJobRequestPayload",
    "JobAcceptedResponse",
    "JobStatusResponse",
    "ModelVersionSummary",
    "ModelVersionListResponse",
    "ModelSummary",
    "ModelRegistryResponse",
    "ActivateModelRequest",
    "NewsModelRegistrationRequest",
    "NewsModelRegistrationResponse",
    "NewsModelSummary",
    "NewsModelListResponse",
    "ExperimentStageMetric",
    "ExperimentStageProgress",
    "ExperimentProgressEntry",
    "ExperimentProgressListResponse",
    "FusionProviderRegistrationRequest",
    "FusionProviderRegistrationResponse",
    "FusionProviderSummary",
    "FusionProviderListResponse",
    "FusionDefaultsSummary",
    "SyntheticControlSettings",
    "FusionDefaultsResponse",
    "TemplateResources",
    "ResourceTemplate",
    "ResourceTemplateListResponse",
    "NewsActivationWebhookPayload",
    "AiModelOpsOverviewResponse",
    "ModelCapabilityTag",
    "ModelCompatibility",
    "ModelLatestTraining",
    "CatalogModel",
    "ModelCatalogResponse",
    "DatasetArtifactSummary",
    "DatasetArtifactListResponse",
    "DatasetCacheEntry",
    "DatasetCacheListResponse",
    "DatasetMaterializeRequest",
    "DatasetSplitCreateRequest",
    "CachedDatasetSplit",
    "DatasetDefaults",
    "DatasetSplitListResponse",
    "DatasetSplitFeatureStatistic",
    "DatasetSplitFeatureResponse",
    "ModelOpsServiceClient",
    "ModelOpsServiceError",
    "ModelOpsServiceResponseError",
    "ModelOpsServiceUnavailable",
]


class FusionConfigPayload(BaseModel):
    """Configuration describing how news fusion should be applied."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    enable_news_features: bool = Field(False, alias="enable_news_features")
    strategy: str | None = Field(
        None, description="Optional fusion strategy identifier when supported."
    )
    confidence_threshold: float | None = Field(
        None, alias="confidence_threshold", description="Confidence threshold override"
    )
    news_weight: float | None = Field(
        None, alias="news_weight", description="Relative contribution of news features"
    )
    weights: Mapping[str, float] | None = Field(
        default=None, description="Optional weight mapping used for individual signals"
    )
    news_model_version: str | None = Field(
        default=None,
        alias="news_model_version",
        serialization_alias="news_model_version",
        description="Identifier of the selected news sentiment model",
    )

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(by_alias=True, exclude_none=True)
        return payload


class TrainingJobRequestPayload(BaseModel):
    """Payload submitted when creating training jobs."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    symbol: str
    timeframe: str
    start_at: str = Field(alias="start_at")
    end_at: str = Field(alias="end_at")
    features: Sequence[str]
    resource_template: str | None = Field(default=None, alias="resource_template")
    synthetic_rows: int | None = Field(default=None, alias="synthetic_rows")
    fusion: FusionConfigPayload = Field(default_factory=FusionConfigPayload)

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(by_alias=True, exclude_none=True)
        payload["fusion"] = self.fusion.to_payload()
        return payload


class HyperParameterSpacePayload(BaseModel):
    """Definition of the hyper-parameter search space."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    algorithm: str = Field(default="grid")
    parameters: Mapping[str, Any] = Field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class OptimizeJobRequestPayload(BaseModel):
    """Payload accepted when creating optimisation jobs."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    base_job_id: str | None = Field(default=None, alias="base_job_id")
    search_space: HyperParameterSpacePayload = Field(
        default_factory=HyperParameterSpacePayload, alias="search_space"
    )
    fusion: FusionConfigPayload = Field(default_factory=FusionConfigPayload)

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(by_alias=True, exclude_none=True)
        payload["fusion"] = self.fusion.to_payload()
        payload["search_space"] = self.search_space.to_payload()
        return payload


class JobAcceptedResponse(BaseModel):
    """Response returned when the downstream service accepts a job."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    job_id: str = Field(alias="job_id")
    status: str = Field(default="accepted")


class JobStatusResponse(BaseModel):
    """Representation of a job status snapshot."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    job_id: str = Field(alias="job_id")
    status: str
    job_type: str = Field(alias="job_type")
    detail: Mapping[str, Any] | None = None


class ModelVersionSummary(BaseModel):
    """Summary describing a registered trend model version."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    version: str
    metrics: Mapping[str, float] = Field(default_factory=dict)
    job_id: str | None = Field(default=None, alias="job_id")
    metadata: Mapping[str, Any] | None = None


class ModelVersionListResponse(BaseModel):
    """Container for model version listings."""

    model_config = ConfigDict(extra="ignore")

    versions: Sequence[ModelVersionSummary] = Field(default_factory=list)


class ModelSummary(BaseModel):
    """Summary describing a registered model."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: str
    display_name: str | None = Field(default=None, alias="displayName")
    latest_version: str | None = Field(default=None, alias="latestVersion")
    latest_version_metadata: ModelVersionSummary | None = Field(
        default=None, alias="latestVersionMetadata"
    )


class ModelRegistryResponse(BaseModel):
    """Response returned when listing registered models."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    models: Sequence[ModelSummary] = Field(default_factory=list)


class ActivateModelRequest(BaseModel):
    """Request body used when activating a model version."""

    model_config = ConfigDict(extra="allow")

    reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class NewsModelMetadataPayload(BaseModel):
    """Metadata describing a news sentiment model registration."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    embedding_dimension: int = Field(alias="embedding_dimension")
    score_min: float = Field(alias="score_min")
    score_max: float = Field(alias="score_max")
    latency_ms: int | None = Field(default=None, alias="latency_ms")
    description: str | None = None


class NewsModelRegistrationRequest(BaseModel):
    """Request payload submitted when registering a news model."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    version: str
    metrics: Mapping[str, float] = Field(default_factory=dict)
    artifact_path: str | None = Field(default=None, alias="artifact_path")
    metadata: NewsModelMetadataPayload

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class NewsModelRegistrationResponse(BaseModel):
    """Response returned when registering a news sentiment model."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True, protected_namespaces=())

    model_id: str = Field(alias="model_id")
    version: str
    active: bool | None = None


class NewsModelSummary(BaseModel):
    """Summary describing a registered news sentiment model."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    label: str
    latency_ms: int | None = Field(default=None, alias="latency_ms")
    active: bool | None = None


class NewsModelListResponse(BaseModel):
    """Container returned when listing news sentiment models."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    models: Sequence[NewsModelSummary] = Field(default_factory=list)
    active_version: str | None = Field(default=None, alias="active_version")


class ExperimentStageMetric(BaseModel):
    """Metric emitted for an experiment stage."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: str
    value: float | int | str | bool | None = None
    formatted_value: str | None = Field(
        default=None, alias="formattedValue", serialization_alias="formattedValue"
    )
    timestamp: str | None = None


class ExperimentStageProgress(BaseModel):
    """Snapshot describing progress for a single experiment stage."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    stage: str
    status: str
    started_at: str | None = Field(default=None, alias="startedAt")
    completed_at: str | None = Field(default=None, alias="completedAt")
    metrics: Sequence[ExperimentStageMetric] = Field(default_factory=tuple)
    message: str | None = None


class ExperimentProgressEntry(BaseModel):
    """Aggregated progress information for an experiment."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    experiment_id: str = Field(alias="experimentId")
    job_id: str | None = Field(default=None, alias="jobId")
    status: str
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")
    stages: Sequence[ExperimentStageProgress] = Field(default_factory=tuple)
    metadata: Mapping[str, Any] | None = None


class ExperimentProgressListResponse(BaseModel):
    """Response container returned when listing experiment progress."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    experiments: Sequence[ExperimentProgressEntry] = Field(default_factory=tuple)
    next_cursor: str | None = Field(
        default=None, alias="nextCursor", serialization_alias="nextCursor"
    )


class FusionProviderRegistrationRequest(BaseModel):
    """Request payload submitted when registering a fusion provider."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    provider_id: str = Field(alias="provider_id")
    provider_type: str = Field(alias="provider_type")
    name: str
    description: str | None = None
    metadata: Mapping[str, Any] = Field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        payload = self.model_dump(by_alias=True, exclude_none=True)
        payload["metadata"] = dict(self.metadata)
        return payload


class FusionProviderRegistrationResponse(BaseModel):
    """Response returned when registering a fusion provider."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    provider_id: str = Field(alias="provider_id")
    active: bool


class FusionProviderSummary(BaseModel):
    """Summary describing a configured fusion provider."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    provider_id: str = Field(alias="provider_id")
    name: str
    provider_type: str = Field(alias="provider_type")
    description: str | None = None
    metadata: Mapping[str, Any] = Field(default_factory=dict)
    active: bool = False


class FusionProviderListResponse(BaseModel):
    """Response returned when listing fusion providers."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    providers: Sequence[FusionProviderSummary] = Field(default_factory=list)
    active_provider_id: str | None = Field(default=None, alias="active_provider_id")


class FusionDefaultsSummary(BaseModel):
    """Summary describing fusion defaults surfaced to the UI."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    horizon: str
    lookback: str
    fusion_strategy: str = Field(alias="fusionStrategy", serialization_alias="fusionStrategy")
    window: str


class SyntheticControlSettings(BaseModel):
    """Synthetic dataset controls returned alongside fusion defaults."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    max_rows: int = Field(alias="maxRows", serialization_alias="maxRows")
    noise_level: float = Field(alias="noiseLevel", serialization_alias="noiseLevel")
    seasonal_resample: str | None = Field(
        default=None,
        alias="seasonalResample",
        serialization_alias="seasonalResample",
    )


class FusionDefaultsResponse(BaseModel):
    """Response payload describing fusion defaults and synthetic controls."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    defaults: FusionDefaultsSummary
    synthetic: SyntheticControlSettings


class TemplateResources(BaseModel):
    """Resource allocation summary used by resource templates."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    cpu: int
    memory_gb: int = Field(alias="memoryGb", serialization_alias="memoryGb")
    gpu: int | None = None


class ResourceTemplate(BaseModel):
    """Descriptor representing a resource template entry."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    name: str
    description: str | None = None
    resources: TemplateResources


class ResourceTemplateListResponse(BaseModel):
    """Response payload returned when listing resource templates."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    templates: Sequence[ResourceTemplate] = Field(default_factory=tuple)


class NewsActivationWebhookPayload(BaseModel):
    """Webhook payload used when syncing activations from external services."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    version: str
    provider_id: str | None = Field(default=None, alias="provider_id")

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class FusionOverview(BaseModel):
    """Overview describing fusion defaults."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    enabled: bool
    strategy: str
    confidence_threshold: float = Field(alias="confidence_threshold")
    news_weight: float = Field(alias="news_weight")
    news_model_version: str | None = Field(
        default=None, alias="news_model_version"
    )


class JobOverviewSummary(BaseModel):
    """Summary of recently submitted jobs."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    job_id: str = Field(alias="job_id")
    job_type: str = Field(alias="job_type")
    status: str
    submitted_at: str | None = Field(default=None, alias="submitted_at")
    symbol: str | None = None
    timeframe: str | None = None


class JobResultSummary(BaseModel):
    """Summary describing a recent job result event."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    job_id: str = Field(alias="job_id")
    job_type: str = Field(alias="job_type")
    status: str
    timestamp: str | None = None
    metrics: Mapping[str, float] = Field(default_factory=dict)


class ActivationOverview(BaseModel):
    """Snapshot describing the currently active model version."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True, protected_namespaces=())

    model_name: str = Field(alias="model_name")
    version: str
    activated_at: str | None = Field(default=None, alias="activated_at")
    reason: str | None = None
    metrics: Mapping[str, float] = Field(default_factory=dict)
    news_model_version: str | None = Field(
        default=None, alias="news_model_version"
    )


class AiModelOpsOverviewResponse(BaseModel):
    """Aggregated overview response returned by the downstream service."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True, protected_namespaces=())

    model_name: str = Field(alias="model_name")
    fusion: FusionOverview
    active_model: ActivationOverview | None = Field(
        default=None, alias="active_model"
    )
    recent_jobs: Sequence[JobOverviewSummary] = Field(
        default_factory=list, alias="recent_jobs"
    )
    recent_results: Sequence[JobResultSummary] = Field(
        default_factory=list, alias="recent_results"
    )
    gpu_utilisation: Mapping[str, float] = Field(
        default_factory=dict, alias="gpu_utilisation"
    )


class ModelCapabilityTag(BaseModel):
    """Capability or trait exposed by a catalogued model."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    key: str
    label: str
    description: str | None = None


class ModelCompatibility(BaseModel):
    """Dataset compatibility requirements for a catalogued model."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    timeframes: Sequence[str] = Field(default_factory=tuple)
    min_sequence_length: int | None = None
    feature_modes: Sequence[str] = Field(default_factory=tuple)
    label_types: Sequence[str] = Field(default_factory=tuple)
    supported_converters: Sequence[str] = Field(default_factory=tuple)
    notes: str | None = None


class ModelLatestTraining(BaseModel):
    """Summary of the latest recorded training job for a model."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    version: str
    job_id: str | None = None
    status: str | None = None
    completed_at: str | None = None
    metrics: Mapping[str, float] = Field(default_factory=dict)
    dataset_id: str | None = None
    preferred_converter: str | None = None
    notes: str | None = None
    artifact_path: str | None = None


class DatasetConverter(BaseModel):
    """Metadata describing a dataset converter."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    label: str
    description: str | None = None
    output_granularity: str | None = None
    supported_granularities: Sequence[str] = Field(default_factory=tuple)
    allowed_families: Sequence[str] = Field(default_factory=tuple)


class CatalogModel(BaseModel):
    """Aggregated catalog entry describing a model available to operators."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    key: str
    display_name: str
    family: str
    granularity: str
    status: str = "production"
    default_converter: str | None = None
    supported: bool = True
    documentation_url: str | None = None
    capabilities: Sequence[ModelCapabilityTag] = Field(default_factory=tuple)
    compatibility: ModelCompatibility
    latest_training: ModelLatestTraining | None = None
    registry_model_name: str | None = None


class ModelCatalogResponse(BaseModel):
    """Response payload returned when listing catalogued models."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    models: Sequence[CatalogModel] = Field(default_factory=tuple)
    total: int = 0
    converters: Sequence[DatasetConverter] = Field(default_factory=tuple)


class DatasetArtifactSummary(BaseModel):
    """Metadata describing a materialised dataset artifact."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    split: str
    file_name: str = Field(alias="file_name")
    size_bytes: int = Field(alias="size_bytes")
    modified_at: datetime = Field(alias="modified_at")


class DatasetArtifactListResponse(BaseModel):
    """Response returned when listing dataset artifacts for a job."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    job_id: str
    artifacts: Sequence[DatasetArtifactSummary] = Field(default_factory=tuple)


class DatasetCacheEntry(BaseModel):
    """Metadata describing a cached dataset split."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    split: str
    file_name: str = Field(alias="file_name")
    size_bytes: int = Field(alias="size_bytes")
    modified_at: datetime = Field(alias="modified_at")


class DatasetCacheListResponse(BaseModel):
    """Response returned when listing cached dataset splits."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    splits: Sequence[DatasetCacheEntry] = Field(default_factory=tuple)


class DatasetMaterializeRequest(BaseModel):
    """Request payload used to materialise cached datasets for a job."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    split: str


class DatasetSplitCreateRequest(BaseModel):
    """Request payload for triggering dataset split generation."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    symbol: str
    interval: str
    lookback: int
    start_at: datetime = Field(alias="start_at")
    end_at: datetime = Field(alias="end_at")
    split: str
    synthetic: bool = False

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


class CachedDatasetSplit(BaseModel):
    """Metadata about a cached dataset split."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    symbol: str
    interval: str
    split: str
    lookback: int
    synthetic: bool = False
    lookback_window: str = Field(alias="lookbackWindow")
    rows: int
    feature_count: int = Field(alias="featureCount")
    created_at: datetime = Field(alias="createdAt")
    start_at: datetime | None = Field(default=None, alias="startAt")
    end_at: datetime | None = Field(default=None, alias="endAt")
    features: Sequence[str] = Field(default_factory=tuple)


class DatasetDefaults(BaseModel):
    """Dataset preparation defaults."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    cache_path: str = Field(alias="cachePath")
    default_symbol: str = Field(alias="defaultSymbol")
    default_interval: str = Field(alias="defaultInterval")
    sequence_length: int = Field(alias="sequenceLength")


class DatasetSplitListResponse(BaseModel):
    """Response payload returned when listing prepared dataset splits."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    splits: Sequence[CachedDatasetSplit] = Field(default_factory=tuple)
    synthetic_enabled: bool = Field(alias="syntheticEnabled", default=False)
    defaults: DatasetDefaults | None = None


class DatasetSplitFeatureStatistic(BaseModel):
    """Describes aggregated statistics for a single feature column."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    feature: str
    mean: float
    std: float
    min: float
    max: float
    missing_ratio: float | None = Field(alias="missingRatio", default=None)


class DatasetSplitFeatureResponse(BaseModel):
    """Response payload for feature preview requests."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    statistics: Sequence[DatasetSplitFeatureStatistic] = Field(default_factory=tuple)
    warnings: Sequence[str] = Field(default_factory=tuple)
    split: str | None = None
    symbol: str | None = None
    interval: str | None = None
    lookback: int | None = None
    synthetic: bool | None = None


class ModelOpsServiceError(RuntimeError):
    """Base exception raised when the AI Model Ops service proxy fails."""


@dataclass(slots=True)
class ModelOpsServiceResponseError(ModelOpsServiceError):
    """Raised when the downstream AI Model Ops service returns an error response."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - formatting helper
        message = self.detail or "AI Model Ops service returned an error"
        return f"{message} (status={self.status_code})"


class ModelOpsServiceUnavailable(ModelOpsServiceError):
    """Raised when the AI Model Ops service cannot be reached."""


class ModelOpsServiceClient:
    """HTTP client wrapper for interacting with the AI Model Ops service."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._base_url_resolver = base_url_resolver

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def submit_training_job(
        self, payload: TrainingJobRequestPayload
    ) -> JobAcceptedResponse:
        response = await self._request(
            "POST", "/ai-model-ops/train_jobs", json=payload.to_payload()
        )
        return JobAcceptedResponse.model_validate(response)

    async def submit_optimize_job(
        self, payload: OptimizeJobRequestPayload
    ) -> JobAcceptedResponse:
        response = await self._request(
            "POST", "/ai-model-ops/optimize_jobs", json=payload.to_payload()
        )
        return JobAcceptedResponse.model_validate(response)

    async def get_job(self, job_id: str) -> JobStatusResponse:
        response = await self._request("GET", f"/ai-model-ops/jobs/{job_id}")
        return JobStatusResponse.model_validate(response)

    async def list_jobs(self) -> Mapping[str, Any]:
        """List recent jobs tracked by the Model Ops service."""

        response = await self._request("GET", "/ai-model-ops/jobs")
        return response

    async def list_experiment_progress(self) -> ExperimentProgressListResponse:
        """Return experiment progress snapshots from the Model Ops service."""

        response = await self._request("GET", "/ai-model-ops/experiments/progress")
        return ExperimentProgressListResponse.model_validate(response)

    async def list_models(self) -> ModelRegistryResponse:
        response = await self._request("GET", "/ai-model-ops/models")
        return ModelRegistryResponse.model_validate(response)

    async def list_model_catalog(self, supported: bool | None = None) -> ModelCatalogResponse:
        """List catalogued models, optionally filtering to supported ones."""

        query = ""
        if supported is not None:
            query = f"?supported={'true' if supported else 'false'}"
        response = await self._request("GET", f"/ai-model-ops/model_catalog{query}")
        return ModelCatalogResponse.model_validate(response)

    async def list_model_versions(
        self, model_name: str
    ) -> ModelVersionListResponse:
        response = await self._request(
            "GET", f"/ai-model-ops/models/{model_name}/versions"
        )
        return ModelVersionListResponse.model_validate(response)

    async def activate_model_version(
        self, model_name: str, version: str, payload: ActivateModelRequest
    ) -> None:
        await self._request(
            "POST",
            f"/ai-model-ops/models/{model_name}/{version}/activate",
            json=payload.to_payload() or None,
            expected_status={202, 200, 204},
        )

    async def get_overview(self) -> AiModelOpsOverviewResponse:
        response = await self._request("GET", "/ai-model-ops/overview")
        return AiModelOpsOverviewResponse.model_validate(response)

    async def list_registry(self) -> Mapping[str, Any]:
        """Return the model registry overview exposed by the service."""

        response = await self._request("GET", "/ai-model-ops/registry")
        return response

    async def register_news_model(
        self, payload: NewsModelRegistrationRequest
    ) -> NewsModelRegistrationResponse:
        response = await self._request(
            "POST",
            "/ai-model-ops/news-models/register",
            json=payload.to_payload(),
            expected_status={201, 202},
        )
        return NewsModelRegistrationResponse.model_validate(response)

    async def list_news_models(self) -> NewsModelListResponse:
        response = await self._request("GET", "/ai-model-ops/news-models")
        return NewsModelListResponse.model_validate(response)

    async def get_synthetic_dataset_enabled(self) -> bool:
        response = await self._request("GET", "/ai-model-ops/datasets/synthetic")
        return self._coerce_synthetic_enabled(response)

    async def toggle_synthetic_dataset(self, enabled: bool) -> bool:
        response = await self._request(
            "POST",
            "/ai-model-ops/datasets/synthetic",
            json={"enabled": enabled},
        )
        return self._coerce_synthetic_enabled(response)

    async def activate_news_model(self, version: str) -> None:
        await self._request(
            "POST",
            f"/ai-model-ops/news-models/{version}/activate",
            expected_status={202, 200, 204},
        )

    async def register_fusion_provider(
        self, payload: FusionProviderRegistrationRequest
    ) -> FusionProviderRegistrationResponse:
        response = await self._request(
            "POST",
            "/ai-model-ops/fusion-providers/register",
            json=payload.to_payload(),
            expected_status={201},
        )
        return FusionProviderRegistrationResponse.model_validate(response)

    async def list_fusion_providers(self) -> FusionProviderListResponse:
        response = await self._request(
            "GET", "/ai-model-ops/fusion-providers"
        )
        return FusionProviderListResponse.model_validate(response)

    async def get_fusion_defaults(self) -> FusionDefaultsResponse:
        response = await self._request("GET", "/ai-model-ops/fusion/defaults")
        return FusionDefaultsResponse.model_validate(response)

    async def list_resource_templates(self) -> ResourceTemplateListResponse:
        response = await self._request(
            "GET", "/ai-model-ops/resources/templates"
        )
        return ResourceTemplateListResponse.model_validate(response)

    async def activate_fusion_provider(self, provider_id: str) -> None:
        await self._request(
            "POST",
            f"/ai-model-ops/fusion-providers/{provider_id}/activate",
            expected_status={202, 200, 204},
        )

    async def send_news_activation_webhook(
        self, payload: NewsActivationWebhookPayload
    ) -> None:
        await self._request(
            "POST",
            "/ai-model-ops/news-models/activation-webhook",
            json=payload.to_payload(),
            expected_status={202, 200, 204},
        )

    async def stream_experiment_events(self) -> AsyncIterator[bytes]:
        """Stream experiment events from the downstream service."""

        client = await self._ensure_client()
        stream_ctx = client.stream("GET", "/ai-model-ops/experiments/events")
        try:
            response = await stream_ctx.__aenter__()
        except httpx.RequestError as exc:  # pragma: no cover - network errors
            raise ModelOpsServiceUnavailable(
                "AI Model Ops service request failed"
            ) from exc

        if response.status_code >= 400:
            detail = await self._extract_stream_error_detail(response)
            await stream_ctx.__aexit__(None, None, None)
            raise ModelOpsServiceResponseError(response.status_code, detail)

        async def iterator() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_raw():
                    if chunk:
                        yield chunk
            finally:
                await stream_ctx.__aexit__(None, None, None)

        return iterator()

    async def stream_training_events(self, model_key: str | None = None) -> AsyncIterator[bytes]:
        path = "/ai-model-ops/training/events"
        if model_key:
            path = f"{path}?{urlencode({'model_key': model_key})}"
        return await self._stream_request("GET", path)

    async def get_training_monitor(self, model_key: str | None = None) -> Mapping[str, Any]:
        path = "/ai-model-ops/training/monitor"
        if model_key:
            path = f"{path}?{urlencode({'model_key': model_key})}"
        response = await self._request("GET", path)
        if isinstance(response, Mapping):
            return response
        return {}

    async def list_cached_datasets(self) -> DatasetCacheListResponse:
        response = await self._request("GET", "/ai-model-ops/datasets/cache")
        return DatasetCacheListResponse.model_validate(response)

    async def download_cached_dataset(self, split: str) -> AsyncIterator[bytes]:
        return await self._stream_request("GET", f"/ai-model-ops/datasets/cache/{split}")

    async def delete_cached_dataset(self, split: str) -> None:
        await self._request(
            "DELETE",
            f"/ai-model-ops/datasets/cache/{split}",
            expected_status={204},
        )

    async def list_job_datasets(self, job_id: str) -> DatasetArtifactListResponse:
        response = await self._request("GET", f"/ai-model-ops/datasets/{job_id}")
        return DatasetArtifactListResponse.model_validate(response)

    async def download_job_dataset(self, job_id: str, split: str) -> AsyncIterator[bytes]:
        return await self._stream_request("GET", f"/ai-model-ops/datasets/{job_id}/{split}")

    async def delete_job_dataset(self, job_id: str, split: str) -> None:
        await self._request(
            "DELETE",
            f"/ai-model-ops/datasets/{job_id}/{split}",
            expected_status={204},
        )

    async def materialize_dataset(self, job_id: str, split: str) -> DatasetArtifactSummary:
        response = await self._request(
            "POST",
            f"/ai-model-ops/datasets/{job_id}/materialize",
            json={"split": split},
            expected_status={201},
        )
        return DatasetArtifactSummary.model_validate(response)

    async def create_dataset_split(
        self, payload: DatasetSplitCreateRequest
    ) -> CachedDatasetSplit:
        response = await self._request(
            "POST",
            "/ai-model-ops/datasets/splits",
            json=payload.to_payload(),
            expected_status={201},
        )
        return CachedDatasetSplit.model_validate(response)

    async def list_dataset_splits(self) -> DatasetSplitListResponse:
        response = await self._request("GET", "/ai-model-ops/datasets/splits")
        return DatasetSplitListResponse.model_validate(response)

    async def get_dataset_split_features(self, split: str) -> DatasetSplitFeatureResponse:
        response = await self._request(
            "GET", f"/ai-model-ops/datasets/splits/{split}/features"
        )
        return DatasetSplitFeatureResponse.model_validate(response)

    async def _stream_request(self, method: str, path: str) -> AsyncIterator[bytes]:
        client = await self._ensure_client()
        stream_ctx = client.stream(method, path)
        try:
            response = await stream_ctx.__aenter__()
        except httpx.RequestError as exc:
            raise ModelOpsServiceUnavailable("AI Model Ops service request failed") from exc

        if response.status_code >= 400:
            detail = await self._extract_stream_error_detail(response)
            await stream_ctx.__aexit__(None, None, None)
            raise ModelOpsServiceResponseError(response.status_code, detail)

        async def iterator() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_raw():
                    if chunk:
                        yield chunk
            finally:
                await stream_ctx.__aexit__(None, None, None)

        return iterator()

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._base_url_resolver is not None:
            resolved = await self._base_url_resolver()
            normalized = resolved.rstrip("/") if resolved else ""
            if normalized and normalized != self._base_url:
                self._base_url = normalized
                if self._client is not None:
                    await self._client.aclose()
                    self._client = None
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
        json: Mapping[str, Any] | None = None,
        expected_status: set[int] | None = None,
    ) -> Any:
        client = await self._ensure_client()
        try:
            response = await client.request(method, path, json=json)
        except httpx.RequestError as exc:  # pragma: no cover - network errors
            raise ModelOpsServiceUnavailable(
                "AI Model Ops service request failed"
            ) from exc

        allowed = expected_status or {200}
        if response.status_code not in allowed and response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise ModelOpsServiceResponseError(response.status_code, detail)

        if response.status_code in {204}:
            return {}

        try:
            return response.json()
        except ValueError as exc:
            raise ModelOpsServiceResponseError(
                response.status_code,
                "AI Model Ops service returned invalid JSON",
            ) from exc

    @staticmethod
    def _coerce_synthetic_enabled(response: Any) -> bool:
        if isinstance(response, Mapping):
            for key in ("syntheticEnabled", "enabled"):
                if key in response:
                    value = response[key]
                    return bool(value)
        if isinstance(response, bool):
            return response
        raise ModelOpsServiceResponseError(
            200, "AI Model Ops service returned an unexpected synthetic dataset response"
        )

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
    async def _extract_stream_error_detail(response: httpx.Response) -> str | None:
        try:
            await response.aread()
        except httpx.HTTPError:  # pragma: no cover - defensive read guard
            return None
        return ModelOpsServiceClient._extract_error_detail(response)
