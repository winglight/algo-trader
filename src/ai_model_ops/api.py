"""FastAPI router for the AI Model Ops service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status

from . import schemas
from .dependencies import (
    EventPublisherDependency,
    ModelRegistryDependency,
    NewsActivationBridgeDependency,
    NewsCatalogDependency,
    SchedulerDependency,
    SettingsDependency,
)
from .data_sources import HistoricalDataResolver, MarketDataSourceSettings
from .metrics import CONTENT_TYPE_LATEST, collect_metrics, snapshot_gpu_utilisation

router = APIRouter(prefix="/ai-model-ops", tags=["AI Model Ops"])


def _resolve_fusion_configuration(
    fusion: schemas.FusionConfig,
    *,
    catalog,
    settings,
    auto_assign_default: bool = True,
) -> schemas.FusionConfig:
    """Validate the requested news model selection and apply defaults."""

    defaults = settings.integration.fusion
    if fusion.is_default():
        update_payload = {
            "enable_news_features": defaults.enabled,
            "strategy": defaults.strategy,
            "confidence_threshold": defaults.confidence_threshold,
            "news_weight": defaults.news_weight,
        }
        if defaults.news_model_version:
            update_payload["news_model_version"] = defaults.news_model_version
        fusion = fusion.model_copy(update=update_payload)

    news_version = fusion.news_model_version
    if fusion.enable_news_features:
        if news_version:
            if not catalog.has(news_version):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Requested news model version is not registered.",
                )
        elif auto_assign_default:
            active_version = catalog.active_version
            if active_version:
                return fusion.model_copy(update={"news_model_version": active_version})
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="News fusion is enabled but no active news model version is available.",
            )
    elif news_version:
        # Fusion disabled but version provided – normalise to None.
        return fusion.model_copy(update={"news_model_version": None})
    return fusion


@router.post(
    "/train_jobs",
    response_model=schemas.JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_training_job(
    payload: schemas.TrainingJobRequest,
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
    catalog=NewsCatalogDependency,
) -> schemas.JobAcceptedResponse:
    """Submit a training job to the AI Model Ops scheduler."""

    fusion = _resolve_fusion_configuration(
        payload.fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=True,
    )
    if fusion is not payload.fusion:
        payload = payload.model_copy(update={"fusion": fusion})

    resource_template = payload.resource_template or settings.default_resource_template
    payload = payload.model_copy(update={"resource_template": resource_template})

    data_settings = MarketDataSourceSettings.from_environment()
    if data_settings.enabled and not payload.train_records:
        resolver = HistoricalDataResolver(data_settings)
        payload, _ = resolver.populate_request(payload)

    job_id = scheduler.submit_training_job(payload)

    publisher.publish(
        settings.result_channel,
        {
            "job_id": job_id,
            "type": schemas.JobType.TRAINING.value,
            "accepted_at": datetime.now(UTC).isoformat(),
        },
    )
    return schemas.JobAcceptedResponse(job_id=job_id)


@router.post(
    "/optimize_jobs",
    response_model=schemas.JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_optimize_job(
    payload: schemas.OptimizeJobRequest,
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
    catalog=NewsCatalogDependency,
) -> schemas.JobAcceptedResponse:
    """Submit an optimization job to the scheduler."""

    fusion = _resolve_fusion_configuration(
        payload.fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=False,
    )
    if fusion is not payload.fusion:
        payload = payload.model_copy(update={"fusion": fusion})

    job_id = scheduler.submit_optimize_job(payload)
    publisher.publish(
        settings.result_channel,
        {
            "job_id": job_id,
            "type": schemas.JobType.OPTIMIZE.value,
            "accepted_at": datetime.now(UTC).isoformat(),
        },
    )
    return schemas.JobAcceptedResponse(job_id=job_id)


@router.get("/jobs/{job_id}", response_model=schemas.JobStatusResponse)
def get_job(job_id: str, scheduler=SchedulerDependency) -> schemas.JobStatusResponse:
    """Retrieve information about a submitted job."""

    job = scheduler.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    detail: Mapping[str, object] | None = job.get("request")
    return schemas.JobStatusResponse(
        job_id=job["id"],
        status=job["status"],
        job_type=schemas.JobType(job["type"]),
        detail=dict(detail) if detail is not None else None,
    )


@router.post(
    "/models/{model_name}/{model_version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
def activate_model(
    model_name: str,
    model_version: str,
    payload: schemas.ActivateModelRequest,
    registry=ModelRegistryDependency,
    publisher=EventPublisherDependency,
    settings=SettingsDependency,
) -> Response:
    """Activate the specified model version."""

    registry.activate_model(
        model_name, model_version, metadata=payload.model_dump(exclude_none=True)
    )
    publisher.publish(
        settings.result_channel,
        {
            "model": model_name,
            "version": model_version,
            "status": "activated",
            "reason": payload.reason,
        },
    )
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.get("/models", response_model=schemas.ModelRegistryResponse)
def list_models(registry=ModelRegistryDependency) -> schemas.ModelRegistryResponse:
    """List registered models and their latest versions."""

    entries = [
        schemas.ModelSummary.model_validate(model)
        for model in registry.list_models()
    ]
    return schemas.ModelRegistryResponse(models=entries)


def _parse_timestamp(value: object) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:  # pragma: no cover - defensive branch
            return None
    return None


def _coerce_numeric_mapping(value: object) -> dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    metrics: dict[str, float] = {}
    for key, raw in value.items():
        if isinstance(key, str) and isinstance(raw, (int, float)):
            metrics[key] = float(raw)
    return metrics


def _to_optional_mapping(value: object) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    return None


def _normalise_model_version_entry(entry: object) -> Optional[schemas.ModelVersionSummary]:
    version: Optional[str] = None
    metrics_source: object = {}
    job_id: Optional[str] = None
    metadata_source: object = None

    if isinstance(entry, Mapping):
        version_value = entry.get("version")
        if isinstance(version_value, str) and version_value:
            version = version_value
        metrics_source = entry.get("metrics", {})
        job_value = entry.get("job_id") or entry.get("jobId")
        if isinstance(job_value, str) and job_value:
            job_id = job_value
        metadata_source = entry.get("metadata")
    else:
        version_value = getattr(entry, "version", None)
        if isinstance(version_value, str) and version_value:
            version = version_value
        metrics_source = getattr(entry, "metrics", {})
        job_value = getattr(entry, "job_id", None)
        if isinstance(job_value, str) and job_value:
            job_id = job_value
        metadata_source = getattr(entry, "metadata", None)

    if not version:
        return None

    metrics = _coerce_numeric_mapping(metrics_source)
    metadata = _to_optional_mapping(metadata_source)
    return schemas.ModelVersionSummary(
        version=version,
        metrics=metrics,
        job_id=job_id,
        metadata=metadata,
    )


@router.get("/overview", response_model=schemas.AiModelOpsOverviewResponse)
def get_overview(
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    registry=ModelRegistryDependency,
    publisher=EventPublisherDependency,
    catalog=NewsCatalogDependency,
) -> schemas.AiModelOpsOverviewResponse:
    """Return an aggregated snapshot for the dashboard overview."""

    fusion_defaults = settings.integration.fusion
    news_version = fusion_defaults.news_model_version or catalog.active_version
    fusion_overview = schemas.FusionOverview(
        enabled=fusion_defaults.enabled,
        strategy=fusion_defaults.strategy,
        confidence_threshold=fusion_defaults.confidence_threshold,
        news_weight=fusion_defaults.news_weight,
        news_model_version=news_version,
    )

    recent_jobs: list[schemas.JobOverviewSummary] = []
    for job in scheduler.iter_jobs():
        detail = job.get("request", {})
        submitted_at = job.get("submitted_at")
        if submitted_at is not None and not isinstance(submitted_at, datetime):
            submitted_at = _parse_timestamp(submitted_at)
        try:
            job_type = schemas.JobType(job.get("type", schemas.JobType.TRAINING.value))
        except ValueError:  # pragma: no cover - defensive branch
            job_type = schemas.JobType.TRAINING
        recent_jobs.append(
            schemas.JobOverviewSummary(
                job_id=str(job.get("id")),
                job_type=job_type,
                status=str(job.get("status", "unknown")),
                submitted_at=submitted_at,
                symbol=detail.get("symbol"),
                timeframe=detail.get("timeframe"),
            )
        )
        if len(recent_jobs) >= 5:
            break

    recent_results: list[schemas.JobResultSummary] = []
    seen = 0
    for event in reversed(tuple(publisher.iter_events(settings.result_channel))):
        payload = event.payload
        job_id = payload.get("job_id")
        if not job_id:
            continue
        status_value = str(payload.get("status", "unknown"))
        try:
            job_type = schemas.JobType(payload.get("job_type", schemas.JobType.TRAINING.value))
        except ValueError:  # pragma: no cover - defensive branch
            job_type = schemas.JobType.TRAINING

        metrics_payload = payload.get("result")
        metrics: dict[str, float] = {}
        if isinstance(metrics_payload, Mapping):
            for key, value in metrics_payload.items():
                if isinstance(value, (int, float)):
                    metrics[key] = float(value)

        timestamp = _parse_timestamp(
            payload.get("timestamp") or payload.get("completed_at") or payload.get("accepted_at")
        )

        recent_results.append(
            schemas.JobResultSummary(
                job_id=str(job_id),
                job_type=job_type,
                status=status_value,
                timestamp=timestamp,
                metrics=metrics,
            )
        )
        seen += 1
        if seen >= 5:
            break
    recent_results.reverse()

    active_model: Optional[schemas.ActivationOverview] = None
    activation_record = registry.latest_activation(settings.registry.model_name)
    metrics_for_activation: dict[str, float] = {}
    for result in reversed(recent_results):
        if result.metrics:
            metrics_for_activation = result.metrics
            break
    if activation_record is not None:
        active_model = schemas.ActivationOverview(
            model_name=activation_record.model_name,
            version=activation_record.version,
            activated_at=activation_record.activated_at,
            reason=activation_record.reason,
            metrics=metrics_for_activation,
            news_model_version=news_version,
        )

    gpu_snapshot = snapshot_gpu_utilisation()

    return schemas.AiModelOpsOverviewResponse(
        model_name=settings.registry.model_name,
        fusion=fusion_overview,
        active_model=active_model,
        recent_jobs=recent_jobs,
        recent_results=recent_results,
        gpu_utilisation=gpu_snapshot,
    )


@router.get(
    "/models/{model_name}/versions",
    response_model=schemas.ModelVersionListResponse,
)
def list_model_versions(
    model_name: str,
    registry=ModelRegistryDependency,
) -> schemas.ModelVersionListResponse:
    """Return registered versions for the specified model."""

    try:
        entries = registry.list_versions(model_name)
    except AttributeError:  # pragma: no cover - defensive guard for legacy dependencies
        entries = []

    summaries: list[schemas.ModelVersionSummary] = []
    for entry in entries:
        summary = _normalise_model_version_entry(entry)
        if summary is not None:
            summaries.append(summary)
    return schemas.ModelVersionListResponse(versions=summaries)


@router.get("/metrics", include_in_schema=False)
def metrics_endpoint() -> Response:
    """Expose Prometheus metrics for the AI Model Ops service."""

    payload = collect_metrics()
    return Response(content=payload, media_type=CONTENT_TYPE_LATEST)


@router.post(
    "/news-models/register",
    response_model=schemas.NewsModelRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_news_model(
    payload: schemas.NewsModelRegistrationRequest,
    *,
    catalog=NewsCatalogDependency,
    settings=SettingsDependency,
) -> schemas.NewsModelRegistrationResponse:
    """Register metadata for a news sentiment model version."""

    metadata = payload.metadata
    latency = metadata.latency_ms
    if latency is None:
        latency = settings.news_integration.default_latency_ms
    label = settings.news_integration.label_template.format(
        version=payload.version,
        score_min=metadata.score_min,
        score_max=metadata.score_max,
        embedding_dimension=metadata.embedding_dimension,
    )
    record = catalog.register(
        payload.version,
        label=label,
        latency_ms=int(latency) if latency is not None else None,
        metadata=metadata.model_dump(),
        metrics=payload.metrics,
        artifact_path=payload.artifact_path,
    )
    is_active = catalog.active_version == record.version
    return schemas.NewsModelRegistrationResponse(model_id=record.id, version=record.version, active=is_active)


@router.get("/news-models", response_model=schemas.NewsModelListResponse)
def list_news_models(catalog=NewsCatalogDependency) -> schemas.NewsModelListResponse:
    """Return a catalog of registered news sentiment models."""

    summaries = [schemas.NewsModelSummary.model_validate(entry) for entry in catalog.as_summary()]
    return schemas.NewsModelListResponse(models=summaries, active_version=catalog.active_version)


@router.post(
    "/news-models/{version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
def activate_news_model_version(
    version: str,
    bridge=NewsActivationBridgeDependency,
) -> Response:
    """Mark a news sentiment model version as the active selection for fusion defaults."""

    try:
        bridge.mark_active(version)
    except KeyError as exc:  # pragma: no cover - defensive branch
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.post(
    "/fusion-providers/register",
    response_model=schemas.FusionProviderRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_fusion_provider(
    payload: schemas.FusionProviderRegistrationRequest,
    *,
    catalog=NewsCatalogDependency,
) -> schemas.FusionProviderRegistrationResponse:
    """Register configuration metadata for an external fusion provider."""

    record = catalog.register_provider(
        payload.provider_id,
        name=payload.name,
        provider_type=payload.provider_type,
        metadata=payload.metadata,
        description=payload.description,
    )
    return schemas.FusionProviderRegistrationResponse(
        provider_id=record.provider_id,
        active=record.active,
    )


@router.get(
    "/fusion-providers",
    response_model=schemas.FusionProviderListResponse,
)
def list_fusion_providers(
    catalog=NewsCatalogDependency,
) -> schemas.FusionProviderListResponse:
    """List registered fusion providers along with activation state."""

    providers = [
        schemas.FusionProviderSummary(
            provider_id=record.provider_id,
            name=record.name,
            provider_type=record.provider_type,
            description=record.description,
            metadata=dict(record.metadata),
            active=record.active,
        )
        for record in catalog.list_providers()
    ]
    return schemas.FusionProviderListResponse(
        providers=providers,
        active_provider_id=catalog.active_provider_id,
    )


@router.post(
    "/fusion-providers/{provider_id}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
def activate_fusion_provider(
    provider_id: str,
    *,
    catalog=NewsCatalogDependency,
) -> Response:
    """Mark a fusion provider configuration as the active selection."""

    try:
        catalog.activate_provider(provider_id)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.post(
    "/news-models/activation-webhook",
    status_code=status.HTTP_202_ACCEPTED,
)
def news_activation_webhook(
    payload: schemas.NewsActivationWebhook,
    *,
    bridge=NewsActivationBridgeDependency,
    catalog=NewsCatalogDependency,
) -> Response:
    """Webhook keeping the catalog and fusion providers aligned with activations."""

    try:
        bridge.mark_active(payload.version)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"news model version {payload.version!r} not registered",
        ) from None
    if payload.provider_id:
        try:
            catalog.activate_provider(payload.provider_id)
        except KeyError:
            pass
    return Response(status_code=status.HTTP_202_ACCEPTED)
