"""Pydantic schemas for the AI Model Ops API."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class JobType(str, Enum):
    TRAINING = "training"
    OPTIMIZE = "optimize"


class FusionStrategy(str, Enum):
    """Strategies supported when fusing news sentiment signals."""

    EARLY = "early"
    MID = "mid"
    LATE = "late"


class FusionConfig(BaseModel):
    """Configuration for fusing additional signals like news sentiment."""

    enable_news_features: bool = Field(
        False,
        description="Whether news sentiment derived features should be included in the pipeline.",
    )
    strategy: FusionStrategy = Field(
        FusionStrategy.LATE,
        description="Fusion strategy to apply across training and evaluation stages.",
    )
    confidence_threshold: float = Field(
        0.6,
        ge=0.0,
        le=1.0,
        description="Minimum confidence a news signal must satisfy before it participates in fusion.",
    )
    news_weight: float = Field(
        0.5,
        ge=0.0,
        le=1.0,
        description="Relative weight assigned to the news sentiment contribution when fusion occurs.",
    )
    weights: Optional[Dict[str, float]] = Field(
        None,
        description="Optional weighting configuration for the fused feature sets.",
    )
    news_model_version: Optional[str] = Field(
        default=None,
        serialization_alias="news_model_version",
        validation_alias=AliasChoices("news_model_version", "newsModelVersion"),
        description="Identifier of the registered news sentiment model to use when fusion is enabled.",
    )

    @model_validator(mode="after")
    def _normalise_fields(self) -> "FusionConfig":
        if self.news_model_version:
            self.news_model_version = self.news_model_version.strip() or None
        if not self.enable_news_features:
            # When fusion is disabled ensure the strategy is reset to late fusion so
            # downstream components do not attempt to inject derived features.
            self.strategy = FusionStrategy.LATE
            if self.news_model_version:
                self.news_model_version = None
        return self

    def resolved_news_weight(self) -> float:
        """Return the effective weight applied to the news contribution."""

        if self.weights and "news" in self.weights:
            try:
                value = float(self.weights["news"])
            except (TypeError, ValueError):  # pragma: no cover - guarded by validation.
                value = self.news_weight
            else:
                if value < 0.0:
                    value = 0.0
                if value > 1.0:
                    value = 1.0
            return value
        return self.news_weight

    def is_default(self) -> bool:
        """Return ``True`` when the payload did not override any field."""

        return not self.model_dump(exclude_defaults=True, exclude_none=True)


class NewsSignalWindow(BaseModel):
    """Time window describing which news signals to export for training."""

    start_at: datetime = Field(..., description="Start timestamp for the signal export window.")
    end_at: datetime = Field(..., description="End timestamp for the signal export window.")

    @model_validator(mode="after")
    def _validate_end_after_start(self) -> "NewsSignalWindow":
        if self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        return self


class HyperParamSpace(BaseModel):
    """Definition of the hyper-parameter search space."""

    algorithm: str = Field(..., description="Name of the hyper-parameter search algorithm to use.")
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="Dictionary describing the tunable parameters and their ranges.",
    )


class TrainingJobRequest(BaseModel):
    """Request payload for starting a training job."""

    symbol: str = Field(..., description="Primary symbol for the training job.")
    timeframe: str = Field(..., description="Candlestick timeframe identifier, e.g. '1d' or '1h'.")
    start_at: datetime = Field(..., description="Start timestamp for the training interval.")
    end_at: datetime = Field(..., description="End timestamp for the training interval.")
    features: List[str] = Field(..., description="List of feature pipeline identifiers to enable.")
    resource_template: Optional[str] = Field(
        None, description="Named resource template describing compute allocation."
    )
    fusion: FusionConfig = Field(
        default_factory=FusionConfig,
        description="Fusion configuration specifying optional inputs like news features.",
    )
    news_model_version: Optional[str] = Field(
        default=None,
        serialization_alias="news_model_version",
        validation_alias=AliasChoices("news_model_version", "newsModelVersion"),
        description="Explicit news model version override for fusion reproducibility.",
    )
    news_signal_window: Optional[NewsSignalWindow] = Field(
        default=None,
        serialization_alias="news_signal_window",
        validation_alias=AliasChoices("news_signal_window", "newsSignalWindow"),
        description="Optional time window for exporting news signals during training.",
    )
    synthetic_rows: Optional[int] = Field(
        default=None,
        ge=0,
        description="Number of synthetic rows requested when fallback generation is required.",
    )
    train_records: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Preloaded training records resolved prior to scheduling.",
    )
    validation_records: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Preloaded validation records resolved prior to scheduling.",
    )
    data_fetch: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Metadata describing how the training dataset was assembled.",
    )
    train_dataset_id: Optional[str] = Field(
        default=None,
        serialization_alias="trainDatasetId",
        validation_alias=AliasChoices("trainDatasetId", "train_dataset_id"),
        description="Dataset identifier used for the training split.",
    )
    validation_dataset_id: Optional[str] = Field(
        default=None,
        serialization_alias="validationDatasetId",
        validation_alias=AliasChoices("validationDatasetId", "validation_dataset_id"),
        description="Dataset identifier used for the validation split.",
    )
    test_dataset_id: Optional[str] = Field(
        default=None,
        serialization_alias="testDatasetId",
        validation_alias=AliasChoices("testDatasetId", "test_dataset_id"),
        description="Dataset identifier used for the test split.",
    )

    @model_validator(mode="after")
    def _validate_end_after_start(self) -> "TrainingJobRequest":
        if self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        return self


class OptimizeJobRequest(BaseModel):
    """Request payload for starting an optimization job."""

    base_job_id: Optional[str] = Field(
        None, description="Identifier of a previous training job to resume from."
    )
    search_space: HyperParamSpace = Field(
        default_factory=lambda: HyperParamSpace(algorithm="grid", parameters={}),
        description="Hyper-parameter search space configuration.",
    )
    fusion: FusionConfig = Field(
        default_factory=FusionConfig,
        description="Fusion configuration shared with the training request schema.",
    )


class JobStatusResponse(BaseModel):
    """Response model describing the state of a job."""

    job_id: str = Field(..., description="Identifier of the tracked job.")
    status: str = Field(..., description="Current status of the job.")
    job_type: JobType = Field(..., description="Job type identifier.")
    detail: Optional[Dict[str, Any]] = Field(
        default=None, description="Optional additional metadata about the job."
    )


class JobAcceptedResponse(BaseModel):
    """Standard response returned when a job is accepted."""

    job_id: str = Field(..., description="Identifier of the accepted job.")
    status: Literal["accepted"] = Field(
        "accepted", description="Acceptance indicator."
    )


class ModelVersionSummary(BaseModel):
    """Summary of a registered model version."""

    version: str = Field(..., description="Version identifier for the model entry.")
    metrics: Dict[str, float] = Field(
        default_factory=dict,
        description="Evaluation metrics associated with the registered version.",
    )
    job_id: Optional[str] = Field(
        default=None,
        serialization_alias="job_id",
        validation_alias=AliasChoices("job_id", "jobId"),
        description="Identifier of the job that produced the model, when available.",
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional metadata captured during registration.",
    )


class ModelVersionListResponse(BaseModel):
    """Container for model version listings."""

    versions: List[ModelVersionSummary] = Field(
        default_factory=list,
        description="Collection of registered model versions.",
    )


class ModelSummary(BaseModel):
    """Summary entry returned when listing registered models."""

    name: str = Field(..., description="Registry identifier for the model.")
    display_name: Optional[str] = Field(
        default=None,
        serialization_alias="displayName",
        validation_alias=AliasChoices("displayName", "display_name"),
        description="Optional human friendly label for the model.",
    )
    latest_version: Optional[str] = Field(
        default=None,
        serialization_alias="latestVersion",
        validation_alias=AliasChoices("latestVersion", "latest_version"),
        description="Identifier of the most recently registered version, when available.",
    )
    latest_version_metadata: Optional[ModelVersionSummary] = Field(
        default=None,
        serialization_alias="latestVersionMetadata",
        validation_alias=AliasChoices("latestVersionMetadata", "latest_version_metadata"),
        description="Metadata describing the latest version when available.",
    )


class ModelRegistryResponse(BaseModel):
    """Response wrapper returned when listing registered models."""

    models: List[ModelSummary] = Field(
        default_factory=list,
        description="Registered models known to the service.",
    )


class ActivateModelRequest(BaseModel):
    """Request body for model activation."""

    reason: Optional[str] = Field(None, description="Optional reason recorded for the activation.")


class NewsModelMetadata(BaseModel):
    """Metadata describing a registered news sentiment model."""

    embedding_dimension: int = Field(
        ...,
        ge=1,
        description="Number of embedding dimensions or vocabulary size exposed by the news model.",
    )
    score_min: float = Field(..., description="Minimum score produced by the sentiment model.")
    score_max: float = Field(..., description="Maximum score produced by the sentiment model.")
    latency_ms: Optional[int] = Field(
        None,
        ge=0,
        description="Typical end-to-end latency in milliseconds for inference calls.",
    )
    description: Optional[str] = Field(
        None,
        description="Optional description or release notes for the news model version.",
    )

    @model_validator(mode="after")
    def _validate_score_range(self) -> "NewsModelMetadata":
        if self.score_max < self.score_min:
            raise ValueError("score_max must be greater than or equal to score_min")
        return self


class NewsModelRegistrationRequest(BaseModel):
    """Payload submitted by the news service when registering a model."""

    version: str = Field(..., min_length=1, description="Version identifier assigned by the news service.")
    metrics: Dict[str, float] = Field(
        default_factory=dict,
        description="Evaluation metrics captured during news model training.",
    )
    artifact_path: Optional[str] = Field(
        None,
        description="Optional path where the registered artefacts are stored.",
    )
    metadata: NewsModelMetadata = Field(
        ..., description="Metadata describing embedding size, score range and latency.",
    )


class NewsModelRegistrationResponse(BaseModel):
    """Response returned after registering a news sentiment model."""

    model_config = ConfigDict(protected_namespaces=())

    model_id: str = Field(..., description="Identifier assigned to the registered news model.")
    version: str = Field(..., description="Version identifier for the registered model.")
    active: bool = Field(..., description="Whether the version is currently the default for fusion.")


class NewsModelSummary(BaseModel):
    """Summary information for listing available news models."""

    id: str = Field(..., description="Identifier of the news model.")
    label: str = Field(..., description="Display label describing the model.")
    latency_ms: Optional[int] = Field(
        None,
        description="Approximate inference latency in milliseconds.",
        serialization_alias="latency_ms",
    )
    active: bool | None = Field(
        default=None,
        description="Whether this model is the currently active selection.",
    )


class NewsModelListResponse(BaseModel):
    """Response wrapper when listing registered news sentiment models."""

    models: List[NewsModelSummary] = Field(default_factory=list)
    active_version: Optional[str] = Field(
        default=None,
        description="Identifier of the active news model version, if any.",
    )


class FusionProviderRegistrationRequest(BaseModel):
    """Request payload submitted when registering a fusion provider."""

    provider_id: str = Field(..., description="Identifier of the provider.", alias="provider_id")
    provider_type: str = Field(..., description="Type of the provider.", alias="provider_type")
    name: str = Field(..., description="Display name for the provider.")
    description: Optional[str] = Field(
        default=None, description="Optional description of the provider."
    )
    metadata: Dict[str, Any] = Field(
        default_factory=dict, description="Arbitrary metadata describing the provider."
    )


class FusionProviderRegistrationResponse(BaseModel):
    """Response returned after registering a fusion provider."""

    provider_id: str = Field(..., alias="provider_id")
    active: bool = Field(..., description="Whether the provider is now active.")


class FusionProviderSummary(BaseModel):
    """Summary representation of a configured fusion provider."""

    provider_id: str = Field(..., alias="provider_id")
    name: str
    provider_type: str = Field(..., alias="provider_type")
    description: Optional[str] = Field(default=None)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    active: bool = False


class FusionProviderListResponse(BaseModel):
    """Response wrapper when listing fusion providers."""

    providers: List[FusionProviderSummary] = Field(default_factory=list)
    active_provider_id: Optional[str] = Field(
        default=None, alias="active_provider_id"
    )


class FusionProviderActivationRequest(BaseModel):
    """Request payload used when activating a fusion provider."""

    provider_id: str = Field(..., alias="provider_id")


class NewsActivationWebhook(BaseModel):
    """Webhook payload notifying about news model activations."""

    version: str = Field(..., description="Activated news model version.")
    provider_id: Optional[str] = Field(
        default=None,
        description="Associated fusion provider identifier, if any.",
        alias="provider_id",
    )


class FusionOverview(BaseModel):
    """Overview of the fusion defaults applied to new jobs."""

    enabled: bool = Field(..., description="Whether news fusion is enabled by default.")
    strategy: FusionStrategy = Field(..., description="Fusion strategy applied to training and inference.")
    confidence_threshold: float = Field(
        ..., description="Minimum confidence required for news signals to participate."
    )
    news_weight: float = Field(..., description="Relative weighting assigned to news features.")
    news_model_version: Optional[str] = Field(
        default=None,
        description="Default news sentiment model version assigned for fusion.",
    )


class JobOverviewSummary(BaseModel):
    """Summary describing recently submitted jobs."""

    job_id: str = Field(..., description="Identifier of the job.")
    job_type: JobType = Field(..., description="Type of the job.")
    status: str = Field(..., description="Current known status for the job.")
    submitted_at: Optional[datetime] = Field(
        default=None, description="Timestamp when the job was submitted."
    )
    symbol: Optional[str] = Field(default=None, description="Primary symbol used during training.")
    timeframe: Optional[str] = Field(default=None, description="Timeframe requested for the job.")


class JobResultSummary(BaseModel):
    """Summary describing the latest result events emitted for jobs."""

    job_id: str = Field(..., description="Identifier of the job emitting the event.")
    job_type: JobType = Field(..., description="Type of job that produced the event.")
    status: str = Field(..., description="Reported status for the result event.")
    timestamp: Optional[datetime] = Field(
        default=None, description="Timestamp attached to the result event, if present."
    )
    metrics: Dict[str, float] = Field(
        default_factory=dict, description="Metrics included in the result payload."
    )


class ActivationOverview(BaseModel):
    """Details about the currently active model version."""

    model_config = ConfigDict(protected_namespaces=())

    model_name: str = Field(..., description="Name of the trend model.")
    version: str = Field(..., description="Activated model version identifier.")
    activated_at: Optional[datetime] = Field(
        default=None, description="Timestamp when the version was activated."
    )
    reason: Optional[str] = Field(
        default=None,
        description="Optional reason recorded during activation.",
    )
    metrics: Dict[str, float] = Field(
        default_factory=dict, description="Latest metrics known for the activated model."
    )
    news_model_version: Optional[str] = Field(
        default=None,
        description="News model associated with the current fusion defaults.",
    )


class AiModelOpsOverviewResponse(BaseModel):
    """Aggregated overview used by the dashboard."""

    model_config = ConfigDict(protected_namespaces=())

    model_name: str = Field(..., description="Canonical name of the trend probability model.")
    fusion: FusionOverview = Field(..., description="Fusion defaults shared across jobs.")
    active_model: Optional[ActivationOverview] = Field(
        default=None, description="Information about the active model version, if available."
    )
    recent_jobs: List[JobOverviewSummary] = Field(
        default_factory=list, description="Recent jobs submitted to the service."
    )
    recent_results: List[JobResultSummary] = Field(
        default_factory=list, description="Recent result events emitted by the pipelines."
    )
    gpu_utilisation: Dict[str, float] = Field(
        default_factory=dict,
        description="Snapshot of GPU utilisation ratios recorded by recent jobs.",
    )


class StageMetric(BaseModel):
    """Metric summarising the outcome of a pipeline stage."""

    name: str = Field(..., description="Metric identifier.")
    value: float = Field(..., description="Numeric value associated with the metric.")
    unit: Optional[str] = Field(
        default=None,
        description="Optional unit that contextualises the metric value.",
    )


class StageProgress(BaseModel):
    """Progress state for a single pipeline stage."""

    stage: str = Field(..., description="Stage identifier.")
    status: Literal["pending", "running", "completed", "failed"] = Field(
        ..., description="Normalised status for the stage."
    )
    metrics: List[StageMetric] = Field(
        default_factory=list,
        description="Metrics emitted as part of the latest progress event for the stage.",
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        serialization_alias="updatedAt",
        description="Timestamp for the latest update recorded for the stage.",
    )


class ExperimentProgress(BaseModel):
    """Aggregated progress information for an experiment/job."""

    id: str = Field(..., description="Identifier of the tracked job.")
    job_name: str = Field(
        ..., serialization_alias="jobName", description="Human readable label for the job."
    )
    job_type: Literal["train", "optimize"] = Field(
        ..., serialization_alias="jobType", description="Job type displayed by the UI."
    )
    status: Literal["pending", "running", "completed", "failed"] = Field(
        ..., description="Overall status derived from stage progress."
    )
    stages: List[StageProgress] = Field(
        default_factory=list,
        description="Ordered collection of stage progress snapshots.",
    )
    submitted_at: Optional[datetime] = Field(
        default=None,
        serialization_alias="submittedAt",
        description="Timestamp when the job was submitted to the scheduler.",
    )


class ExperimentProgressResponse(BaseModel):
    """Response container wrapping experiment progress listings."""

    experiments: List[ExperimentProgress] = Field(
        default_factory=list,
        description="Collection of experiments visible to the dashboard.",
    )


class FusionDefaultsSummary(BaseModel):
    """Presentation friendly summary of fusion defaults."""

    horizon: str = Field(..., description="Forecast horizon used when training models.")
    lookback: str = Field(..., description="Lookback window applied to dataset preparation.")
    fusion_strategy: str = Field(
        ..., serialization_alias="fusionStrategy", description="Default fusion strategy label."
    )
    window: str = Field(..., description="Temporal window applied during fusion aggregation.")


class SyntheticControlSettings(BaseModel):
    """Synthetic data generation defaults surfaced to the UI."""

    max_rows: int = Field(
        ..., serialization_alias="maxRows", description="Maximum synthetic rows permitted."
    )
    noise_level: float = Field(
        ..., serialization_alias="noiseLevel", description="Noise ratio applied to synthetic rows."
    )
    seasonal_resample: Optional[str] = Field(
        default=None,
        serialization_alias="seasonalResample",
        description="Optional resampling hint for seasonality adjustments.",
    )


class FusionDefaultsResponse(BaseModel):
    """Response payload returned when fetching fusion defaults."""

    defaults: FusionDefaultsSummary = Field(..., description="Fusion defaults summary.")
    synthetic: SyntheticControlSettings = Field(
        ..., description="Synthetic dataset control defaults."
    )


class TemplateResources(BaseModel):
    """Resource allocation summary for a template."""

    cpu: int = Field(
        ...,
        ge=1,
        description="Number of CPU cores provisioned.",
    )
    memory_gb: int = Field(
        ...,
        ge=1,
        serialization_alias="memoryGb",
        validation_alias=AliasChoices("memoryGb", "memory_gb"),
        description="Memory allocated in gigabytes.",
    )
    gpu: Optional[int] = Field(
        default=None,
        ge=0,
        description="Optional GPU devices allocated to the template.",
    )


class TemplateResourcesUpdate(BaseModel):
    """Partial update payload for template resource allocations."""

    cpu: Optional[int] = Field(
        default=None,
        ge=1,
        description="Updated CPU core allocation.",
    )
    memory_gb: Optional[int] = Field(
        default=None,
        ge=1,
        serialization_alias="memoryGb",
        validation_alias=AliasChoices("memoryGb", "memory_gb"),
        description="Updated memory allocation in gigabytes.",
    )
    gpu: Optional[int] = Field(
        default=None,
        ge=0,
        description="Updated GPU allocation.",
    )


class ResourceTemplate(BaseModel):
    """Descriptor surfaced to the job creation wizard."""

    id: str = Field(..., description="Template identifier.")
    name: str = Field(..., description="Human readable name for the template.")
    description: Optional[str] = Field(
        default=None, description="Optional description shown in the wizard."
    )
    resources: TemplateResources = Field(
        ..., description="Resource allocation associated with the template."
    )


class ResourceTemplateCreate(BaseModel):
    """Payload used to create a resource template."""

    id: str = Field(..., description="Unique identifier for the template.")
    name: str = Field(..., description="Display name for the template.")
    description: Optional[str] = Field(
        default=None, description="Optional description visible to operators."
    )
    resources: TemplateResources = Field(
        ..., description="Resource allocation associated with the template."
    )

    @model_validator(mode="after")
    def _normalise(self) -> "ResourceTemplateCreate":
        identifier = self.id.strip()
        if not identifier:
            msg = "id must not be empty"
            raise ValueError(msg)
        if not re.fullmatch(r"[a-z0-9][a-z0-9-_]*", identifier):
            msg = (
                "id must contain only lowercase letters, numbers, dashes or underscores "
                "and start with an alphanumeric character"
            )
            raise ValueError(msg)
        self.id = identifier
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("name must not be empty")
        if self.description is not None:
            stripped = self.description.strip()
            self.description = stripped if stripped else None
        return self


class ResourceTemplateUpdate(BaseModel):
    """Payload used to update an existing resource template."""

    name: Optional[str] = Field(
        default=None, description="Updated display name for the template."
    )
    description: Optional[str] = Field(
        default=None, description="Updated description for the template."
    )
    resources: Optional[TemplateResourcesUpdate] = Field(
        default=None,
        description="Updated resource allocation for the template.",
    )

    @model_validator(mode="after")
    def _normalise(self) -> "ResourceTemplateUpdate":
        if self.name is not None:
            stripped = self.name.strip()
            if not stripped:
                raise ValueError("name must not be empty")
            self.name = stripped
        if self.description is not None:
            stripped = self.description.strip()
            self.description = stripped if stripped else None
        return self


class ResourceTemplateListResponse(BaseModel):
    """Response returned when listing resource templates."""

    templates: List[ResourceTemplate] = Field(
        default_factory=list,
        description="Available resource templates.",
    )


class CachedDatasetSplit(BaseModel):
    """Metadata describing a cached dataset split."""

    id: str = Field(..., description="Dataset split identifier.")
    symbol: str = Field(..., description="Symbol associated with the dataset.")
    interval: str = Field(..., description="Interval associated with the cached dataset.")
    split: str = Field(..., description="Name of the dataset split (e.g. train or validation).")
    lookback: int = Field(..., ge=1, description="Lookback window used when generating the split.")
    synthetic: bool = Field(
        False,
        description="Whether synthetic augmentation was applied when preparing the split.",
    )
    lookback_window: str = Field(
        ..., serialization_alias="lookbackWindow", description="Lookback window summary."
    )
    created_at: datetime = Field(
        ..., serialization_alias="createdAt", description="Creation timestamp."
    )
    rows: int = Field(..., description="Number of rows available in the split.")
    feature_count: int = Field(
        ..., serialization_alias="featureCount", description="Number of features in the split."
    )
    start_at: Optional[datetime] = Field(
        default=None,
        serialization_alias="startAt",
        description="Start timestamp for the cached dataset window.",
    )
    end_at: Optional[datetime] = Field(
        default=None,
        serialization_alias="endAt",
        description="End timestamp for the cached dataset window.",
    )
    features: List[str] = Field(
        default_factory=list,
        description="Features engineered for the cached dataset split.",
    )


class CachedDatasetSplitResponse(BaseModel):
    """Collection returned when listing cached dataset splits."""

    splits: List[CachedDatasetSplit] = Field(
        default_factory=list,
        description="Cached dataset splits known to the service.",
    )
    synthetic_enabled: Optional[bool] = Field(
        default=None,
        serialization_alias="syntheticEnabled",
        description="Whether synthetic augmentation is enabled by default.",
    )
    defaults: Optional["DatasetDefaults"] = Field(
        default=None,
        description="Default dataset preparation settings derived from configuration.",
    )


class DatasetDefaults(BaseModel):
    """Configuration defaults exposed alongside cached dataset splits."""

    cache_path: str = Field(
        ..., serialization_alias="cachePath", description="Base path for cached datasets."
    )
    default_symbol: str = Field(
        ..., serialization_alias="defaultSymbol", description="Default trading symbol."
    )
    default_interval: str = Field(
        ..., serialization_alias="defaultInterval", description="Default candle interval."
    )
    sequence_length: int = Field(
        ..., serialization_alias="sequenceLength", description="Default lookback length."
    )


class DatasetSplitCreateRequest(BaseModel):
    """Payload accepted when generating a cached dataset split."""

    symbol: str = Field(..., description="Symbol to source historical data from.")
    interval: str = Field(..., description="Interval associated with the cached dataset.")
    start_at: datetime = Field(
        ..., description="Start timestamp for the dataset split."
    )
    end_at: datetime = Field(
        ..., description="End timestamp for the dataset split."
    )
    split: str = Field(..., description="Target dataset split identifier (e.g. train).")


class DatasetDefinition(BaseModel):
    """Definition of a dataset selection stored in the registry."""

    id: str = Field(..., description="Dataset definition identifier.")
    symbol: str = Field(..., description="Symbol associated with the dataset.")
    interval: str = Field(..., description="Interval associated with the dataset.")
    split: str = Field(..., description="Dataset split identifier.")
    start_at: datetime = Field(
        ..., serialization_alias="startAt", validation_alias=AliasChoices("startAt", "start_at")
    )
    end_at: datetime = Field(
        ..., serialization_alias="endAt", validation_alias=AliasChoices("endAt", "end_at")
    )
    created_at: datetime = Field(
        ..., serialization_alias="createdAt", validation_alias=AliasChoices("createdAt", "created_at")
    )
    updated_at: datetime = Field(
        ..., serialization_alias="updatedAt", validation_alias=AliasChoices("updatedAt", "updated_at")
    )
    rows: Optional[int] = Field(
        default=None,
        description="Optional row count resolved when sampling data.",
    )


class DatasetDefinitionResponse(BaseModel):
    """Collection returned when listing dataset definitions."""

    datasets: List[DatasetDefinition] = Field(
        default_factory=list, description="Dataset definitions known to the service."
    )
    defaults: Optional["DatasetDefaults"] = Field(
        default=None,
        description="Default dataset preparation settings derived from configuration.",
    )


class SyntheticToggleRequest(BaseModel):
    """Request body used when toggling synthetic dataset generation."""

    enabled: bool = Field(..., description="Desired synthetic dataset toggle state.")


class FeatureStatistic(BaseModel):
    """Statistical summary for a feature column."""

    feature: str = Field(..., description="Feature identifier.")
    mean: float = Field(..., description="Mean of the feature across the split.")
    std: float = Field(..., description="Standard deviation for the feature.")
    min: float = Field(..., description="Minimum recorded value for the feature.")
    max: float = Field(..., description="Maximum recorded value for the feature.")
    missing_ratio: Optional[float] = Field(
        default=None,
        serialization_alias="missingRatio",
        description="Ratio of missing values recorded for the feature.",
    )


class FeaturePreviewResponse(BaseModel):
    """Response returned when previewing cached dataset features."""

    statistics: List[FeatureStatistic] = Field(
        default_factory=list,
        description="Feature statistics derived from the cached split.",
    )
    warnings: List[str] = Field(
        default_factory=list,
        description="Warnings generated while summarising the dataset split.",
    )
    split: Optional[str] = Field(
        default=None,
        description="Split identifier associated with the statistics response.",
    )
    symbol: Optional[str] = Field(
        default=None,
        description="Symbol associated with the cached dataset split.",
    )
    interval: Optional[str] = Field(
        default=None,
        description="Interval associated with the cached dataset split.",
    )
    lookback: Optional[int] = Field(
        default=None,
        description="Lookback window used when generating the cached dataset split.",
    )
    synthetic: Optional[bool] = Field(
        default=None,
        description="Whether synthetic augmentation was applied to the cached dataset split.",
    )


class MetricPoint(BaseModel):
    """Time series data point used for charting metrics."""

    timestamp: datetime = Field(..., description="Timestamp for the data point.")
    value: float = Field(..., description="Value recorded at the timestamp.")


class TrendSeries(BaseModel):
    """Series of metric points plotted on the dashboard."""

    label: str = Field(..., description="Series label displayed in the UI.")
    points: List[MetricPoint] = Field(
        default_factory=list,
        description="Ordered collection of points for the series.",
    )


class ArtifactSummary(BaseModel):
    """Summary describing an exported artefact."""

    name: str = Field(..., description="Display name for the artefact.")
    path: str = Field(..., description="Filesystem path or URI to the artefact.")
    size: Optional[int] = Field(
        default=None,
        description="Optional file size associated with the artefact in bytes.",
    )


class StructuredMetricsResponse(BaseModel):
    """Structured representation of observability metrics."""

    durations: List[TrendSeries] = Field(
        default_factory=list,
        description="Duration time series grouped by job type.",
    )
    failures: List[TrendSeries] = Field(
        default_factory=list,
        description="Failure counters grouped by job type.",
    )
    artifacts: List[ArtifactSummary] = Field(
        default_factory=list,
        description="Artefact catalogue derived from recent job outputs.",
    )


class DashboardJobSummary(BaseModel):
    """Compact representation of a job surfaced on the overview dashboard."""

    id: str = Field(..., description="Job identifier.")
    name: str = Field(..., description="Display name for the job.")
    status: Literal["queued", "running", "succeeded", "failed"] = Field(
        ..., description="Simplified job status used by the dashboard."
    )
    updated_at: datetime = Field(
        ..., serialization_alias="updatedAt", description="Last update timestamp for the job."
    )


class DashboardJobListResponse(BaseModel):
    """Response container when listing recent jobs for the dashboard."""

    jobs: List[DashboardJobSummary] = Field(
        default_factory=list, description="Recent jobs known to the service."
    )


class RegistryEntrySummary(BaseModel):
    """Summary entry describing a model registry record."""

    id: str = Field(..., description="Identifier of the registry entry.")
    name: str = Field(..., description="Display name for the registry entry.")
    version: str = Field(..., description="Version associated with the registry entry.")
    owner: str = Field(..., description="Owner recorded for the registry entry.")
    status: Literal["active", "retired", "beta"] = Field(
        ..., description="Lifecycle status for the registry entry."
    )


class RegistryOverviewResponse(BaseModel):
    """Response payload returned when listing registry entries for the dashboard."""

    registry: List[RegistryEntrySummary] = Field(
        default_factory=list,
        description="Registry entries summarised for the dashboard.",
    )


class ModelCapabilityTag(BaseModel):
    """Describes a capability or trait exposed by a catalogued model."""

    key: str = Field(..., description="Stable identifier for the capability tag.")
    label: str = Field(..., description="Human readable label shown in the UI.")
    description: Optional[str] = Field(
        default=None,
        description="Optional descriptive copy explaining the capability in more detail.",
    )


class ModelCompatibility(BaseModel):
    """Dataset compatibility requirements for a catalogued model."""

    timeframes: List[str] = Field(
        default_factory=list,
        description="Collection of timeframes that are compatible with the model.",
    )
    min_sequence_length: Optional[int] = Field(
        default=None,
        ge=0,
        description="Minimum number of sequential rows required by the model.",
    )
    feature_modes: List[str] = Field(
        default_factory=list,
        description="Feature modes (e.g. tabular, patch, lob) supported by the model.",
    )
    label_types: List[str] = Field(
        default_factory=list,
        description="Accepted label types for compatible datasets.",
    )
    supported_converters: List[str] = Field(
        default_factory=list,
        description="Identifiers of supported dataset converters.",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Optional compatibility notes rendered in tooltips or drawers.",
    )


class ModelLatestTraining(BaseModel):
    """Summary of the latest recorded training job for a model."""

    version: str = Field(..., description="Registry version identifier for the model.")
    job_id: Optional[str] = Field(
        default=None,
        description="Identifier of the job that produced the version.",
    )
    status: Optional[str] = Field(
        default=None, description="Lifecycle status reported for the training run."
    )
    completed_at: Optional[datetime] = Field(
        default=None, description="Timestamp describing when the training run completed."
    )
    metrics: Dict[str, float] = Field(
        default_factory=dict,
        description="Evaluation metrics captured during the latest training run.",
    )
    dataset_id: Optional[str] = Field(
        default=None, description="Identifier of the dataset used during training."
    )
    preferred_converter: Optional[str] = Field(
        default=None,
        description="Converter applied when generating the training dataset.",
    )
    notes: Optional[str] = Field(
        default=None, description="Free-form notes persisted alongside the registry entry."
    )
    artifact_path: Optional[str] = Field(
        default=None,
        description="Path pointing to persisted artifacts for the training run.",
    )


class DatasetConverter(BaseModel):
    """Metadata describing a dataset converter available to the catalog."""

    id: str = Field(..., description="Stable identifier for the dataset converter.")
    label: str = Field(..., description="Display label for the dataset converter.")
    description: Optional[str] = Field(
        default=None,
        description="Optional description rendered alongside converter metadata.",
    )
    output_granularity: Optional[str] = Field(
        default=None,
        description="Optional output granularity produced by the converter.",
    )
    supported_granularities: List[str] = Field(
        default_factory=list,
        description="Granularities supported by this converter.",
    )
    allowed_families: List[str] = Field(
        default_factory=list,
        description="Model families that can use this converter.",
    )


class CatalogModel(BaseModel):
    """Aggregated catalog entry describing a model available to operators."""

    key: str = Field(..., description="Stable key referencing the model across the platform.")
    display_name: str = Field(..., description="Display name presented in the UI.")
    family: str = Field(..., description="Family or grouping the model belongs to.")
    granularity: str = Field(
        ..., description="Primary data granularity the model expects (e.g. 1m, 1h)."
    )
    status: str = Field(
        default="production",
        description="Lifecycle status advertised for the model.",
    )
    default_converter: Optional[str] = Field(
        default=None,
        description="Identifier of the preferred dataset converter for this model.",
    )
    supported: bool = Field(
        default=True,
        description="Whether the model is currently supported for new training runs.",
    )
    documentation_url: Optional[str] = Field(
        default=None,
        description="URL linking to extended documentation for the model.",
    )
    capabilities: List[ModelCapabilityTag] = Field(
        default_factory=list,
        description="Capability tags advertised for the model.",
    )
    compatibility: ModelCompatibility = Field(
        ..., description="Compatibility requirements for candidate datasets."
    )
    latest_training: Optional[ModelLatestTraining] = Field(
        default=None,
        description="Summary of the latest training job recorded in the registry.",
    )
    registry_model_name: Optional[str] = Field(
        default=None,
        description="Registry model identifier used to resolve activation status.",
    )


class ModelCatalogResponse(BaseModel):
    """Response payload returned when listing catalogued models."""

    models: List[CatalogModel] = Field(
        default_factory=list, description="Catalog entries available to operators."
    )
    total: int = Field(
        default=0,
        ge=0,
        description="Total number of catalog entries included in the response.",
    )
    converters: List[DatasetConverter] = Field(
        default_factory=list,
        description="Dataset converters that can be paired with catalogued models.",
    )

    @model_validator(mode="after")
    def _synchronise_total(self) -> "ModelCatalogResponse":
        if self.total != len(self.models):
            self.total = len(self.models)
        return self


class StageRunStat(BaseModel):
    """Aggregate statistics for a specific training stage."""

    stage: str = Field(..., description="Stage identifier.")
    total: int = Field(..., description="Total number of recorded runs.")
    success: int = Field(..., description="Successful stage runs.")
    failed: int = Field(..., description="Failed stage runs.")
    last_run_at: Optional[datetime] = Field(
        default=None,
        serialization_alias="lastRunAt",
        description="Timestamp of the most recent stage run.",
    )


class StageResultSummary(BaseModel):
    """Summary of the latest stage result for a model."""

    stage: str = Field(..., description="Stage identifier.")
    job_id: str = Field(..., serialization_alias="jobId")
    status: str = Field(..., description="Status of the recorded stage.")
    completed_at: Optional[datetime] = Field(
        default=None,
        serialization_alias="completedAt",
        description="Completion timestamp for the stage.",
    )
    result: Optional[Dict[str, Any]] = Field(
        default=None, description="Stage result payload summary."
    )
    result_path: Optional[str] = Field(
        default=None,
        serialization_alias="resultPath",
        description="Filesystem path to the full stage result.",
    )
    log_path: Optional[str] = Field(
        default=None,
        serialization_alias="logPath",
        description="Filesystem path to the job log file.",
    )


class ModelSummaryEntry(BaseModel):
    """Summary entry used by the model ledger view."""

    model_key: str = Field(..., serialization_alias="modelKey")
    display_name: str = Field(..., serialization_alias="displayName")
    stage_run_stats: List[StageRunStat] = Field(
        default_factory=list, serialization_alias="stageRunStats"
    )
    last_stage_results: List[StageResultSummary] = Field(
        default_factory=list, serialization_alias="lastStageResults"
    )
    log_paths: List[str] = Field(default_factory=list, serialization_alias="logPaths")
    latest_training_metrics: Dict[str, float] = Field(
        default_factory=dict, serialization_alias="latestTrainingMetrics"
    )
    latest_training_version: Optional[str] = Field(
        default=None, serialization_alias="latestTrainingVersion"
    )
    active_version: Optional[str] = Field(
        default=None, serialization_alias="activeVersion"
    )


class ModelSummaryResponse(BaseModel):
    """Response payload returned when listing model summary data."""

    models: List[ModelSummaryEntry] = Field(default_factory=list)
    generated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        serialization_alias="generatedAt",
    )


class DatasetCacheEntry(BaseModel):
    """Entry describing a cached dataset file."""

    split: str = Field(..., description="Dataset split identifier.")
    file_name: str = Field(..., description="Filename of the cached split.")
    size_bytes: int = Field(..., description="Size of the file in bytes.")
    modified_at: datetime = Field(..., description="Last modification timestamp.")


class DatasetCacheListResponse(BaseModel):
    """Response wrapper for listing cached dataset files."""

    splits: List[DatasetCacheEntry] = Field(..., description="List of cached dataset files.")


class DatasetArtifactSummary(BaseModel):
    """Summary of a materialised dataset artifact."""

    name: str = Field(..., description="Filename of the artifact.")
    path: str = Field(..., description="Absolute path to the artifact.")
    size: int = Field(..., description="Size of the file in bytes.")
    modified: datetime = Field(..., description="Last modification timestamp.")
    split: str = Field(..., description="Dataset split identifier.")


class DatasetArtifactListResponse(BaseModel):
    """Response wrapper for listing materialised dataset artifacts."""

    job_id: str = Field(..., description="Identifier of the job owning the artifacts.")
    artifacts: List[DatasetArtifactSummary] = Field(..., description="List of artifacts.")


class DatasetMaterializeRequest(BaseModel):
    """Request payload for materialising a cached dataset split."""

    split: str = Field(..., description="Dataset split to materialize (e.g. train).")
