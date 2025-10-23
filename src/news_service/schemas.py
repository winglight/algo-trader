"""Pydantic schemas for the news sentiment service API."""

from __future__ import annotations

from datetime import datetime
from typing import Mapping, Optional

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
]
