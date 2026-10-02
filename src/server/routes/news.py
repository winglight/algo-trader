"""FastAPI router exposing news service gateway endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.server.news import (
    ModelMetadata,
    NewsLlmConfigResponse,
    NewsLlmConfigUpdateRequest,
    NewsLlmLogsResponse,
    NewsLlmPromptTestRequest,
    NewsLlmPromptTestResult,
    NewsLlmRuntimeSnapshot,
    NewsLlmSignalsResponse,
    NewsJobListPayload,
    NewsJobStartRequestPayload,
    NewsJobStatusPayload,
    NewsOverviewResponse,
    NewsQueryParams,
    NewsQueryResponse,
    NewsSourceTestRequestPayload,
    NewsSourceTestResponsePayload,
    NewsSourcesResponsePayload,
    NewsSourcesUpdateRequestPayload,
    NewsServiceClient,
    NewsServiceResponseError,
    NewsServiceUnavailable,
    PredictionRequestPayload,
    PredictionResponsePayload,
    RecentSignalsResponse,
    TrainJobAcceptedResponse,
    TrainNewsModelRequest,
)
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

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


@router.get(
    "/news/sources",
    response_model=NewsSourcesResponsePayload,
    summary="List managed news sources",
)
async def list_sources(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsSourcesResponsePayload:
    client = _get_client(request)
    try:
        return await client.list_sources()
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.put(
    "/news/sources",
    response_model=NewsSourcesResponsePayload,
    summary="Update managed news sources",
)
async def update_sources(
    payload: NewsSourcesUpdateRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsSourcesResponsePayload:
    client = _get_client(request)
    try:
        return await client.update_sources(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news/sources/test",
    response_model=NewsSourceTestResponsePayload,
    summary="Run news source diagnostic test",
)
async def test_source(
    payload: NewsSourceTestRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsSourceTestResponsePayload:
    client = _get_client(request)
    try:
        return await client.test_source(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news/jobs/refresh",
    response_model=NewsJobStatusPayload,
    summary="Start asynchronous news refresh job",
)
async def start_refresh_job(
    payload: NewsJobStartRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsJobStatusPayload:
    client = _get_client(request)
    try:
        return await client.start_refresh_job(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news/jobs/sentiment",
    response_model=NewsJobStatusPayload,
    summary="Start asynchronous news sentiment scoring job",
)
async def start_sentiment_job(
    payload: NewsJobStartRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsJobStatusPayload:
    client = _get_client(request)
    try:
        return await client.start_sentiment_job(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news/jobs",
    response_model=NewsJobListPayload,
    summary="List recent asynchronous news jobs",
)
async def list_jobs(
    request: Request,
    limit: int = Query(20, ge=1, le=50),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsJobListPayload:
    client = _get_client(request)
    try:
        return await client.list_jobs(limit=limit)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news/jobs/{job_id}",
    response_model=NewsJobStatusPayload,
    summary="Get a specific asynchronous news job",
)
async def get_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsJobStatusPayload:
    client = _get_client(request)
    try:
        return await client.get_job(job_id)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news-llm/config",
    response_model=NewsLlmConfigResponse,
    summary="Fetch news LLM configuration",
)
async def get_news_llm_config(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsLlmConfigResponse:
    client = _get_client(request)
    try:
        return await client.get_news_llm_config()
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.put(
    "/news-llm/config",
    response_model=NewsLlmConfigResponse,
    summary="Update news LLM configuration",
)
async def update_news_llm_config(
    payload: NewsLlmConfigUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsLlmConfigResponse:
    client = _get_client(request)
    try:
        return await client.update_news_llm_config(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news-llm/prompts/test",
    response_model=NewsLlmPromptTestResult,
    summary="Test news LLM prompt template",
)
async def test_news_llm_prompt(
    payload: NewsLlmPromptTestRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsLlmPromptTestResult:
    client = _get_client(request)
    try:
        return await client.test_news_llm_prompt(payload)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news-llm/runtime-snapshot",
    response_model=NewsLlmRuntimeSnapshot,
    summary="Fetch runtime market and position snapshots for news LLM",
)
async def get_news_llm_runtime_snapshot(
    request: Request,
    symbol: str | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsLlmRuntimeSnapshot:
    client = _get_client(request)
    try:
        return await client.get_news_llm_runtime_snapshot(symbol=symbol)
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news-llm/signals",
    response_model=NewsLlmSignalsResponse,
    summary="List news LLM trading signals",
)
async def list_news_llm_signals(
    request: Request,
    status: str | None = Query(None),
    execution_status: str | None = Query(None, alias="execution_status"),
    symbol: str | None = Query(None),
    page: int | None = Query(None, ge=1),
    page_size: int | None = Query(None, ge=1, le=200, alias="page_size"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsLlmSignalsResponse:
    client = _get_client(request)
    try:
        return await client.list_news_llm_signals(
            status=status,
            execution_status=execution_status,
            symbol=symbol,
            page=page,
            page_size=page_size,
        )
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/llm/logs",
    response_model=NewsLlmLogsResponse,
    summary="List news LLM invocation logs",
)
async def list_news_llm_logs(
    request: Request,
    status: str | None = Query(None),
    start: str | None = Query(None),
    end: str | None = Query(None),
    page: int | None = Query(None, ge=1),
    page_size: int | None = Query(None, ge=1, le=200, alias="page_size"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsLlmLogsResponse:
    client = _get_client(request)
    try:
        return await client.list_news_llm_logs(
            status=status,
            start=start,
            end=end,
            page=page,
            page_size=page_size,
        )
    except NewsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except NewsServiceResponseError as exc:
        raise _handle_error(exc) from exc
