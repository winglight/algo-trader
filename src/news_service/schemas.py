"""Pydantic schemas for the news sentiment service API."""

from __future__ import annotations

from datetime import datetime
from typing import List, Mapping, Optional

from pydantic import BaseModel, Field


class NewsQuery(BaseModel):
    """Query parameters accepted by the news listing endpoint."""

    symbol: Optional[str] = Field(default=None, description="Optional trading symbol filter")
    limit: int = Field(default=20, ge=1, le=100, description="Maximum number of items to return")


class NewsItem(BaseModel):
    """Representation of a stored news article."""

    id: str
    source: str
    title: str
    summary: str
    symbols: list[str]
    sentiment: float
    published_at: datetime


class NewsQueryResponse(BaseModel):
    """Response payload returned when listing stored news."""

    items: list[NewsItem]
    total: int


class TrainJobRequest(BaseModel):
    """Request body used to submit a sentiment model training job."""

    dataset: str = Field(default="baseline", description="Dataset identifier to train against")
    notes: Optional[str] = Field(default=None, description="Optional notes for the training run")
    hyperparameters: Mapping[str, object] | None = Field(
        default=None,
        description="Optional hyper-parameter overrides for the training run",
    )


class TrainJobResponse(BaseModel):
    """Response returned after a training job is accepted."""

    status: str = Field(default="accepted")
    job_id: str


class ModelMetadata(BaseModel):
    """Metadata describing a stored sentiment model version."""

    version: str
    registered_at: datetime
    description: Optional[str] = None
    metrics: Mapping[str, float] = Field(default_factory=dict)


class PredictionItemPayload(BaseModel):
    """Individual prediction request item."""

    id: str
    text: str
    symbols: list[str] = Field(default_factory=list)
    published_at: Optional[datetime] = None


class PredictionRequest(BaseModel):
    """Request payload for running sentiment predictions."""

    items: list[PredictionItemPayload] = Field(default_factory=list)
    model_version: Optional[str] = Field(default=None, description="Optional override for the model version")
    publish: bool = Field(default=True, description="Whether to publish signals to the event channel")


class SentimentSignalPayload(BaseModel):
    """Payload returned when exposing sentiment signals."""

    id: str
    text: str
    probability: float
    rating: int
    symbols: list[str]
    model_version: str
    created_at: datetime
    published_at: Optional[datetime] = None


class PredictionResponse(BaseModel):
    """Response returned after running predictions."""

    model_version: str
    signals: list[SentimentSignalPayload]


class RecentSignalsResponse(BaseModel):
    """Response returning recent cached sentiment signals."""

    signals: list[SentimentSignalPayload]


class SymbolHeatEntry(BaseModel):
    """Aggregated news volume and sentiment for a symbol."""

    symbol: str
    articles: int = Field(ge=0)
    avg_sentiment: float


class NewsHeadlineSummary(BaseModel):
    """Summary describing a notable news headline."""

    id: str
    title: str
    sentiment: float
    published_at: datetime
    source: str
    symbols: list[str] = Field(default_factory=list)


class SentimentSignalSummary(BaseModel):
    """Lightweight summary of a published sentiment signal."""

    id: str
    probability: float
    rating: int
    symbols: list[str] = Field(default_factory=list)
    model_version: str
    created_at: datetime


class NewsOverviewResponse(BaseModel):
    """Aggregated overview returned for the dashboard."""

    active_model: Optional[ModelMetadata] = None
    symbol_heat: List[SymbolHeatEntry] = Field(default_factory=list)
    top_headlines: List[NewsHeadlineSummary] = Field(default_factory=list)
    recent_signals: List[SentimentSignalSummary] = Field(default_factory=list)
    pending_training_jobs: int = Field(
        0, ge=0, description="Number of queued training jobs awaiting execution."
    )


__all__ = [
    "NewsQuery",
    "NewsItem",
    "NewsQueryResponse",
    "TrainJobRequest",
    "TrainJobResponse",
    "ModelMetadata",
    "PredictionItemPayload",
    "PredictionRequest",
    "PredictionResponse",
    "RecentSignalsResponse",
    "SentimentSignalPayload",
    "SymbolHeatEntry",
    "NewsHeadlineSummary",
    "SentimentSignalSummary",
    "NewsOverviewResponse",
]
