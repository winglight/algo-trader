"""Pydantic schemas for the AI Model Ops API."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, Field, model_validator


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
