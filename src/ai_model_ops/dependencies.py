"""Dependency providers for the AI Model Ops API."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, MutableMapping, Optional
from uuid import uuid4

try:
    import yaml
except ImportError:  # pragma: no cover - handled at runtime when dependency missing.
    yaml = None  # type: ignore[assignment]

from fastapi import Depends

from . import schemas
from .news_integration import NewsActivationBridge, NewsModelCatalog
from .runtime.event_publisher import InMemoryEventPublisher, StructuredEventPublisher


@dataclass(frozen=True)
class DataSettings:
    """Configuration related to dataset preparation and caching."""

    cache_path: str = "data/cache/trend"
    default_symbol: str = "BTC-USDT"
    default_interval: str = "1h"
    sequence_length: int = 256


@dataclass(frozen=True)
class RegistrySettings:
    """Registry configuration for persisting trained model artefacts."""

    tracking_uri: str = "file:mlruns"
    registry_uri: str = "file:mlruns"
    model_name: str = "trend_probability"


@dataclass(frozen=True)
class FusionDefaults:
    """Default fusion configuration shared across services."""

    enabled: bool = False
    strategy: schemas.FusionStrategy = schemas.FusionStrategy.LATE
    confidence_threshold: float = 0.6
    news_weight: float = 0.5
    news_model_version: Optional[str] = None
    signal_cache_path: str = "data/cache/news_signals.json"


@dataclass(frozen=True)
class NewsIntegrationSettings:
    """Integration settings for external news sentiment models."""

    activation_channel: str = "news_service.model.activated"
    default_latency_ms: int = 250
    label_template: str = "{version} · range={score_min}-{score_max} · dim={embedding_dimension}"


@dataclass(frozen=True)
class IntegrationSettings:
    """High-level integration configuration bridging services."""

    fusion: FusionDefaults = FusionDefaults()


@dataclass(frozen=True)
class AiModelOpsSettings:
    """Settings container for the AI Model Ops service."""

    namespace: str = "ai_model_ops"
    progress_channel: str = "ai_model_ops.progress"
    result_channel: str = "ai_model_ops.result"
    artifact_base_path: str = "artifacts"
    default_resource_template: str = "standard-gpu"
    default_hyperparam_algorithm: str = "bayesian"
    data: DataSettings = DataSettings()
    registry: RegistrySettings = RegistrySettings()
    news_integration: NewsIntegrationSettings = NewsIntegrationSettings()
    integration: IntegrationSettings = IntegrationSettings()


class InMemoryModelRegistry:
    """Placeholder Model Registry used by the API during development."""

    def __init__(self) -> None:
        self._activated_models: MutableMapping[str, str] = {}
        self._activation_records: MutableMapping[str, "ActivationRecord"] = {}
        self._versions: MutableMapping[str, list[Dict[str, Any]]] = {}

    def activate_model(self, model_name: str, model_version: str, *, metadata: Optional[Mapping[str, Any]] = None) -> None:
        key = f"{model_name}:{model_version}"
        if metadata:
            metadata = dict(metadata)
        reason = metadata.get("reason") if metadata else None
        self._activated_models[key] = reason or "activated"
        self._activation_records[model_name] = ActivationRecord(
            model_name=model_name,
            version=model_version,
            activated_at=datetime.now(UTC),
            reason=reason,
            metadata=metadata or {},
        )
        self._register_version(model_name, model_version, metadata)

    @property
    def activated_models(self) -> Mapping[str, str]:
        return dict(self._activated_models)

    def latest_activation(self, model_name: str) -> Optional["ActivationRecord"]:
        """Return details about the last activation for ``model_name``."""

        record = self._activation_records.get(model_name)
        if record is None:
            return None
        return record

    def activation_records(self) -> Iterable["ActivationRecord"]:
        """Iterate over activation records stored in-memory."""

        return tuple(self._activation_records.values())

    def list_versions(self, model_name: str) -> Iterable[Mapping[str, Any]]:
        """Return registered versions for ``model_name``."""

        entries = self._versions.get(model_name, [])
        return tuple(dict(entry) for entry in entries)

    def clear(self) -> None:
        """Reset stored activation state and registered versions."""

        self._activated_models.clear()
        self._activation_records.clear()
        self._versions.clear()

    def _register_version(
        self,
        model_name: str,
        model_version: str,
        metadata: Optional[Mapping[str, Any]],
    ) -> None:
        entries = self._versions.setdefault(model_name, [])
        normalised_metadata = dict(metadata) if metadata else {}
        for entry in entries:
            if entry.get("version") == model_version:
                entry.setdefault("metadata", normalised_metadata)
                return
        entries.append(
            {
                "model_name": model_name,
                "version": model_version,
                "metrics": {},
                "job_id": None,
                "metadata": normalised_metadata,
            }
        )


@dataclass(frozen=True)
class ActivationRecord:
    """Container describing the last activation of a model."""

    model_name: str
    version: str
    activated_at: datetime
    reason: Optional[str]
    metadata: Mapping[str, Any]


class InMemoryScheduler:
    """Scheduler client used to emulate asynchronous job submission."""

    def __init__(self, event_publisher: StructuredEventPublisher, settings: AiModelOpsSettings) -> None:
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._job_order: list[str] = []
        self._event_publisher = event_publisher
        self._settings = settings

    def submit_training_job(self, request: schemas.TrainingJobRequest) -> str:
        job_id = str(uuid4())
        self._jobs[job_id] = {
            "id": job_id,
            "type": "training",
            "status": "pending",
            "request": request.model_dump(),
            "submitted_at": datetime.now(UTC),
        }
        self._job_order.append(job_id)
        self._event_publisher.publish_progress(
            job_id,
            stage="submission",
            status="accepted",
            job_type="training",
        )
        return job_id

    def submit_optimize_job(self, request: schemas.OptimizeJobRequest) -> str:
        job_id = str(uuid4())
        self._jobs[job_id] = {
            "id": job_id,
            "type": "optimize",
            "status": "pending",
            "request": request.model_dump(),
            "submitted_at": datetime.now(UTC),
        }
        self._job_order.append(job_id)
        self._event_publisher.publish_progress(
            job_id,
            stage="submission",
            status="accepted",
            job_type="optimize",
        )
        return job_id

    def get_job(self, job_id: str) -> Optional[Mapping[str, Any]]:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        return dict(job)

    def iter_jobs(self) -> Iterable[Mapping[str, Any]]:
        """Iterate over jobs in reverse submission order."""

        ordered = []
        for job_id in reversed(self._job_order):
            job = self._jobs.get(job_id)
            if job is None:
                continue
            ordered.append(dict(job))
        return tuple(ordered)


@dataclass(frozen=True)
class _Container:
    settings: AiModelOpsSettings
    scheduler: InMemoryScheduler
    registry: InMemoryModelRegistry
    event_publisher: StructuredEventPublisher
    news_catalog: NewsModelCatalog
    news_bridge: NewsActivationBridge


def _load_settings_from_file(path: Path) -> Mapping[str, Any]:
    if yaml is None:
        # PyYAML is not available in the development environment. Rather than
        # raising an exception and blocking API usage we fall back to an empty
        # configuration and rely on in-code defaults. This keeps the module
        # functional while still allowing teams to opt-in to YAML parsing by
        # installing the dependency when needed.
        return {}

    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    if not isinstance(data, Mapping):
        raise ValueError("ai_model_ops.yml must define a mapping at the top level")

    return data


def _build_settings() -> AiModelOpsSettings:
    config_env = os.getenv("AI_MODEL_OPS_CONFIG")
    if config_env:
        config_path = Path(config_env)
        if not config_path.is_absolute():
            config_path = (Path.cwd() / config_path).resolve()
    else:
        config_path = Path(__file__).resolve().parents[2] / "config" / "ai_model_ops.yml"
    if config_path.exists():
        file_data = _load_settings_from_file(config_path)
    else:
        file_data = {}

    data_config = file_data.get("data", {})
    if not isinstance(data_config, Mapping):
        raise ValueError("data section in ai_model_ops.yml must be a mapping if provided")

    registry_config = file_data.get("registry", {})
    if not isinstance(registry_config, Mapping):
        raise ValueError("registry section in ai_model_ops.yml must be a mapping if provided")

    news_config = file_data.get("news_integration", {})
    if not isinstance(news_config, Mapping):
        raise ValueError("news_integration section in ai_model_ops.yml must be a mapping if provided")

    integration_path_env = os.getenv("AI_MODEL_OPS_INTEGRATION_CONFIG")
    if integration_path_env:
        integration_path = Path(integration_path_env)
        if not integration_path.is_absolute():
            integration_path = (Path.cwd() / integration_path).resolve()
    else:
        integration_path = Path(__file__).resolve().parents[2] / "config" / "integration.yml"
    if integration_path.exists():
        integration_data = _load_settings_from_file(integration_path)
    else:
        integration_data = {}

    fusion_config = integration_data.get("fusion", {})
    if fusion_config and not isinstance(fusion_config, Mapping):
        raise ValueError("fusion section in integration.yml must be a mapping if provided")

    def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
        return max(minimum, min(maximum, value))

    try:
        strategy_value = fusion_config.get("default_strategy", FusionDefaults().strategy.value)
        strategy = schemas.FusionStrategy(strategy_value)
    except (KeyError, ValueError):
        strategy = FusionDefaults().strategy

    try:
        confidence_threshold = float(fusion_config.get("confidence_threshold", 0.6))
    except (TypeError, ValueError):
        confidence_threshold = 0.6

    try:
        news_weight = float(fusion_config.get("news_weight", 0.5))
    except (TypeError, ValueError):
        news_weight = 0.5

    fusion_defaults = FusionDefaults(
        enabled=bool(fusion_config.get("enabled", False)),
        strategy=strategy,
        confidence_threshold=_clamp(confidence_threshold),
        news_weight=_clamp(news_weight),
        news_model_version=fusion_config.get("news_model_version"),
        signal_cache_path=fusion_config.get("signal_cache_path", "data/cache/news_signals.json"),
    )

    settings_data = {
        "namespace": file_data.get("namespace", "ai_model_ops"),
        "progress_channel": file_data.get("progress_channel", "ai_model_ops.progress"),
        "result_channel": file_data.get("result_channel", "ai_model_ops.result"),
        "artifact_base_path": file_data.get("artifact_base_path", "artifacts"),
        "default_resource_template": file_data.get("default_resource_template", "standard-gpu"),
        "default_hyperparam_algorithm": file_data.get("default_hyperparam_algorithm", "bayesian"),
        "data": DataSettings(
            cache_path=data_config.get("cache_path", "data/cache/trend"),
            default_symbol=data_config.get("default_symbol", "BTC-USDT"),
            default_interval=data_config.get("default_interval", "1h"),
            sequence_length=int(data_config.get("sequence_length", 256)),
        ),
        "registry": RegistrySettings(
            tracking_uri=registry_config.get("tracking_uri", "file:mlruns"),
            registry_uri=registry_config.get("registry_uri", "file:mlruns"),
            model_name=registry_config.get("model_name", "trend_probability"),
        ),
        "news_integration": NewsIntegrationSettings(
            activation_channel=news_config.get("activation_channel", "news_service.model.activated"),
            default_latency_ms=int(news_config.get("default_latency_ms", 250)),
            label_template=news_config.get(
                "label_template",
                "{version} · range={score_min}-{score_max} · dim={embedding_dimension}",
            ),
        ),
        "integration": IntegrationSettings(fusion=fusion_defaults),
    }
    return AiModelOpsSettings(**settings_data)


@lru_cache()
def _get_container() -> _Container:
    settings = _build_settings()
    event_backend = InMemoryEventPublisher()
    event_publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=event_backend,
    )
    scheduler = InMemoryScheduler(event_publisher, settings)
    registry = InMemoryModelRegistry()
    news_catalog = NewsModelCatalog()
    news_bridge = NewsActivationBridge(news_catalog, settings.news_integration.activation_channel)
    return _Container(
        settings=settings,
        scheduler=scheduler,
        registry=registry,
        event_publisher=event_publisher,
        news_catalog=news_catalog,
        news_bridge=news_bridge,
    )


def get_settings() -> AiModelOpsSettings:
    return _get_container().settings


def get_scheduler() -> InMemoryScheduler:
    return _get_container().scheduler


def get_event_publisher() -> StructuredEventPublisher:
    return _get_container().event_publisher


def get_model_registry() -> InMemoryModelRegistry:
    return _get_container().registry


def get_news_model_catalog() -> NewsModelCatalog:
    return _get_container().news_catalog


def get_news_activation_bridge() -> NewsActivationBridge:
    return _get_container().news_bridge


SettingsDependency = Depends(get_settings)
SchedulerDependency = Depends(get_scheduler)
EventPublisherDependency = Depends(get_event_publisher)
ModelRegistryDependency = Depends(get_model_registry)
NewsCatalogDependency = Depends(get_news_model_catalog)
NewsActivationBridgeDependency = Depends(get_news_activation_bridge)
