"""FastAPI router exposing AI Model Ops gateway endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from ..ai_model_ops import (
    ActivateModelRequest,
    AiModelOpsOverviewResponse,
    JobAcceptedResponse,
    JobStatusResponse,
    ModelOpsServiceClient,
    ModelOpsServiceResponseError,
    ModelOpsServiceUnavailable,
    ModelVersionListResponse,
    NewsModelListResponse,
    NewsModelRegistrationRequest,
    NewsModelRegistrationResponse,
    OptimizeJobRequestPayload,
    TrainingJobRequestPayload,
)
from ..security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/ai-model-ops", tags=["ai-model-ops"])
compat_router = APIRouter(
    prefix="/api/ai-model-ops", tags=["ai-model-ops"], include_in_schema=False
)


def _get_client(request: Request) -> ModelOpsServiceClient:
    client = getattr(request.app.state, "ai_model_ops_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI Model Ops service client is not configured",
        )
    return client


def _handle_error(exc: ModelOpsServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post(
    "/train_jobs",
    response_model=JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_training_job(
    payload: TrainingJobRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobAcceptedResponse:
    client = _get_client(request)
    try:
        return await client.submit_training_job(payload)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.post(
    "/train_jobs",
    response_model=JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_training_job_compat(
    payload: TrainingJobRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobAcceptedResponse:
    return await create_training_job(payload, request, user)


@router.post(
    "/optimize_jobs",
    response_model=JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_optimize_job(
    payload: OptimizeJobRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobAcceptedResponse:
    client = _get_client(request)
    try:
        return await client.submit_optimize_job(payload)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.post(
    "/optimize_jobs",
    response_model=JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_optimize_job_compat(
    payload: OptimizeJobRequestPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobAcceptedResponse:
    return await create_optimize_job(payload, request, user)


@router.get(
    "/jobs/{job_id}",
    response_model=JobStatusResponse,
    summary="Fetch job status",
)
async def get_job_status(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobStatusResponse:
    client = _get_client(request)
    try:
        return await client.get_job(job_id)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get(
    "/jobs/{job_id}",
    response_model=JobStatusResponse,
    include_in_schema=False,
)
async def get_job_status_compat(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobStatusResponse:
    return await get_job_status(job_id, request, user)


@router.get(
    "/overview",
    response_model=AiModelOpsOverviewResponse,
    summary="Fetch AI Model Ops overview",
)
async def get_overview(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AiModelOpsOverviewResponse:
    client = _get_client(request)
    try:
        return await client.get_overview()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/models/{model_name}/versions",
    response_model=ModelVersionListResponse,
    summary="List registered model versions",
)
async def list_model_versions(
    model_name: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ModelVersionListResponse:
    client = _get_client(request)
    try:
        return await client.list_model_versions(model_name)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get(
    "/models/{model_name}/versions",
    response_model=ModelVersionListResponse,
)
async def list_model_versions_compat(
    model_name: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ModelVersionListResponse:
    return await list_model_versions(model_name, request, user)


@router.post(
    "/models/{model_name}/{version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
async def activate_model_version(
    model_name: str,
    version: str,
    payload: ActivateModelRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_client(request)
    try:
        await client.activate_model_version(model_name, version, payload)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


@compat_router.post(
    "/models/{model_name}/{version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
async def activate_model_version_compat(
    model_name: str,
    version: str,
    payload: ActivateModelRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await activate_model_version(model_name, version, payload, request, user)


@router.post(
    "/news-models/register",
    response_model=NewsModelRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register_news_model(
    payload: NewsModelRegistrationRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsModelRegistrationResponse:
    client = _get_client(request)
    try:
        return await client.register_news_model(payload)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/news-models",
    response_model=NewsModelListResponse,
    summary="List registered news models",
)
async def list_news_models(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewsModelListResponse:
    client = _get_client(request)
    try:
        return await client.list_news_models()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/news-models/{version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
async def activate_news_model(
    version: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_client(request)
    try:
        await client.activate_news_model(version)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


@compat_router.post(
    "/news-models/{version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
async def activate_news_model_compat(
    version: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await activate_news_model(version, request, user)
