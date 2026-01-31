"""FastAPI router exposing news service gateway endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.server.news import (
    ModelMetadata,
    NewsOverviewResponse,
    NewsQueryParams,
    NewsQueryResponse,
    NewsServiceClient,
    NewsServiceResponseError,
    NewsServiceUnavailable,
    PredictionRequestPayload,
    PredictionResponsePayload,
    RecentSignalsResponse,
    TrainJobAcceptedResponse,
    TrainNewsModelRequest,
)
from src.server.security import AuthenticatedUser, get_current_user

__all__ = ["router"]

router = APIRouter(prefix="/news-service", tags=["news-service"])


def _get_client(request: Request) -> NewsServiceClient:
    client = getattr(request.app.state, "news_service_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="News service client is not configured",
        )
    return client


def _handle_error(exc: NewsServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get(
    "/news",
    response_model=NewsQueryResponse,
    summary="List recent news articles",
)
async def list_news(
    request: Request,
    symbol: str | None = Query(
        None,
        description="Optional symbol filter",
    ),
    limit: int | None = Query(
        None,
        ge=1,
        le=500,
        description="Maximum number of articles to return",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsQueryResponse:
    client = _get_client(request)
    params = NewsQueryParams(symbol=symbol, limit=limit)
    try:
        return await client.list_news(params)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news/signals",
    response_model=RecentSignalsResponse,
    summary="List recent sentiment signals",
)
async def list_recent_signals(
    request: Request,
    limit: int | None = Query(
        None,
        ge=1,
        le=500,
        description="Maximum number of signals to return",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> RecentSignalsResponse:
    client = _get_client(request)
    try:
        return await client.list_recent_signals(limit=limit)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news/train_jobs",
    response_model=TrainJobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit news model training job",
)
async def submit_training_job(
    payload: TrainNewsModelRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> TrainJobAcceptedResponse:
    client = _get_client(request)
    try:
        return await client.submit_training_job(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news/predict",
    response_model=PredictionResponsePayload,
    summary="Run sentiment predictions",
)
async def predict_sentiment(
    payload: PredictionRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PredictionResponsePayload:
    client = _get_client(request)
    try:
        return await client.predict(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news/models/{version}",
    response_model=ModelMetadata,
    summary="Fetch news model metadata",
)
async def get_model_metadata(
    version: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ModelMetadata:
    client = _get_client(request)
    try:
        return await client.get_model_metadata(version)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news/models/{version}/activate",
    response_model=ModelMetadata,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Activate news model version",
)
async def activate_model_version(
    version: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ModelMetadata:
    client = _get_client(request)
    try:
        return await client.activate_model(version)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news/overview",
    response_model=NewsOverviewResponse,
    summary="Fetch aggregated news overview",
)
async def get_overview(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsOverviewResponse:
    client = _get_client(request)
    try:
        return await client.get_overview()
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc
