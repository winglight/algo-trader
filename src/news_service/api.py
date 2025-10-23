"""FastAPI router for the news sentiment service."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from .config import load_settings
from .dependencies import (
    RepositoryDependency,
    SignalPublisherDependency,
)
from .inference.router import router as inference_router
from .schemas import (
    ModelMetadata,
    NewsItem,
    NewsQuery,
    NewsQueryResponse,
    TrainJobRequest,
    TrainJobResponse,
)

_SETTINGS = load_settings()
router = APIRouter(prefix=_SETTINGS.api_prefix, tags=["News Service"])
router.include_router(inference_router)


@router.get("/news", response_model=NewsQueryResponse)
def list_news(
    query: NewsQuery = Depends(),
    repository=RepositoryDependency,
) -> NewsQueryResponse:
    """Return recently ingested news items."""

    items = repository.list_news(symbol=query.symbol, limit=query.limit)
    payload = [NewsItem.model_validate(item.model_dump()) for item in items]
    return NewsQueryResponse(items=payload, total=len(payload))


@router.post(
    "/news/train_jobs",
    response_model=TrainJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def submit_training_job(
    request: TrainJobRequest,
    repository=RepositoryDependency,
    publisher=SignalPublisherDependency,
) -> TrainJobResponse:
    """Accept a request to train a new sentiment model version."""

    job_id = repository.create_training_job(request.model_dump())
    publisher.publish_training_submission(job_id, request.dataset)
    return TrainJobResponse(job_id=job_id)


@router.get("/news/models/{version}", response_model=ModelMetadata)
def get_model_version(version: str, repository=RepositoryDependency) -> ModelMetadata:
    """Return metadata describing the requested model version."""

    model = repository.get_model(version)
    if model is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model version not found")
    return ModelMetadata.model_validate(model.model_dump())


__all__ = ["router"]
