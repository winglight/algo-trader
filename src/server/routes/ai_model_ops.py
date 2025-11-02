"""FastAPI router exposing AI Model Ops gateway endpoints."""

from __future__ import annotations

import re
from datetime import datetime, timezone
import json
import math
from statistics import mean
from pathlib import Path
from typing import Any, Mapping, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, ConfigDict

from ..ai_model_ops import (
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
)
from ..security import AuthenticatedUser, get_current_user
from ..ai_model_ops_store import JobEventStore, JobEvent

from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit
from src.market_data.storage import HistoricalDataProvider, LocalDataIndexer, DataUnavailableError
from src.ai_model_ops.dependencies import AiModelOpsSettings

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


class CachedDatasetSplit(BaseModel):
    """Metadata about a cached dataset split exposed to the frontend."""

    id: str
    symbol: str
    interval: str
    split: str
    lookback: int
    synthetic: bool = False
    lookback_window: str = Field(alias="lookbackWindow")
    rows: int
    feature_count: int = Field(alias="featureCount")
    created_at: datetime = Field(alias="createdAt")
    start_at: datetime | None = Field(default=None, alias="startAt")
    end_at: datetime | None = Field(default=None, alias="endAt")
    features: Sequence[str] = Field(default_factory=tuple)
    model_config = ConfigDict(populate_by_name=True)


class DatasetDefaults(BaseModel):
    """Dataset preparation defaults sourced from application settings."""

    cache_path: str = Field(alias="cachePath")
    default_symbol: str = Field(alias="defaultSymbol")
    default_interval: str = Field(alias="defaultInterval")
    sequence_length: int = Field(alias="sequenceLength")
    model_config = ConfigDict(populate_by_name=True)


class DatasetSplitListResponse(BaseModel):
    """Response payload returned when listing prepared dataset splits."""

    splits: Sequence[CachedDatasetSplit] = Field(default_factory=tuple)
    synthetic_enabled: bool = Field(alias="syntheticEnabled", default=False)
    defaults: DatasetDefaults | None = None
    model_config = ConfigDict(populate_by_name=True)


class DatasetSplitFeatureStatistic(BaseModel):
    """Describes aggregated statistics for a single feature column."""

    feature: str
    mean: float
    std: float
    min: float
    max: float
    missing_ratio: float | None = Field(alias="missingRatio", default=None)
    model_config = ConfigDict(populate_by_name=True)


class DatasetSplitFeatureResponse(BaseModel):
    """Response payload for feature preview requests."""

    statistics: Sequence[DatasetSplitFeatureStatistic] = Field(default_factory=tuple)
    warnings: Sequence[str] = Field(default_factory=tuple)
    split: str | None = None
    symbol: str | None = None
    interval: str | None = None
    lookback: int | None = None
    synthetic: bool | None = None
    model_config = ConfigDict(populate_by_name=True)


class DatasetSplitGenerationRequest(BaseModel):
    """Request payload for triggering dataset split generation from cached candles."""

    symbol: str = Field(..., min_length=1)
    interval: str = Field(..., min_length=1, description="Timeframe of cached parquet data (e.g. '1h')")
    lookback: int = Field(256, ge=1, le=5000, description="Number of most recent rows to extract")
    split: DatasetSplit = DatasetSplit.TRAIN
    synthetic: bool = False


class SyntheticDatasetToggleRequest(BaseModel):
    """Request payload for toggling synthetic dataset generation."""

    enabled: bool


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


def _get_app_settings(request: Request) -> AiModelOpsSettings:
    settings = getattr(request.app.state, "ai_model_ops_settings", None)
    if isinstance(settings, AiModelOpsSettings):
        return settings
    try:
        from ...ai_model_ops.dependencies import get_settings
    except Exception as exc:  # pragma: no cover - configuration guard
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI Model Ops settings are not configured",
        ) from exc

    settings = get_settings()
    request.app.state.ai_model_ops_settings = settings
    return settings


def _get_market_data_provider(request: Request) -> HistoricalDataProvider:
    provider = getattr(request.app.state, "historical_data_provider", None)
    if isinstance(provider, HistoricalDataProvider):
        return provider

    settings = getattr(request.app.state, "settings", None)
    base_path: str | Path
    if settings is not None and getattr(settings, "market_data_path", None):
        base_path = Path(settings.market_data_path)
    else:
        app_settings = _get_app_settings(request)
        cache_base = Path(app_settings.data.cache_path)
        parent = cache_base.parent
        if parent != cache_base and parent != Path("."):
            base_path = parent / "market-data"
        else:
            base_path = Path("data/market-data")

    indexer = LocalDataIndexer(base_path)
    provider = HistoricalDataProvider(base_path, indexer=indexer)
    request.app.state.local_data_indexer = indexer
    request.app.state.historical_data_provider = provider
    return provider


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


_METADATA_SUFFIX = ".meta.json"


def _metadata_path(cache_path: Path) -> Path:
    return cache_path.with_suffix(_METADATA_SUFFIX)


def _write_split_metadata(
    cache_path: Path,
    *,
    symbol: str,
    interval: str,
    split: str,
    lookback: int,
    rows: int,
    feature_count: int,
    created_at: datetime,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    features: Sequence[str] | None = None,
    synthetic: bool = False,
) -> None:
    payload = {
        "id": f"{symbol.lower()}-{interval}",
        "symbol": symbol,
        "interval": interval,
        "split": split,
        "lookback": lookback,
        "synthetic": synthetic,
        "lookbackWindow": f"{lookback} bars",
        "rows": rows,
        "featureCount": feature_count,
        "createdAt": created_at.isoformat(),
    }
    if start_at is not None:
        payload["startAt"] = start_at.isoformat()
    if end_at is not None:
        payload["endAt"] = end_at.isoformat()
    if features is not None:
        payload["features"] = [feature for feature in features]
    try:
        with _metadata_path(cache_path).open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
    except OSError:  # pragma: no cover - defensive persistence guard
        return


def _load_split_metadata(cache_path: Path) -> Mapping[str, Any] | None:
    path = _metadata_path(cache_path)
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, ValueError, TypeError):  # pragma: no cover - defensive parsing guard
        return None
    if isinstance(payload, Mapping):
        return payload
    return None


def _load_cached_split_records(path: Path) -> Sequence[Mapping[str, Any]]:
    with path.open("r", encoding="utf-8") as stream:
        payload = json.load(stream)
    if not isinstance(payload, Sequence):
        raise ValueError("cached split payload must be an array")
    return tuple(
        item
        for item in payload
        if isinstance(item, Mapping)
    )


def _normalise_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _infer_time_bounds(
    records: Sequence[Mapping[str, Any]]
) -> tuple[datetime | None, datetime | None]:
    timestamps: list[datetime] = []
    for entry in records:
        ts_value = entry.get("timestamp")
        ts = _normalise_timestamp(ts_value)
        if ts is not None:
            timestamps.append(ts)
    if not timestamps:
        return None, None
    timestamps.sort()
    return timestamps[0], timestamps[-1]


def _extract_feature_names(records: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    if not records:
        return tuple()
    feature_keys: set[str] = set()
    for entry in records:
        for key in entry.keys():
            if isinstance(key, str):
                feature_keys.add(key)
    excluded = {"symbol", "interval", "timestamp"}
    filtered = sorted(key for key in feature_keys if key not in excluded)
    return tuple(filtered)


def _compute_statistics(records: Sequence[Mapping[str, Any]]) -> Sequence[DatasetSplitFeatureStatistic]:
    if not records:
        return tuple()
    feature_keys: set[str] = set()
    for entry in records:
        feature_keys.update(entry.keys())

    statistics: list[DatasetSplitFeatureStatistic] = []
    total_rows = len(records)
    for feature in sorted(feature_keys):
        values = [entry.get(feature) for entry in records]
        numeric_values: list[float] = []
        missing = 0
        for value in values:
            if value is None:
                missing += 1
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                numeric_values.append(float(value))
            else:
                numeric_values = []
                break
        if not numeric_values:
            continue
        mean_value = mean(numeric_values)
        variance = 0.0
        if len(numeric_values) > 1:
            variance = sum((value - mean_value) ** 2 for value in numeric_values) / len(numeric_values)
        std_value = math.sqrt(variance)
        missing_ratio = missing / total_rows if total_rows else None
        statistics.append(
            DatasetSplitFeatureStatistic(
                feature=feature,
                mean=mean_value,
                std=std_value,
                min=min(numeric_values),
                max=max(numeric_values),
                missing_ratio=missing_ratio,
            )
        )
    return tuple(statistics)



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
        synthetic_enabled = await client.get_synthetic_dataset_enabled()
    except ModelOpsServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except ModelOpsServiceResponseError as exc:
        raise _handle_error(exc) from exc

    manager = _get_dataset_manager(request)
    app_settings = _get_app_settings(request)
    cache_path = Path(manager.cache_path)
    splits: list[CachedDatasetSplit] = []
    if cache_path.exists():
        for path in sorted(cache_path.glob("*.json")):
            if not path.is_file():
                continue
            metadata = _load_split_metadata(path)
            if metadata:
                metadata = dict(metadata)
                metadata.setdefault("interval", manager.default_interval)
                raw_features = metadata.get("features")
                if isinstance(raw_features, Sequence) and not isinstance(
                    raw_features, (str, bytes)
                ):
                    metadata["features"] = [
                        str(feature) for feature in raw_features if isinstance(feature, str)
                    ]
                else:
                    metadata["features"] = []
                for key in ("startAt", "endAt"):
                    value = metadata.get(key)
                    if isinstance(value, datetime):
                        metadata[key] = value.isoformat()
                try:
                    entry = CachedDatasetSplit.model_validate(metadata)
                except ValueError:
                    entry = None
                if entry is not None:
                    splits.append(entry)
                    continue

            try:
                records = _load_cached_split_records(path)
            except (OSError, ValueError):
                continue

            rows = len(records)
            feature_names = _extract_feature_names(records)
            feature_count = len(feature_names)
            symbol = str(records[0].get("symbol", "")) if records else ""
            interval = str(records[0].get("interval", manager.default_interval)) if records else manager.default_interval
            stat_result = path.stat()
            created_at = datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc)
            lookback_window = f"{rows} bars"
            start_at, end_at = _infer_time_bounds(records)
            splits.append(
                CachedDatasetSplit(
                    id=path.stem,
                    symbol=symbol,
                    interval=interval,
                    split=DatasetSplit.TRAIN.value,
                    lookback=rows,
                    synthetic=False,
                    lookback_window=lookback_window,
                    rows=rows,
                    feature_count=feature_count,
                    created_at=created_at,
                    start_at=start_at,
                    end_at=end_at,
                    features=feature_names,
                )
            )

    return DatasetSplitListResponse(
        splits=tuple(splits),
        synthetic_enabled=synthetic_enabled,
        defaults=DatasetDefaults(
            cache_path=app_settings.data.cache_path,
            default_symbol=app_settings.data.default_symbol,
            default_interval=app_settings.data.default_interval,
            sequence_length=app_settings.data.sequence_length,
        ),
    )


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
    manager = _get_dataset_manager(request)
    dataset_split = _parse_split(split)
    path = _resolve_cache_path(manager, dataset_split)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cached dataset split not found")
    try:
        records = _load_cached_split_records(path)
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load cached dataset split",
        ) from exc

    statistics = _compute_statistics(records)
    warnings: list[str] = []
    if not records:
        warnings.append("Cached split does not contain any rows")
    elif not statistics:
        warnings.append("Cached split does not contain numeric features to summarise")
    symbol: str | None = None
    interval: str | None = None
    lookback: int | None = len(records) or None
    synthetic: bool | None = None
    meta_path = _metadata_path(path)
    if meta_path.exists():
        try:
            with meta_path.open("r", encoding="utf-8") as stream:
                metadata = json.load(stream)
        except (OSError, ValueError):  # pragma: no cover - best-effort metadata
            metadata = None
        if isinstance(metadata, Mapping):
            raw_symbol = metadata.get("symbol")
            if isinstance(raw_symbol, str) and raw_symbol:
                symbol = raw_symbol
            raw_interval = metadata.get("interval")
            if isinstance(raw_interval, str) and raw_interval:
                interval = raw_interval
            raw_lookback = metadata.get("lookback")
            if isinstance(raw_lookback, int) and raw_lookback > 0:
                lookback = raw_lookback
            raw_synthetic = metadata.get("synthetic")
            if isinstance(raw_synthetic, bool):
                synthetic = raw_synthetic
    if symbol is None and records:
        raw_symbol = records[0].get("symbol")
        if isinstance(raw_symbol, str) and raw_symbol:
            symbol = raw_symbol
    if interval is None and records:
        raw_interval = records[0].get("interval")
        if isinstance(raw_interval, str) and raw_interval:
            interval = raw_interval

    return DatasetSplitFeatureResponse(
        statistics=statistics,
        warnings=tuple(warnings),
        split=dataset_split.value,
        symbol=symbol,
        interval=interval,
        lookback=lookback,
        synthetic=synthetic,
    )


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
    "/datasets/splits",
    response_model=CachedDatasetSplit,
    status_code=status.HTTP_201_CREATED,
    summary="Generate a cached dataset split from local parquet data",
)
async def generate_dataset_split(
    payload: DatasetSplitGenerationRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> CachedDatasetSplit:
    manager = _get_dataset_manager(request)
    provider = _get_market_data_provider(request)

    try:
        records = await provider.fetch_bars(payload.symbol, payload.interval)
    except DataUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    if not records:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No cached candles were found for the requested symbol and interval",
        )

    limited = list(records)[-payload.lookback :]
    if not limited:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Requested lookback exceeds the available candle history",
        )

    normalized_records: list[Mapping[str, Any]] = []
    for entry in limited:
        candidate = dict(entry)
        timestamp_value = candidate.get("timestamp")
        if isinstance(timestamp_value, datetime):
            if timestamp_value.tzinfo is None:
                normalized_ts = timestamp_value.replace(tzinfo=timezone.utc)
            else:
                normalized_ts = timestamp_value.astimezone(timezone.utc)
            candidate["timestamp"] = int(normalized_ts.timestamp())
        normalized_records.append(candidate)

    try:
        manager.prepare_split(
            normalized_records,
            payload.split,
            symbol=payload.symbol,
            interval=payload.interval,
        )
    except Exception as exc:  # pragma: no cover - defensive guard for feature extraction failures
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to prepare dataset split",
        ) from exc

    cache_path = manager.cache_split(payload.split)
    dataset = manager.get_split(payload.split)
    created_at = datetime.now(timezone.utc)
    rows = len(dataset)
    feature_names = _extract_feature_names(dataset)
    feature_count = len(feature_names)
    start_at, end_at = _infer_time_bounds(dataset)
    _write_split_metadata(
        cache_path,
        symbol=payload.symbol,
        interval=payload.interval,
        split=payload.split.value,
        lookback=payload.lookback,
        rows=rows,
        feature_count=feature_count,
        created_at=created_at,
        start_at=start_at,
        end_at=end_at,
        features=feature_names,
        synthetic=payload.synthetic,
    )

    return CachedDatasetSplit(
        id=f"{payload.symbol.lower()}-{payload.interval}",
        symbol=payload.symbol,
        interval=payload.interval,
        split=payload.split.value,
        lookback=payload.lookback,
        synthetic=payload.synthetic,
        lookback_window=f"{payload.lookback} bars",
        rows=rows,
        feature_count=feature_count,
        created_at=created_at,
        start_at=start_at,
        end_at=end_at,
        features=feature_names,
    )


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
