"""Inference API routes for the news sentiment service."""

from __future__ import annotations

from typing import Iterable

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


__all__ = ["router"]
