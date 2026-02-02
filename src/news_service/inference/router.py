"""Inference API routes for the news sentiment service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Iterable, Optional

from fastapi import APIRouter, HTTPException, Query, status

from src.news_service.dependencies import (
    PredictionCacheDependency,
    PredictorDependency,
    RepositoryDependency,
    SignalPublisherDependency,
    SettingsDependency,
)
from src.news_service.schemas import (
    ModelMetadata,
    PredictionItemPayload,
    PredictionRequest,
    PredictionResponse,
    RecentSignalsResponse,
    SignalExportItem,
    SignalExportResponse,
    SentimentSignalPayload,
)
from .cache import PredictionCache
from .predictor import PredictionItem, SentimentPredictor


router = APIRouter()


def _to_items(payloads: Iterable[PredictionItemPayload]) -> list[PredictionItem]:
    items: list[PredictionItem] = []
    for payload in payloads:
        items.append(
            PredictionItem(
                id=payload.id,
                text=payload.text,
                symbols=payload.symbols,
                published_at=payload.published_at,
            )
        )
    return items


@router.post("/news/predict", response_model=PredictionResponse)
def predict_sentiment(
    request: PredictionRequest,
    repository=RepositoryDependency,
    predictor: SentimentPredictor = PredictorDependency,
    cache: PredictionCache = PredictionCacheDependency,
    publisher=SignalPublisherDependency,
) -> PredictionResponse:
    """Run batch sentiment inference and publish the resulting signals."""

    if request.model_version:
        active_model = repository.get_model(request.model_version)
        if active_model is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model version not found")
    else:
        active_model = repository.get_active_model()

    version = active_model.version
    predictor.warm(version)
    signals = predictor.predict(_to_items(request.items), version=version)

    cache.extend(signals)
    if request.publish:
        for signal in signals:
            publisher.publish_prediction(signal.model_dump())

    payload = [
        SentimentSignalPayload.model_validate(signal.model_dump()) for signal in signals
    ]
    return PredictionResponse(model_version=version, signals=payload)


@router.get("/news/signals", response_model=RecentSignalsResponse)
def list_recent_signals(
    cache: PredictionCache = PredictionCacheDependency,
    settings=SettingsDependency,
    limit: int = Query(None, ge=1, le=500),
) -> RecentSignalsResponse:
    """Return recent cached signals for display on dashboards."""

    if limit is None:
        limit = settings.inference.default_limit
    signals = [
        SentimentSignalPayload.model_validate(signal.model_dump())
        for signal in cache.recent(limit)
    ]
    return RecentSignalsResponse(signals=signals)


@router.get("/news/signals/export", response_model=SignalExportResponse)
def export_signals(
    start_at: datetime = Query(..., description="Start timestamp for the export window."),
    end_at: datetime = Query(..., description="End timestamp for the export window."),
    model_version: Optional[str] = Query(
        None, description="Optional model version filter for exported signals."
    ),
    cache: PredictionCache = PredictionCacheDependency,
) -> SignalExportResponse:
    """Export cached signals within the specified time window."""

    window_start = _normalize_datetime(start_at)
    window_end = _normalize_datetime(end_at)
    if window_end <= window_start:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="end_at must be after start_at")

    signals = cache.windowed(window_start, window_end)
    exported: list[SignalExportItem] = []
    for signal in signals:
        if model_version and signal.model_version != model_version:
            continue
        signal_time = signal.published_at or signal.created_at
        timestamp = int(_normalize_datetime(signal_time).timestamp())
        sentiment = (float(signal.probability) - 0.5) * 2.0
        confidence = abs(sentiment)
        exported.append(
            SignalExportItem(
                timestamp=timestamp,
                sentiment=sentiment,
                confidence=confidence,
                tag=f"rating:{signal.rating}",
                model_version=signal.model_version,
                probability=signal.probability,
                rating=signal.rating,
                symbols=list(signal.symbols),
                created_at=signal.created_at,
                published_at=signal.published_at,
            )
        )
    exported.sort(key=lambda item: item.timestamp)

    return SignalExportResponse(
        start_at=window_start,
        end_at=window_end,
        model_version=model_version,
        signals=exported,
    )


@router.post("/news/models/{version}/activate", response_model=ModelMetadata)
def activate_model_version(
    version: str,
    repository=RepositoryDependency,
    publisher=SignalPublisherDependency,
    cache: PredictionCache = PredictionCacheDependency,
) -> ModelMetadata:
    """Activate a stored model version and notify subscribers."""

    model = repository.get_model(version)
    if model is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model version not found")

    repository.activate_model(version)
    cache.clear()
    publisher.publish_activation(version)
    return ModelMetadata.model_validate(model.model_dump())


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


__all__ = ["router"]
