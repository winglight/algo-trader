"""FastAPI router exposing AI Model Ops gateway endpoints."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..ai_model_ops import (
    ActivateModelRequest,
    AiModelOpsOverviewResponse,
    JobAcceptedResponse,
    JobStatusResponse,
    ModelOpsServiceClient,
    ModelOpsServiceResponseError,
    ModelOpsServiceUnavailable,
    ModelVersionListResponse,
    ModelRegistryResponse,
    FusionProviderRegistrationRequest,
    FusionProviderRegistrationResponse,
    FusionProviderListResponse,
    NewsActivationWebhookPayload,
    NewsModelListResponse,
    NewsModelRegistrationRequest,
    NewsModelRegistrationResponse,
    OptimizeJobRequestPayload,
    TrainingJobRequestPayload,
)
from ..security import AuthenticatedUser, get_current_user
from ..ai_model_ops_store import JobEventStore, JobEvent

from ...ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit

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


class DatasetArtifactSummary(BaseModel):
    """Metadata describing a materialised dataset artifact."""

    split: DatasetSplit
    file_name: str = Field(alias="file_name")
    size_bytes: int = Field(alias="size_bytes")
    modified_at: datetime = Field(alias="modified_at")


class DatasetArtifactListResponse(BaseModel):
    """Response returned when listing dataset artifacts for a job."""

    job_id: str
    artifacts: Sequence[DatasetArtifactSummary] = Field(default_factory=tuple)


class DatasetCacheEntry(BaseModel):
    """Metadata describing a cached dataset split."""

    split: DatasetSplit
    file_name: str = Field(alias="file_name")
    size_bytes: int = Field(alias="size_bytes")
    modified_at: datetime = Field(alias="modified_at")


class DatasetCacheListResponse(BaseModel):
    """Response returned when listing cached dataset splits."""

    splits: Sequence[DatasetCacheEntry] = Field(default_factory=tuple)


class DatasetMaterializeRequest(BaseModel):
    """Request payload used to materialise cached datasets for a job."""

    split: DatasetSplit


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


def _get_dataset_manager(request: Request) -> DatasetManager:
    manager = getattr(request.app.state, "dataset_manager", None)
    if manager is not None:
        return manager
    try:
        from ...ai_model_ops.dependencies import get_settings
    except Exception as exc:  # pragma: no cover - configuration guard
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dataset manager is not configured",
        ) from exc

    settings = get_settings()
    manager = DatasetManager.from_settings(settings)
    request.app.state.dataset_manager = manager
    return manager


def _resolve_artifact_dir(manager: DatasetManager, job_id: str) -> Path:
    base_path = Path(manager.artifact_base_path).resolve()
    target = (base_path / job_id / "datasets").resolve()
    if base_path not in target.parents and target != base_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid dataset path"
        )
    return target


def _resolve_cache_path(manager: DatasetManager, split: DatasetSplit) -> Path:
    cache_base = Path(manager.cache_path).resolve()
    target = (cache_base / f"{split.value}.json").resolve()
    if cache_base not in target.parents and target != cache_base:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid cache path"
        )
    return target


def _parse_split(value: str) -> DatasetSplit:
    try:
        return DatasetSplit(value)
    except ValueError as exc:  # pragma: no cover - defensive guard
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown dataset split"
        ) from exc


def _build_artifact_summary(path: Path, split: DatasetSplit) -> DatasetArtifactSummary:
    stat_result = path.stat()
    modified_at = datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc)
    return DatasetArtifactSummary(
        split=split,
        file_name=path.name,
        size_bytes=stat_result.st_size,
        modified_at=modified_at,
    )


def _build_cache_entry(path: Path, split: DatasetSplit) -> DatasetCacheEntry:
    stat_result = path.stat()
    modified_at = datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc)
    return DatasetCacheEntry(
        split=split,
        file_name=path.name,
        size_bytes=stat_result.st_size,
        modified_at=modified_at,
    )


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
    manager = _get_dataset_manager(request)
    cache_path = Path(manager.cache_path)
    entries: list[DatasetCacheEntry] = []
    if cache_path.exists():
        for path in sorted(cache_path.glob("*.json")):
            if not path.is_file():
                continue
            try:
                split = DatasetSplit(path.stem)
            except ValueError:
                continue
            entries.append(_build_cache_entry(path, split))
    return DatasetCacheListResponse(splits=tuple(entries))


@router.get(
    "/datasets/cache/{split}",
    response_class=FileResponse,
    summary="Download a cached dataset split",
)
async def download_cached_dataset(
    split: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> FileResponse:
    manager = _get_dataset_manager(request)
    dataset_split = _parse_split(split)
    path = _resolve_cache_path(manager, dataset_split)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cached dataset split not found")
    return FileResponse(path, media_type="application/json")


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
    manager = _get_dataset_manager(request)
    dataset_split = _parse_split(split)
    path = _resolve_cache_path(manager, dataset_split)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cached dataset split not found")
    path.unlink()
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
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(request)
    target_dir = _resolve_artifact_dir(manager, normalized_id)
    if not target_dir.exists():
        return DatasetArtifactListResponse(job_id=normalized_id, artifacts=())
    artifacts: list[DatasetArtifactSummary] = []
    for path in sorted(target_dir.glob("*.json")):
        if not path.is_file():
            continue
        try:
            split = DatasetSplit(path.stem)
        except ValueError:
            continue
        artifacts.append(_build_artifact_summary(path, split))
    return DatasetArtifactListResponse(job_id=normalized_id, artifacts=tuple(artifacts))


@router.get(
    "/datasets/{job_id}/{split}",
    response_class=FileResponse,
    summary="Download a materialised dataset split",
)
async def download_job_dataset(
    job_id: str,
    split: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> FileResponse:
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(request)
    dataset_split = _parse_split(split)
    target_dir = _resolve_artifact_dir(manager, normalized_id)
    path = target_dir / f"{dataset_split.value}.json"
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset artifact not found")
    return FileResponse(path, media_type="application/json")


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
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(request)
    dataset_split = _parse_split(split)
    target_dir = _resolve_artifact_dir(manager, normalized_id)
    path = target_dir / f"{dataset_split.value}.json"
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset artifact not found")
    path.unlink()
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
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(request)
    try:
        manager.load_cached_split(payload.split)
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Cached dataset split not found",
        ) from None
    artifact = manager.to_artifact(normalized_id, payload.split)
    return _build_artifact_summary(artifact.path, payload.split)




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
