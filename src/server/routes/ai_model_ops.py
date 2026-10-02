"""FastAPI router exposing AI Model Ops gateway endpoints."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Mapping, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ati_shared_sdk.common.predictive_runtime import FusionConfig, PredictiveModelState
from src.server.ai_model_ops import (
    ActivateModelRequest,
    ActivationOverview,
    AiModelOpsOverviewResponse,
    ModelCatalogResponse,
    JobAcceptedResponse,
    JobStatusResponse,
    ModelOpsServiceClient,
    ModelOpsServiceResponseError,
    ModelOpsServiceUnavailable,
    ModelVersionListResponse,
    ModelRegistryResponse,
    FusionDefaultsResponse,
    ResourceTemplateListResponse,
    FusionProviderRegistrationRequest,
    FusionProviderRegistrationResponse,
    FusionProviderListResponse,
    NewsActivationWebhookPayload,
    NewsModelListResponse,
    NewsModelRegistrationRequest,
    NewsModelRegistrationResponse,
    ExperimentProgressListResponse,
    OptimizeJobRequestPayload,
    TrainingJobRequestPayload,
    DatasetCacheListResponse,
    DatasetArtifactListResponse,
    DatasetMaterializeRequest,
    DatasetSplitListResponse,
    DatasetSplitFeatureResponse,
    DatasetArtifactSummary,
)
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from src.server.ai_model_ops_store import JobEventStore, JobEvent
from src.server.predictive_inference import PredictiveInferenceEngine

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/ai-model-ops", tags=["ai-model-ops"])
compat_router = APIRouter(
    prefix="/api/ai-model-ops", tags=["ai-model-ops"], include_in_schema=False
)


class JobEventEntry(BaseModel):
    """Representation of a persisted job event."""

    sequence: int
    channel: str
    event_type: str
    status: str | None = None
    stage: str | None = None
    job_type: str | None = None
    payload: dict[str, Any]
    created_at: datetime


class JobTimelineResponse(BaseModel):
    """Paginated timeline response for job events."""

    job_id: str
    events: Sequence[JobEventEntry] = Field(default_factory=tuple)
    total: int = 0
    next_offset: int | None = None


class SyntheticDatasetToggleRequest(BaseModel):
    """Request payload for toggling synthetic dataset generation."""

    enabled: bool


class PredictiveInferenceRequest(BaseModel):
    """Request payload for local predictive model inference."""

    records: Sequence[Mapping[str, Any]] | None = None
    record: Mapping[str, Any] | None = None
    return_rate: float | None = None
    model_version: str | None = None
    symbol: str | None = None
    timeframe: str | None = None


class PredictiveInferenceResponse(BaseModel):
    """Response payload returned after running predictive inference."""

    model_version: str
    probabilities: Sequence[float] = Field(default_factory=tuple)
    posterior_mean: float = 0.0
    posterior_std: float = 1.0
    policy_score: float = 0.0
    summary: Mapping[str, float] = Field(default_factory=dict)
    metadata: Mapping[str, Any] | None = None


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


_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _get_event_store(request: Request) -> JobEventStore:
    store = getattr(request.app.state, "ai_model_ops_event_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI Model Ops event history is not configured",
        )
    return store


def _get_inference_engine(request: Request) -> PredictiveInferenceEngine:
    engine = getattr(request.app.state, "predictive_inference_engine", None)
    if engine is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Predictive inference engine is not available on this server instance.",
        )
    return engine


def _normalize_job_event(event: JobEvent) -> JobEventEntry:
    payload = dict(event.payload)
    status_value = payload.get("status")
    if status_value is not None:
        status_value = str(status_value)
    stage_value = payload.get("stage")
    if stage_value is not None:
        stage_value = str(stage_value)
    job_type_value = payload.get("job_type")
    if job_type_value is not None:
        job_type_value = str(job_type_value)
    return JobEventEntry(
        sequence=event.sequence,
        channel=event.channel,
        event_type=event.event_type,
        status=status_value,
        stage=stage_value,
        job_type=job_type_value,
        payload=payload,
        created_at=event.created_at,
    )


def _validate_job_id(job_id: str) -> str:
    normalized = job_id.strip()
    if not normalized or not _JOB_ID_PATTERN.fullmatch(normalized):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job identifier"
        )
    return normalized


@router.get("/model_catalog", response_model=ModelCatalogResponse)
async def proxy_model_catalog(
    request: Request,
    supported: bool | None = Query(
        default=None,
        description="When true only supported models are returned.",
    ),
) -> ModelCatalogResponse:
    """Proxy listing of catalogued models to the AI Model Ops service."""

    client = _get_client(request)
    try:
        response = await client.list_model_catalog(supported=supported)
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    return response


# Compatibility alias for older frontend paths
@compat_router.get("/model_catalog", response_model=ModelCatalogResponse)
async def compat_proxy_model_catalog(
    request: Request,
    supported: bool | None = Query(default=None),
) -> ModelCatalogResponse:
    return await proxy_model_catalog(request, supported)


@router.post("/telemetry/events", status_code=status.HTTP_202_ACCEPTED)
async def capture_telemetry_event(request: Request) -> Response:
    """Accept telemetry events from clients. No-op to avoid 404s."""

    try:
        _ = await request.json()
    except Exception:
        pass
    return Response(status_code=status.HTTP_202_ACCEPTED)


@compat_router.post("/telemetry/events", status_code=status.HTTP_202_ACCEPTED)
async def compat_capture_telemetry_event(request: Request) -> Response:
    return await capture_telemetry_event(request)


@router.post(
    "/infer",
    response_model=PredictiveInferenceResponse,
    summary="Run predictive model inference",
)
async def infer_predictive_model(
    payload: PredictiveInferenceRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PredictiveInferenceResponse:
    client = _get_client(request)
    engine = _get_inference_engine(request)

    model_version = payload.model_version
    try:
        overview = await client.get_overview()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    if model_version is None and overview.active_model is not None:
        model_version = overview.active_model.version
    model_name = overview.model_name or "trend_probability"

    if not model_version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active predictive model is configured",
        )

    try:
        versions = await client.list_model_versions(model_name)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    artifact_path: str | None = None
    metadata: Mapping[str, Any] | None = None
    for entry in versions.versions:
        if entry.version != model_version:
            continue
        metadata = entry.metadata or {}
        for key in ("artifact_path", "artifact_uri", "artifact", "source"):
            candidate = metadata.get(key) if isinstance(metadata, Mapping) else None
            if isinstance(candidate, str) and candidate.strip():
                artifact_path = candidate.strip()
                break
        break

    if not artifact_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Predictive model artifact path is missing",
        )

    records: list[Mapping[str, Any]] = []
    if payload.records:
        records = [dict(entry) for entry in payload.records]
    elif payload.record:
        records = [dict(payload.record)]
    elif payload.return_rate is not None:
        records = [{"return_rate": payload.return_rate}]

    if not records:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Inference request must include records or return_rate",
        )

    try:
        result = await engine.infer(
            model_version=str(model_version),
            artifact_path=artifact_path,
            records=records,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Predictive inference failed",
        ) from exc

    repository = getattr(request.app.state, "predictive_model_repository", None)
    if repository is not None:
        existing = repository.get(str(model_version))
        fusion_config = existing.fusion_config if existing is not None else FusionConfig()
        state = PredictiveModelState(
            version=str(model_version),
            posterior_mean=result.posterior_mean,
            posterior_std=result.posterior_std,
            policy_score=result.policy_score,
            fusion_config=fusion_config,
            metrics={
                **(existing.metrics if existing is not None else {}),
                **dict(result.summary),
            },
        )
        repository.upsert(state)

    return PredictiveInferenceResponse(
        model_version=str(model_version),
        probabilities=tuple(result.probabilities),
        posterior_mean=result.posterior_mean,
        posterior_std=result.posterior_std,
        policy_score=result.policy_score,
        summary=dict(result.summary),
        metadata=metadata or result.metadata,
    )


@compat_router.post(
    "/infer",
    response_model=PredictiveInferenceResponse,
    include_in_schema=False,
)
async def infer_predictive_model_compat(
    payload: PredictiveInferenceRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PredictiveInferenceResponse:
    return await infer_predictive_model(payload, request, user)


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


@router.get("/jobs", summary="List jobs")
async def list_jobs(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    client = _get_client(request)
    try:
        return await client.list_jobs()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get("/jobs", include_in_schema=False)
async def list_jobs_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    return await list_jobs(request, user)


@router.get(
    "/experiments/progress",
    response_model=ExperimentProgressListResponse,
    summary="List experiment progress",
)
async def list_experiment_progress(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ExperimentProgressListResponse:
    client = _get_client(request)
    try:
        return await client.list_experiment_progress()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get(
    "/experiments/progress",
    response_model=ExperimentProgressListResponse,
    include_in_schema=False,
)
async def list_experiment_progress_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ExperimentProgressListResponse:
    return await list_experiment_progress(request, user)


@router.get(
    "/experiments/events",
    summary="Stream experiment events",
    response_class=StreamingResponse,
)
async def stream_experiment_events(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    client = _get_client(request)
    try:
        stream = await client.stream_experiment_events()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc

    return StreamingResponse(stream, media_type="text/event-stream")


@compat_router.get(
    "/experiments/events",
    include_in_schema=False,
    response_class=StreamingResponse,
)
async def stream_experiment_events_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    return await stream_experiment_events(request, user)

@router.get(
    "/training/events",
    summary="Stream training telemetry events",
    response_class=StreamingResponse,
)
async def stream_training_events(
    request: Request,
    model_key: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    client = _get_client(request)
    try:
        stream = await client.stream_training_events(model_key)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return StreamingResponse(stream, media_type="text/event-stream")


@compat_router.get(
    "/training/events",
    include_in_schema=False,
    response_class=StreamingResponse,
)
async def stream_training_events_compat(
    request: Request,
    model_key: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    return await stream_training_events(request, model_key, user)

@router.get(
    "/training/monitor",
    summary="Fetch training monitor snapshot",
)
async def get_training_monitor(
    request: Request,
    model_key: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    client = _get_client(request)
    try:
        return await client.get_training_monitor(model_key)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get(
    "/training/monitor",
    include_in_schema=False,
)
async def get_training_monitor_compat(
    request: Request,
    model_key: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    return await get_training_monitor(request, model_key, user)


@router.get(
    "/models",
    response_model=ModelRegistryResponse,
    summary="List registered models",
)
async def list_models(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ModelRegistryResponse:
    client = _get_client(request)
    try:
        return await client.list_models()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/models/current",
    response_model=Sequence[ActivationOverview],
    summary="Fetch current active model",
)
async def get_current_model(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    response: Response = Response(status_code=status.HTTP_200_OK),
) -> Sequence[ActivationOverview]:
    client = _get_client(request)
    try:
        overview = await client.get_overview()
        if overview.active_model is None:
            # Provide a clear hint to frontend while keeping empty-list payload
            # HTTP headers must be ASCII; use an ASCII-safe message to avoid UnicodeEncodeError
            response.headers["X-Error-Message"] = "No active model"
            return []
        return [overview.active_model]
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get(
    "/models",
    response_model=ModelRegistryResponse,
    include_in_schema=False,
)
async def list_models_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ModelRegistryResponse:
    return await list_models(request, user)


@compat_router.get(
    "/models/current",
    response_model=Sequence[ActivationOverview],
    include_in_schema=False,
)
async def get_current_model_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Sequence[ActivationOverview]:
    # Reuse primary handler to ensure identical behavior and headers
    return await get_current_model(request, user)


@router.get("/registry", summary="Fetch registry overview")
async def get_registry(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    client = _get_client(request)
    try:
        return await client.list_registry()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get("/registry", include_in_schema=False)
async def get_registry_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    return await get_registry(request, user)


@router.get(
    "/fusion/defaults",
    response_model=FusionDefaultsResponse,
    summary="Fetch fusion defaults",
)
async def get_fusion_defaults(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> FusionDefaultsResponse:
    client = _get_client(request)
    try:
        return await client.get_fusion_defaults()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get("/fusion/defaults", include_in_schema=False)
async def get_fusion_defaults_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> FusionDefaultsResponse:
    return await get_fusion_defaults(request, user)


@router.get(
    "/resources/templates",
    response_model=ResourceTemplateListResponse,
    summary="List available resource templates",
)
async def list_resource_templates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ResourceTemplateListResponse:
    client = _get_client(request)
    try:
        return await client.list_resource_templates()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@compat_router.get("/resources/templates", include_in_schema=False)
async def list_resource_templates_compat(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ResourceTemplateListResponse:
    return await list_resource_templates(request, user)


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


@router.get(
    "/jobs/{job_id}/events",
    response_model=JobTimelineResponse,
    summary="List job event history",
)
async def list_job_events(
    job_id: str,
    request: Request,
    offset: int = Query(0, ge=0, description="Pagination offset"),
    limit: int = Query(50, ge=1, le=200, description="Maximum number of events to return"),
    event_type: str | None = Query(
        None,
        description="Optional event type filter (progress/result)",
        pattern="^(progress|result)$",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobTimelineResponse:
    normalized_id = _validate_job_id(job_id)
    store = _get_event_store(request)
    events = store.list_events(normalized_id, offset=offset, limit=limit, event_type=event_type)
    total = store.count_events(normalized_id, event_type=event_type)
    normalized_events = tuple(_normalize_job_event(event) for event in events)
    next_offset = offset + len(normalized_events)
    if next_offset >= total:
        next_offset = None
    return JobTimelineResponse(
        job_id=normalized_id,
        events=normalized_events,
        total=total,
        next_offset=next_offset,
    )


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


@compat_router.get(
    "/jobs/{job_id}/events",
    response_model=JobTimelineResponse,
    include_in_schema=False,
)
async def list_job_events_compat(
    job_id: str,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    event_type: str | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> JobTimelineResponse:
    return await list_job_events(job_id, request, offset, limit, event_type, user)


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


@router.get(
    "/datasets/cache",
    response_model=DatasetCacheListResponse,
    summary="List cached dataset splits",
)
async def list_cached_datasets(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> DatasetCacheListResponse:
    client = _get_client(request)
    try:
        return await client.list_cached_datasets()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/datasets/synthetic",
    response_model=bool,
    summary="Enable or disable synthetic dataset generation",
)
async def toggle_synthetic_dataset(
    payload: SyntheticDatasetToggleRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> bool:
    client = _get_client(request)
    try:
        return await client.toggle_synthetic_dataset(payload.enabled)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/datasets/splits",
    response_model=DatasetSplitListResponse,
    summary="List prepared dataset splits from cache",
)
async def list_dataset_splits(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> DatasetSplitListResponse:
    client = _get_client(request)
    try:
        return await client.list_dataset_splits()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/datasets/cache/{split}",
    response_class=StreamingResponse,
    summary="Download a cached dataset split",
)
async def download_cached_dataset(
    split: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    client = _get_client(request)
    try:
        stream = await client.download_cached_dataset(split)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return StreamingResponse(stream, media_type="application/octet-stream")


@router.get(
    "/datasets/splits/{split}/features",
    response_model=DatasetSplitFeatureResponse,
    summary="Return summary statistics for a cached dataset split",
)
async def get_dataset_split_features(
    split: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> DatasetSplitFeatureResponse:
    client = _get_client(request)
    try:
        return await client.get_dataset_split_features(split)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.delete(
    "/datasets/cache/{split}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a cached dataset split",
)
async def delete_cached_dataset(
    split: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_client(request)
    try:
        await client.delete_cached_dataset(split)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/datasets/{job_id}",
    response_model=DatasetArtifactListResponse,
    summary="List materialised datasets for a job",
)
async def list_job_datasets(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> DatasetArtifactListResponse:
    client = _get_client(request)
    try:
        return await client.list_job_datasets(job_id)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/datasets/{job_id}/{split}",
    response_class=StreamingResponse,
    summary="Download a materialised dataset split",
)
async def download_job_dataset(
    job_id: str,
    split: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    client = _get_client(request)
    try:
        stream = await client.download_job_dataset(job_id, split)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return StreamingResponse(stream, media_type="application/json")


@router.delete(
    "/datasets/{job_id}/{split}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a materialised dataset split",
)
async def delete_job_dataset(
    job_id: str,
    split: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_client(request)
    try:
        await client.delete_job_dataset(job_id, split)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/datasets/{job_id}/materialize",
    response_model=DatasetArtifactSummary,
    status_code=status.HTTP_201_CREATED,
    summary="Materialise a cached dataset split for a job",
)
async def materialize_dataset(
    job_id: str,
    payload: DatasetMaterializeRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> DatasetArtifactSummary:
    client = _get_client(request)
    try:
        return await client.materialize_dataset(job_id, payload.split)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc





@router.post(
    "/fusion-providers/register",
    response_model=FusionProviderRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a fusion provider configuration",
)
async def register_fusion_provider_endpoint(
    payload: FusionProviderRegistrationRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> FusionProviderRegistrationResponse:
    client = _get_client(request)
    try:
        return await client.register_fusion_provider(payload)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.get(
    "/fusion-providers",
    response_model=FusionProviderListResponse,
    summary="List fusion provider configurations",
)
async def list_fusion_providers_endpoint(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> FusionProviderListResponse:
    client = _get_client(request)
    try:
        return await client.list_fusion_providers()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc


@router.post(
    "/fusion-providers/{provider_id}/activate",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Activate a fusion provider configuration",
)
async def activate_fusion_provider_endpoint(
    provider_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_client(request)
    try:
        await client.activate_fusion_provider(provider_id)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.post(
    "/news-models/activation-webhook",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Forward news activation webhook payloads",
)
async def forward_news_activation_webhook(
    payload: NewsActivationWebhookPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_client(request)
    try:
        await client.send_news_activation_webhook(payload)
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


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
