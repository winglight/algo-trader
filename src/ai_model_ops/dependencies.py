"""Dependency providers for the AI Model Ops API."""

from __future__ import annotations

import json
import os
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Dict, Iterable, Mapping, Optional, Protocol
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

try:
    import yaml
except ImportError:  # pragma: no cover - handled at runtime when dependency missing.
    yaml = None  # type: ignore[assignment]

from fastapi import Depends

from . import schemas
from .news_integration import NewsActivationBridge, NewsModelCatalog
from .runtime.event_publisher import (
    FanoutEventPublisher,
    InMemoryEventPublisher,
    RedisEventPublisher,
    StructuredEventPublisher,
)
from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.redis_client.settings import RedisSettings

if TYPE_CHECKING:  # pragma: no cover - imported for type checking only.
    from src.ai.trend_probability.registry import TrendModelRegistry
    from .scheduler.config import SchedulerSettings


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
class ServiceRegistrySettings:
    """Discovery service configuration for advertising this service."""

    enabled: bool = True
    name: str = "ai-model-ops"
    scheme: str = "http"
    host: str = "127.0.0.1"
    remote_ip: Optional[str] = None
    port: int = 8106
    url: Optional[str] = None
    key: str = "services:registry"
    heartbeat: float = 30.0
    registration_attempts: int = 10
    restart_mode: Optional[str] = None
    docker_container: Optional[str] = None
    docker_host: Optional[str] = None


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
class ModelCatalogCapabilitySettings:
    """Capability tag configuration sourced from static settings."""

    key: str
    label: str
    description: Optional[str] = None


@dataclass(frozen=True)
class ModelCatalogCompatibilitySettings:
    """Compatibility constraints advertised for a catalogued model."""

    timeframes: tuple[str, ...] = ()
    min_sequence_length: Optional[int] = None
    feature_modes: tuple[str, ...] = ()
    label_types: tuple[str, ...] = ()
    supported_converters: tuple[str, ...] = ()
    notes: Optional[str] = None


@dataclass(frozen=True)
class ModelConverterSettings:
    """Dataset converter metadata shared across the catalog."""

    key: str
    label: str
    description: Optional[str] = None
    output_granularity: Optional[str] = None
    supported_granularities: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModelFamilySettings:
    """High-level grouping metadata for catalogued models."""

    key: str
    label: str
    description: Optional[str] = None
    default_converter: Optional[str] = None
    converters: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModelCatalogEntrySettings:
    """Static configuration describing a model exposed via the catalog."""

    key: str
    display_name: str
    family: str
    granularity: str
    status: str = "production"
    default_converter: Optional[str] = None
    documentation_url: Optional[str] = None
    supported: bool = True
    capabilities: tuple[ModelCatalogCapabilitySettings, ...] = ()
    compatibility: ModelCatalogCompatibilitySettings = field(
        default_factory=ModelCatalogCompatibilitySettings
    )
    registry_model_name: Optional[str] = None


@dataclass(frozen=True)
class AiModelOpsSettings:
    """Settings container for the AI Model Ops service."""

    namespace: str = "ai_model_ops"
    progress_channel: str = "ai_model_ops.progress"
    result_channel: str = "ai_model_ops.result"
    activation_channel: str = "ai_model_ops.model.activated"
    artifact_base_path: str = "artifacts"
    default_resource_template: str = "standard-gpu"
    default_hyperparam_algorithm: str = "bayesian"
    resource_templates_path: str = "data/ai_model_ops/resource_templates.json"
    model_catalog: tuple[ModelCatalogEntrySettings, ...] = ()
    model_families: tuple[ModelFamilySettings, ...] = ()
    dataset_converters: tuple[ModelConverterSettings, ...] = ()
    data: DataSettings = DataSettings()
    registry: RegistrySettings = RegistrySettings()
    news_integration: NewsIntegrationSettings = NewsIntegrationSettings()
    integration: IntegrationSettings = IntegrationSettings()
    service_registry: ServiceRegistrySettings = ServiceRegistrySettings()

    @property
    def catalog_models(self) -> tuple[ModelCatalogEntrySettings, ...]:
        """Expose the configured catalog entries in declaration order."""

        return self.model_catalog

    @property
    def supported_model_families(self) -> tuple[str, ...]:
        """Return families that have at least one supported model."""

        families = {
            entry.family
            for entry in self.model_catalog
            if entry.supported and entry.family
        }
        return tuple(sorted(families))

    @property
    def model_families_map(self) -> Mapping[str, ModelFamilySettings]:
        """Return catalogued families keyed by identifier."""

        return {family.key: family for family in self.model_families}

    @property
    def dataset_converters_map(self) -> Mapping[str, ModelConverterSettings]:
        """Return dataset converters keyed by identifier."""

        return {converter.key: converter for converter in self.dataset_converters}


_TRUTHY = {"1", "true", "yes", "on"}
_FALSEY = {"0", "false", "no", "off"}


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    normalised = value.strip().lower()
    if not normalised:
        return None
    if normalised in _TRUTHY:
        return True
    if normalised in _FALSEY:
        return False
    return None


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"}:
        raise ValueError("Redis URL must use redis:// or rediss:// scheme")
    if not parsed.hostname:
        raise ValueError("Redis URL must include a hostname")

    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.username and parsed.password:
        settings.extra_options["username"] = parsed.username
    if parsed.path and parsed.path.strip("/"):
        db_segment = parsed.path.strip("/")
        try:
            settings.db = int(db_segment)
        except ValueError as exc:
            raise ValueError("Redis URL database must be an integer") from exc

    settings.use_ssl = parsed.scheme == "rediss"

    query = parse_qs(parsed.query, keep_blank_values=True)
    for raw_key, raw_values in query.items():
        if not raw_key:
            continue
        value = raw_values[-1] if raw_values else ""
        key = raw_key.strip()
        normalized = key.lower()
        bool_value = _parse_bool(value)
        if normalized in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        if normalized == "decode_responses" and bool_value is not None:
            settings.decode_responses = bool_value
            continue
        if normalized == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                continue
            continue
        if normalized == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                continue
            continue
        if normalized == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                continue
            continue
        if normalized == "db":
            try:
                settings.db = int(value)
            except ValueError:
                continue
            continue
        settings.extra_options[key] = value
    return settings


def _should_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("AI_MODEL_OPS_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return bool(env.get("AI_MODEL_OPS_REDIS_URL") or env.get("REDIS_URL"))


def _resolve_redis_manager(env: Mapping[str, str]) -> RedisClientManager | None:
    if not _should_configure_redis(env):
        return None
    redis_url = env.get("AI_MODEL_OPS_REDIS_URL") or env.get("REDIS_URL")
    if not redis_url:
        return None
    try:
        settings = _redis_settings_from_url(redis_url)
    except ValueError:
        return None
    if settings.socket_timeout is None:
        settings.socket_timeout = 30.0
    if settings.socket_connect_timeout is None:
        settings.socket_connect_timeout = 30.0
    try:
        return RedisClientManager(settings)
    except RedisDependencyError:
        return None


class TemplateAlreadyExistsError(Exception):
    """Raised when attempting to create a template with an existing identifier."""


class TemplateNotFoundError(Exception):
    """Raised when a requested template cannot be located."""


class ProtectedTemplateError(Exception):
    """Raised when attempting to mutate a template protected by configuration."""


class ResourceTemplateRepository:
    """Repository persisting resource template metadata to disk."""

    def __init__(
        self,
        storage_path: Path,
        *,
        default_template: str,
        seed_templates: Iterable[schemas.ResourceTemplate],
    ) -> None:
        self._path = storage_path
        self._default_template = default_template
        self._seed_templates = tuple(seed_templates)
        self._lock = RLock()
        self._templates: OrderedDict[str, schemas.ResourceTemplate] = OrderedDict()
        self._load()

    def list_templates(self) -> list[schemas.ResourceTemplate]:
        """Return templates ordered with the configured default first."""

        with self._lock:
            return list(self._templates.values())

    def get(self, template_id: str) -> Optional[schemas.ResourceTemplate]:
        with self._lock:
            template = self._templates.get(template_id)
            if template is None:
                return None
            return template

    def create(self, payload: schemas.ResourceTemplateCreate) -> schemas.ResourceTemplate:
        """Create and persist a new resource template."""

        template = schemas.ResourceTemplate.model_validate(payload.model_dump())
        with self._lock:
            if template.id in self._templates:
                raise TemplateAlreadyExistsError(template.id)
            self._templates[template.id] = template
            self._ensure_default_first_locked()
            self._persist_locked()
            return template

    def update(
        self, template_id: str, payload: schemas.ResourceTemplateUpdate
    ) -> schemas.ResourceTemplate:
        """Update and persist the template ``template_id``."""

        update_data = payload.model_dump(exclude_unset=True, exclude_none=True)
        with self._lock:
            try:
                existing = self._templates[template_id]
            except KeyError as exc:  # pragma: no cover - defensive safeguard
                raise TemplateNotFoundError(template_id) from exc

            resources_payload = update_data.pop("resources", None)
            updated_fields: Dict[str, Any] = dict(update_data)
            if resources_payload is not None:
                merged_resources = existing.resources.model_dump()
                merged_resources.update(resources_payload)
                updated_fields["resources"] = schemas.TemplateResources.model_validate(
                    merged_resources
                )

            updated = existing.model_copy(update=updated_fields)
            self._templates[template_id] = updated
            self._ensure_default_first_locked()
            self._persist_locked()
            return updated

    def delete(self, template_id: str) -> None:
        """Delete ``template_id`` from the repository."""

        with self._lock:
            if template_id == self._default_template:
                raise ProtectedTemplateError(template_id)
            try:
                del self._templates[template_id]
            except KeyError as exc:
                raise TemplateNotFoundError(template_id) from exc
            self._persist_locked()

    def reset(self) -> None:
        """Restore repository contents to the configured seed templates."""

        with self._lock:
            self._templates = OrderedDict(
                (template.id, template) for template in self._seed_templates
            )
            self._ensure_default_first_locked()
            self._persist_locked()

    def _load(self) -> None:
        with self._lock:
            self._templates = OrderedDict()
            data: list[Mapping[str, Any]] = []
            if self._path.exists():
                try:
                    with self._path.open("r", encoding="utf-8") as fh:
                        parsed = json.load(fh) or []
                except (OSError, json.JSONDecodeError):
                    parsed = []
                if isinstance(parsed, list):
                    data = [entry for entry in parsed if isinstance(entry, Mapping)]
            if data:
                for entry in data:
                    try:
                        template = schemas.ResourceTemplate.model_validate(entry)
                    except Exception:  # pragma: no cover - guarded by validation
                        continue
                    self._templates[template.id] = template
            if not self._templates:
                self._templates = OrderedDict(
                    (template.id, template) for template in self._seed_templates
                )
                self._ensure_default_first_locked()
                self._persist_locked()
            else:
                if self._default_template not in self._templates:
                    for template in self._seed_templates:
                        if template.id == self._default_template:
                            self._templates[template.id] = template
                            break
                self._ensure_default_first_locked()
                self._persist_locked()

    def _persist_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            template.model_dump(by_alias=True) for template in self._templates.values()
        ]
        with self._path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")

    def _ensure_default_first_locked(self) -> None:
        if self._default_template not in self._templates:
            return
        default_entry = self._templates.pop(self._default_template)
        reordered = OrderedDict([(self._default_template, default_entry)])
        for key, value in self._templates.items():
            reordered[key] = value
        self._templates = reordered


def _resolve_templates_path(path: str) -> Path:
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    root = Path(__file__).resolve().parents[2]
    return (root / candidate).resolve()


def _default_resource_template_seeds(
    default_template: str,
) -> list[schemas.ResourceTemplate]:
    templates = [
        schemas.ResourceTemplate(
            id="standard-gpu",
            name="Standard GPU",
            description="Single GPU worker with balanced CPU and memory resources.",
            resources=schemas.TemplateResources(cpu=8, memory_gb=32, gpu=1),
        ),
        schemas.ResourceTemplate(
            id="high-memory",
            name="High memory",
            description="CPU optimised template suited for feature engineering stages.",
            resources=schemas.TemplateResources(cpu=12, memory_gb=64, gpu=None),
        ),
        schemas.ResourceTemplate(
            id="accelerated",
            name="Accelerated",
            description="Dual GPU configuration for large batch inference experiments.",
            resources=schemas.TemplateResources(cpu=16, memory_gb=128, gpu=2),
        ),
    ]
    templates.sort(key=lambda entry: entry.id != default_template)
    return templates


def _coerce_bool_like(value: object, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on", "supported", "active"}:
        return True
    if text in {"0", "false", "no", "off", "unsupported", "inactive", "deprecated"}:
        return False
    return default


def _normalise_text_sequence(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        return (text,) if text else ()
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        result: list[str] = []
        for entry in value:
            if isinstance(entry, str):
                text = entry.strip()
                if text:
                    result.append(text)
            elif isinstance(entry, (int, float)):
                result.append(str(entry))
        return tuple(result)
    return ()


def _coerce_optional_int(value: object) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _iter_capability_entries(value: object) -> Iterable[object]:
    if value is None:
        return ()
    if isinstance(value, Mapping):
        return tuple(value.values())
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        return tuple(value)
    return ()


@dataclass(frozen=True)
class ParsedModelCatalogConfiguration:
    """Container bundling parsed catalog metadata."""

    models: tuple[ModelCatalogEntrySettings, ...]
    families: tuple[ModelFamilySettings, ...]
    converters: tuple[ModelConverterSettings, ...]


_UNSUPPORTED_STATUSES = {"deprecated", "retired", "inactive"}


def _normalise_status(value: object) -> str:
    if value is None:
        return "production"
    if isinstance(value, str):
        text = value.strip()
    else:
        text = str(value).strip()
    if not text:
        return "production"
    lower = text.lower()
    alias_map = {
        "prod": "production",
        "ga": "production",
        "stable": "production",
        "active": "production",
        "supported": "production",
        "preview": "preview",
        "beta": "beta",
        "experimental": "experimental",
        "research": "experimental",
        "alpha": "experimental",
        "deprecated": "deprecated",
        "retired": "retired",
        "inactive": "inactive",
        "unsupported": "inactive",
    }
    return alias_map.get(lower, lower)


def _parse_model_catalog_entries(
    catalog_config: object,
    *,
    default_granularity: str,
    default_registry_name: str,
) -> tuple[ModelCatalogEntrySettings, ...]:
    if catalog_config is None:
        return ()

    if isinstance(catalog_config, Mapping):
        raw_entries = catalog_config.get("models")
        if raw_entries is None:
            return ()
    else:
        raw_entries = catalog_config

    if isinstance(raw_entries, (str, bytes)):
        raise ValueError("model_catalog configuration must be a sequence of mappings")
    if not isinstance(raw_entries, Iterable):
        raise ValueError("model_catalog configuration must be a sequence of mappings")

    entries: list[ModelCatalogEntrySettings] = []
    for index, raw_entry in enumerate(raw_entries):
        if not isinstance(raw_entry, Mapping):
            raise ValueError(
                f"model_catalog entry at index {index} must be a mapping",
            )

        key = str(
            raw_entry.get("key")
            or raw_entry.get("model_key")
            or raw_entry.get("id")
            or ""
        ).strip()
        if not key:
            raise ValueError(
                f"model_catalog entry at index {index} must define a non-empty 'key'",
            )

        display_value = raw_entry.get("display_name") or raw_entry.get("name") or key
        display_name = str(display_value).strip() or key
        family_value = raw_entry.get("family") or raw_entry.get("group") or "general"
        family = str(family_value).strip() or "general"
        granularity_value = (
            raw_entry.get("granularity")
            or raw_entry.get("timeframe")
            or raw_entry.get("required_granularity")
            or default_granularity
        )
        granularity = str(granularity_value).strip() or default_granularity

        status = _normalise_status(raw_entry.get("status") or raw_entry.get("lifecycle"))

        default_converter_value = (
            raw_entry.get("default_converter")
            or raw_entry.get("preferred_converter")
        )
        default_converter = (
            str(default_converter_value).strip()
            if isinstance(default_converter_value, str)
            and default_converter_value.strip()
            else None
        )

        documentation_value = (
            raw_entry.get("documentation")
            or raw_entry.get("documentation_url")
            or raw_entry.get("docs")
        )
        documentation_url = None
        if isinstance(documentation_value, str):
            documentation_url = documentation_value.strip() or None

        registry_value = (
            raw_entry.get("registry_model_name")
            or raw_entry.get("registry_name")
            or raw_entry.get("registry_model")
        )
        registry_model_name = None
        if registry_value is not None:
            registry_text = str(registry_value).strip()
            if registry_text:
                registry_model_name = registry_text

        supported_default = status not in _UNSUPPORTED_STATUSES
        supported = _coerce_bool_like(raw_entry.get("supported"), supported_default)
        if not supported and status not in _UNSUPPORTED_STATUSES:
            status = "inactive"

        capabilities: list[ModelCatalogCapabilitySettings] = []
        for cap_entry in _iter_capability_entries(raw_entry.get("capabilities")):
            if isinstance(cap_entry, Mapping):
                cap_key = str(cap_entry.get("key") or cap_entry.get("id") or "").strip()
                if not cap_key:
                    continue
                label_value = (
                    cap_entry.get("label")
                    or cap_entry.get("name")
                    or cap_key.replace("_", " ").title()
                )
                label = str(label_value).strip() or cap_key.replace("_", " ").title()
                description_value = cap_entry.get("description")
                description = (
                    str(description_value).strip()
                    if isinstance(description_value, str)
                    and description_value.strip()
                    else None
                )
                capabilities.append(
                    ModelCatalogCapabilitySettings(
                        key=cap_key,
                        label=label,
                        description=description,
                    )
                )
            elif isinstance(cap_entry, str):
                slug = cap_entry.strip()
                if slug:
                    label = slug.replace("_", " ").title()
                    capabilities.append(
                        ModelCatalogCapabilitySettings(key=slug, label=label)
                    )

        compatibility_mapping = raw_entry.get("compatibility")
        if isinstance(compatibility_mapping, Mapping):
            compat_timeframes = _normalise_text_sequence(
                compatibility_mapping.get("timeframes")
            )
            if not compat_timeframes:
                compat_timeframes = _normalise_text_sequence(
                    compatibility_mapping.get("granularities")
                )
            feature_modes = _normalise_text_sequence(
                compatibility_mapping.get("feature_modes")
                or compatibility_mapping.get("modes")
            )
            label_types = _normalise_text_sequence(
                compatibility_mapping.get("label_types")
                or compatibility_mapping.get("labels")
            )
            converters = _normalise_text_sequence(
                compatibility_mapping.get("supported_converters")
                or compatibility_mapping.get("converters")
            )
            notes_value = compatibility_mapping.get("notes")
        else:
            compat_timeframes = ()
            feature_modes = ()
            label_types = ()
            converters = ()
            notes_value = None
            compatibility_mapping = {}

        if not compat_timeframes:
            compat_timeframes = (granularity,)

        min_sequence = compatibility_mapping.get("min_sequence_length")
        if min_sequence is None:
            min_sequence = compatibility_mapping.get("min_sequence")
        min_sequence_length = _coerce_optional_int(min_sequence)

        notes = (
            str(notes_value).strip()
            if isinstance(notes_value, str) and notes_value.strip()
            else None
        )

        entries.append(
            ModelCatalogEntrySettings(
                key=key,
                display_name=display_name,
                family=family,
                granularity=granularity,
                status=status,
                default_converter=default_converter,
                documentation_url=documentation_url,
                supported=supported,
                capabilities=tuple(capabilities),
                compatibility=ModelCatalogCompatibilitySettings(
                    timeframes=tuple(compat_timeframes),
                    min_sequence_length=min_sequence_length,
                    feature_modes=tuple(feature_modes),
                    label_types=tuple(label_types),
                    supported_converters=tuple(converters),
                    notes=notes,
                ),
                registry_model_name=registry_model_name,
            )
        )

    return tuple(entries)


def _parse_model_family_entries(
    families_config: object,
) -> tuple[ModelFamilySettings, ...]:
    if families_config is None:
        return ()

    if isinstance(families_config, Mapping):
        raw_entries = (
            families_config.get("items")
            or families_config.get("families")
            or families_config
        )
        if isinstance(raw_entries, Mapping):
            entries_iterable = []
            for key, value in raw_entries.items():
                if isinstance(value, Mapping):
                    payload = dict(value)
                else:
                    payload = {"label": str(value)}
                payload.setdefault("key", key)
                entries_iterable.append(payload)
            raw_entries = entries_iterable
    else:
        raw_entries = families_config

    if isinstance(raw_entries, (str, bytes)):
        raise ValueError("model_catalog families must be a sequence of mappings")
    if not isinstance(raw_entries, Iterable):
        raise ValueError("model_catalog families must be a sequence of mappings")

    families: list[ModelFamilySettings] = []
    for index, raw_entry in enumerate(raw_entries):
        if not isinstance(raw_entry, Mapping):
            raise ValueError(
                f"model_catalog family entry at index {index} must be a mapping",
            )

        key = str(raw_entry.get("key") or raw_entry.get("id") or "").strip()
        if not key:
            raise ValueError(
                f"model_catalog family entry at index {index} must define a non-empty 'key'",
            )

        label_value = raw_entry.get("label") or raw_entry.get("name") or key
        label = str(label_value).strip() or key
        description_value = raw_entry.get("description")
        description = (
            str(description_value).strip()
            if isinstance(description_value, str) and description_value.strip()
            else None
        )

        default_converter_value = raw_entry.get("default_converter")
        if isinstance(default_converter_value, str):
            default_converter = default_converter_value.strip() or None
        else:
            default_converter = None

        converters = _normalise_text_sequence(raw_entry.get("converters"))

        families.append(
            ModelFamilySettings(
                key=key,
                label=label,
                description=description,
                default_converter=default_converter,
                converters=tuple(converters),
            )
        )

    return tuple(families)


def _parse_dataset_converter_entries(
    converters_config: object,
) -> tuple[ModelConverterSettings, ...]:
    if converters_config is None:
        return ()

    if isinstance(converters_config, Mapping):
        raw_entries = (
            converters_config.get("items")
            or converters_config.get("converters")
            or converters_config
        )
        if isinstance(raw_entries, Mapping):
            entries_iterable = []
            for key, value in raw_entries.items():
                if isinstance(value, Mapping):
                    payload = dict(value)
                else:
                    payload = {"label": str(value)}
                payload.setdefault("key", key)
                entries_iterable.append(payload)
            raw_entries = entries_iterable
    else:
        raw_entries = converters_config

    if isinstance(raw_entries, (str, bytes)):
        raise ValueError("model_catalog converters must be a sequence of mappings")
    if not isinstance(raw_entries, Iterable):
        raise ValueError("model_catalog converters must be a sequence of mappings")

    converters: list[ModelConverterSettings] = []
    for index, raw_entry in enumerate(raw_entries):
        if not isinstance(raw_entry, Mapping):
            raise ValueError(
                f"model_catalog converter entry at index {index} must be a mapping",
            )

        key = str(raw_entry.get("key") or raw_entry.get("id") or "").strip()
        if not key:
            raise ValueError(
                f"model_catalog converter entry at index {index} must define a non-empty 'key'",
            )

        label_value = raw_entry.get("label") or raw_entry.get("name") or key
        label = str(label_value).strip() or key
        description_value = raw_entry.get("description")
        description = (
            str(description_value).strip()
            if isinstance(description_value, str) and description_value.strip()
            else None
        )

        output_granularity_value = raw_entry.get("output_granularity")
        if isinstance(output_granularity_value, str):
            output_granularity = output_granularity_value.strip() or None
        else:
            output_granularity = None

        supported_granularities = _normalise_text_sequence(
            raw_entry.get("supported_granularities")
            or raw_entry.get("granularities")
        )

        converters.append(
            ModelConverterSettings(
                key=key,
                label=label,
                description=description,
                output_granularity=output_granularity,
                supported_granularities=tuple(supported_granularities),
            )
        )

    return tuple(converters)


def _parse_model_catalog_configuration(
    catalog_config: object,
    *,
    default_granularity: str,
    default_registry_name: str,
) -> ParsedModelCatalogConfiguration:
    if catalog_config is None:
        return ParsedModelCatalogConfiguration(models=(), families=(), converters=())

    if isinstance(catalog_config, Mapping):
        families_config = catalog_config.get("families")
        converters_config = catalog_config.get("converters")
    else:
        families_config = None
        converters_config = None

    families = _parse_model_family_entries(families_config)
    converters = _parse_dataset_converter_entries(converters_config)
    models = _parse_model_catalog_entries(
        catalog_config,
        default_granularity=default_granularity,
        default_registry_name=default_registry_name,
    )
    return ParsedModelCatalogConfiguration(
        models=models,
        families=families,
        converters=converters,
    )


class ModelCatalogError(Exception):
    """Raised when the model catalog cannot be assembled."""


class ModelCatalogService:
    """Service responsible for assembling catalog entries from configuration and registry data."""

    def __init__(self, settings: AiModelOpsSettings, registry: "TrendModelRegistry") -> None:
        self._settings = settings
        self._registry = registry

    def list_models(self) -> schemas.ModelCatalogResponse:
        models = [self._build_model(entry) for entry in self._settings.catalog_models]
        models.sort(key=lambda model: model.display_name.lower())
        converters = self._build_converters()
        return schemas.ModelCatalogResponse(models=models, total=len(models), converters=converters)

    def list_supported_models(self) -> schemas.ModelCatalogResponse:
        models = [
            self._build_model(entry)
            for entry in self._settings.catalog_models
            if entry.supported
        ]
        models.sort(key=lambda model: model.display_name.lower())
        converters = self._build_converters()
        return schemas.ModelCatalogResponse(models=models, total=len(models), converters=converters)

    def _build_model(self, entry: ModelCatalogEntrySettings) -> schemas.CatalogModel:
        capabilities = [
            schemas.ModelCapabilityTag(
                key=cap.key,
                label=cap.label,
                description=cap.description,
            )
            for cap in entry.capabilities
        ]
        timeframes = list(entry.compatibility.timeframes)
        if not timeframes:
            timeframes = [entry.granularity]
        compatibility = schemas.ModelCompatibility(
            timeframes=timeframes,
            min_sequence_length=entry.compatibility.min_sequence_length,
            feature_modes=list(entry.compatibility.feature_modes),
            label_types=list(entry.compatibility.label_types),
            supported_converters=list(entry.compatibility.supported_converters),
            notes=entry.compatibility.notes,
        )
        latest_training = self._resolve_latest_training(entry)
        return schemas.CatalogModel(
            key=entry.key,
            display_name=entry.display_name,
            family=entry.family,
            granularity=entry.granularity,
            status=entry.status,
            default_converter=entry.default_converter,
            supported=entry.supported,
            documentation_url=entry.documentation_url,
            capabilities=capabilities,
            compatibility=compatibility,
            latest_training=latest_training,
            registry_model_name=entry.registry_model_name,
        )

    def _build_converters(self) -> list[schemas.DatasetConverter]:
        converters = []
        if not self._settings.dataset_converters:
            return converters

        allowed_by_converter: dict[str, set[str]] = {}
        for family in self._settings.model_families:
            for converter_key in family.converters:
                allowed_by_converter.setdefault(converter_key, set()).add(family.key)

        for converter in self._settings.dataset_converters:
            allowed_families = sorted(allowed_by_converter.get(converter.key, set()))
            converters.append(
                schemas.DatasetConverter(
                    id=converter.key,
                    label=converter.label,
                    description=converter.description,
                    output_granularity=converter.output_granularity,
                    supported_granularities=list(converter.supported_granularities),
                    allowed_families=allowed_families,
                )
            )
        return converters

    def _resolve_latest_training(
        self, entry: ModelCatalogEntrySettings
    ) -> Optional[schemas.ModelLatestTraining]:
        model_name = entry.registry_model_name or entry.key
        try:
            versions = self._registry.list_versions(model_name)
        except Exception as exc:  # pragma: no cover - defensive guard around registry I/O
            raise ModelCatalogError(f"failed to read versions for '{model_name}'") from exc

        if not versions:
            return None

        latest = versions[-1]
        metadata_raw = latest.metadata if isinstance(latest.metadata, Mapping) else {}
        metadata = dict(metadata_raw)
        metrics_raw = latest.metrics if isinstance(latest.metrics, Mapping) else {}
        metrics: Dict[str, float] = {}
        for name, value in metrics_raw.items():
            try:
                metrics[name] = float(value)
            except (TypeError, ValueError):
                continue

        completed_at = self._parse_datetime(
            metadata.get("completed_at")
            or metadata.get("generated_at")
            or metadata.get("registered_at")
            or metadata.get("submitted_at")
        )
        status_value = metadata.get("status") or metadata.get("result") or metadata.get("state")
        status = (
            str(status_value).strip()
            if isinstance(status_value, str) and status_value.strip()
            else None
        )
        dataset_value = metadata.get("dataset_id") or metadata.get("dataset") or metadata.get("dataset_name")
        dataset_id = (
            str(dataset_value).strip()
            if isinstance(dataset_value, str) and dataset_value.strip()
            else None
        )
        converter_value = (
            metadata.get("preferred_converter")
            or metadata.get("default_converter")
            or metadata.get("converter_id")
            or metadata.get("converter")
        )
        preferred_converter = (
            str(converter_value).strip()
            if isinstance(converter_value, str) and converter_value.strip()
            else None
        )
        notes_value = metadata.get("notes") or metadata.get("comment")
        notes = (
            str(notes_value).strip()
            if isinstance(notes_value, str) and notes_value.strip()
            else None
        )
        artifact_value = (
            metadata.get("artifact_path")
            or metadata.get("artifact_uri")
            or metadata.get("artifact")
        )
        artifact_path = (
            str(artifact_value).strip()
            if isinstance(artifact_value, str) and artifact_value.strip()
            else None
        )

        return schemas.ModelLatestTraining(
            version=latest.version,
            job_id=latest.job_id,
            status=status,
            completed_at=completed_at,
            metrics=metrics,
            dataset_id=dataset_id,
            preferred_converter=preferred_converter,
            notes=notes,
            artifact_path=artifact_path,
        )

    @staticmethod
    def _parse_datetime(value: object) -> Optional[datetime]:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                return datetime.fromisoformat(text)
            except ValueError:
                return None
        return None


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


class SchedulerClient(Protocol):
    """Protocol representing the scheduler interface used by the API."""

    def submit_training_job(self, request: schemas.TrainingJobRequest) -> str:
        ...

    def submit_optimize_job(self, request: schemas.OptimizeJobRequest) -> str:
        ...

    def get_job(self, job_id: str) -> Optional[Mapping[str, Any]]:
        ...

    def iter_jobs(self) -> Iterable[Mapping[str, Any]]:
        ...


class CeleryScheduler:
    """Scheduler client that submits jobs to Celery queues."""

    def __init__(
        self,
        *,
        app,
        scheduler_settings: SchedulerSettings,
        event_publisher: StructuredEventPublisher,
    ) -> None:
        self._app = app
        self._scheduler_settings = scheduler_settings
        self._event_publisher = event_publisher
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._job_order: list[str] = []
        self._lock = RLock()

    def submit_training_job(self, request: schemas.TrainingJobRequest) -> str:
        job_id = str(uuid4())
        payload = request.model_dump()
        self._submit_job(
            job_id,
            payload,
            "training",
            self._scheduler_settings.train_queue,
            "ai_model_ops.run_training_job",
        )
        return job_id

    def submit_optimize_job(self, request: schemas.OptimizeJobRequest) -> str:
        job_id = str(uuid4())
        payload = request.model_dump()
        self._submit_job(
            job_id,
            payload,
            "optimize",
            self._scheduler_settings.optimize_queue,
            "ai_model_ops.run_optimize_job",
        )
        return job_id

    def _submit_job(
        self,
        job_id: str,
        payload: Mapping[str, Any],
        job_type: str,
        queue: str,
        task_name: str,
    ) -> None:
        self._app.send_task(task_name, args=[job_id, payload], queue=queue, task_id=job_id)
        with self._lock:
            self._jobs[job_id] = {
                "id": job_id,
                "type": job_type,
                "status": "pending",
                "request": dict(payload),
                "submitted_at": datetime.now(UTC),
            }
            self._job_order.append(job_id)
        self._event_publisher.publish_progress(
            job_id,
            stage="submission",
            status="accepted",
            job_type=job_type,
        )

    def get_job(self, job_id: str) -> Optional[Mapping[str, Any]]:
        result = self._app.AsyncResult(job_id)
        job = self._jobs.get(job_id)
        if job is None and result.state == "PENDING":
            return None
        if job is None:
            job = {
                "id": job_id,
                "type": "training",
                "status": "pending",
                "request": None,
                "submitted_at": None,
            }
        updated = dict(job)
        updated["status"] = self._map_state(result.state)
        return updated

    def iter_jobs(self) -> Iterable[Mapping[str, Any]]:
        with self._lock:
            ordered = [self._jobs.get(job_id) for job_id in reversed(self._job_order)]
        results = []
        for job in ordered:
            if not job:
                continue
            result = self._app.AsyncResult(job["id"])
            updated = dict(job)
            updated["status"] = self._map_state(result.state)
            results.append(updated)
        return tuple(results)

    def _map_state(self, state: str) -> str:
        mapping = {
            "PENDING": "pending",
            "RECEIVED": "running",
            "STARTED": "running",
            "RETRY": "running",
            "SUCCESS": "completed",
            "FAILURE": "failed",
            "REVOKED": "failed",
        }
        return mapping.get(state, "pending")


@dataclass(frozen=True)
class _Container:
    settings: AiModelOpsSettings
    scheduler: SchedulerClient
    registry: "TrendModelRegistry"
    event_publisher: StructuredEventPublisher
    news_catalog: NewsModelCatalog
    news_bridge: NewsActivationBridge
    resource_templates: ResourceTemplateRepository
    trend_registry: "TrendModelRegistry"
    model_catalog_service: ModelCatalogService


def _resolve_ai_model_ops_config_path() -> Path:
    config_env = os.getenv("AI_MODEL_OPS_CONFIG")
    if config_env:
        config_path = Path(config_env)
        if not config_path.is_absolute():
            return (Path.cwd() / config_path).resolve()
        return config_path
    return Path(__file__).resolve().parents[2] / "config" / "ai_model_ops.yml"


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


def _load_ai_model_ops_config() -> Mapping[str, Any]:
    if not os.getenv("AI_MODEL_OPS_CONFIG"):
        return {}
    config_path = _resolve_ai_model_ops_config_path()
    if config_path.exists():
        return _load_settings_from_file(config_path)
    return {}


def _build_settings() -> AiModelOpsSettings:
    file_data = _load_ai_model_ops_config()

    data_config = file_data.get("data", {})
    if not isinstance(data_config, Mapping):
        raise ValueError("data section in ai_model_ops.yml must be a mapping if provided")

    model_registry_config = file_data.get("registry", {})
    if not isinstance(model_registry_config, Mapping):
        raise ValueError("registry section in ai_model_ops.yml must be a mapping if provided")

    news_config = file_data.get("news_integration", {})
    if not isinstance(news_config, Mapping):
        raise ValueError("news_integration section in ai_model_ops.yml must be a mapping if provided")

    service_registry_config = file_data.get("service_registry", {})
    if service_registry_config and not isinstance(service_registry_config, Mapping):
        raise ValueError(
            "service_registry section in ai_model_ops.yml must be a mapping if provided"
        )

    integration_path_env = os.getenv("AI_MODEL_OPS_INTEGRATION_CONFIG")
    if integration_path_env:
        integration_path = Path(integration_path_env)
        if not integration_path.is_absolute():
            integration_path = (Path.cwd() / integration_path).resolve()
        if integration_path.exists():
            integration_data = _load_settings_from_file(integration_path)
        else:
            integration_data = {}
    else:
        integration_data = {}

    fusion_config = integration_data.get("fusion", {})
    if fusion_config and not isinstance(fusion_config, Mapping):
        raise ValueError("fusion section in integration.yml must be a mapping if provided")

    def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
        return max(minimum, min(maximum, value))

    def _env(name: str) -> Optional[str]:
        value = os.getenv(name)
        if value is None:
            return None
        stripped = value.strip()
        return stripped if stripped else ""

    def _coerce_bool(value: object, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if not text:
            return default
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
        return default

    def _coerce_int(value: object, default: int) -> int:
        if value is None:
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            try:
                return int(str(value).strip())
            except (TypeError, ValueError):
                return default

    def _coerce_float(value: object, default: float) -> float:
        if value is None:
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            try:
                return float(str(value).strip())
            except (TypeError, ValueError):
                return default

    env_fusion_enabled = _env("AI_MODEL_OPS_FUSION_ENABLED")
    env_fusion_strategy = _env("AI_MODEL_OPS_FUSION_DEFAULT_STRATEGY")
    env_fusion_confidence = _env("AI_MODEL_OPS_FUSION_CONFIDENCE_THRESHOLD")
    env_fusion_news_weight = _env("AI_MODEL_OPS_FUSION_NEWS_WEIGHT")
    env_fusion_news_model_version = _env("AI_MODEL_OPS_FUSION_NEWS_MODEL_VERSION")
    env_fusion_signal_cache_path = _env("AI_MODEL_OPS_FUSION_SIGNAL_CACHE_PATH")

    try:
        strategy_value = (
            env_fusion_strategy
            or fusion_config.get("default_strategy", FusionDefaults().strategy.value)
        )
        strategy = schemas.FusionStrategy(strategy_value)
    except (KeyError, ValueError):
        strategy = FusionDefaults().strategy

    try:
        confidence_threshold = float(
            env_fusion_confidence
            if env_fusion_confidence is not None
            else fusion_config.get("confidence_threshold", 0.6)
        )
    except (TypeError, ValueError):
        confidence_threshold = 0.6

    try:
        news_weight = float(
            env_fusion_news_weight
            if env_fusion_news_weight is not None
            else fusion_config.get("news_weight", 0.5)
        )
    except (TypeError, ValueError):
        news_weight = 0.5

    fusion_defaults = FusionDefaults(
        enabled=_coerce_bool(env_fusion_enabled, bool(fusion_config.get("enabled", False))),
        strategy=strategy,
        confidence_threshold=_clamp(confidence_threshold),
        news_weight=_clamp(news_weight),
        news_model_version=env_fusion_news_model_version or fusion_config.get("news_model_version"),
        signal_cache_path=(
            env_fusion_signal_cache_path
            or fusion_config.get("signal_cache_path", "data/cache/news_signals.json")
        ),
    )

    service_registry_defaults = ServiceRegistrySettings()
    file_registry_enabled = service_registry_config.get(
        "enabled", service_registry_defaults.enabled
    )
    file_registry_name = service_registry_config.get("name", service_registry_defaults.name)
    file_registry_scheme = service_registry_config.get(
        "scheme", service_registry_defaults.scheme
    )
    file_registry_host = service_registry_config.get("host", service_registry_defaults.host)
    file_registry_port = service_registry_config.get("port", service_registry_defaults.port)
    file_registry_remote_ip = service_registry_config.get(
        "remote_ip", service_registry_defaults.remote_ip
    )
    file_registry_url = service_registry_config.get("url", service_registry_defaults.url)
    file_registry_key = service_registry_config.get("key", service_registry_defaults.key)
    file_registry_heartbeat = service_registry_config.get(
        "heartbeat", service_registry_defaults.heartbeat
    )
    file_registry_attempts = service_registry_config.get(
        "registration_attempts", service_registry_defaults.registration_attempts
    )
    file_registry_restart_mode = service_registry_config.get(
        "restart_mode", service_registry_defaults.restart_mode
    )
    file_registry_container = service_registry_config.get(
        "docker_container", service_registry_defaults.docker_container
    )
    file_registry_host_container = service_registry_config.get(
        "docker_host", service_registry_defaults.docker_host
    )

    env_registry_enabled = _env("AI_MODEL_OPS_SERVICE_REGISTRY_ENABLED")
    env_registry_name = _env("AI_MODEL_OPS_SERVICE_REGISTRY_NAME")
    env_registry_scheme = _env("AI_MODEL_OPS_SERVICE_REGISTRY_SCHEME")
    env_registry_host = _env("AI_MODEL_OPS_SERVICE_REGISTRY_HOST")
    env_registry_remote_ip = _env("AI_MODEL_OPS_SERVICE_REGISTRY_REMOTE_IP")
    env_registry_port = _env("AI_MODEL_OPS_SERVICE_REGISTRY_PORT")
    env_registry_url = _env("AI_MODEL_OPS_SERVICE_REGISTRY_URL")
    env_registry_key = _env("AI_MODEL_OPS_SERVICE_REGISTRY_KEY")
    env_registry_heartbeat = _env("AI_MODEL_OPS_SERVICE_REGISTRY_HEARTBEAT")
    env_registry_attempts = _env("AI_MODEL_OPS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS")
    env_registry_restart_mode = _env("AI_MODEL_OPS_SERVICE_REGISTRY_RESTART_MODE")
    env_registry_container = _env("AI_MODEL_OPS_SERVICE_REGISTRY_DOCKER_CONTAINER")
    env_registry_host_container = _env("AI_MODEL_OPS_SERVICE_REGISTRY_DOCKER_HOST")

    env_shared_remote_ip = _env("SERVICE_REMOTE_IP") or _env("REMOTE_IP")

    env_templates_path = _env("AI_MODEL_OPS_RESOURCE_TEMPLATES_PATH")
    file_templates_path = file_data.get("resource_templates_path")
    if not isinstance(file_templates_path, str):
        file_templates_path = None

    service_registry = ServiceRegistrySettings(
        enabled=_coerce_bool(env_registry_enabled, _coerce_bool(file_registry_enabled, True)),
        name=(env_registry_name or file_registry_name or service_registry_defaults.name),
        scheme=(env_registry_scheme or file_registry_scheme or service_registry_defaults.scheme),
        host=(env_registry_host or file_registry_host or service_registry_defaults.host),
        remote_ip=(
            env_registry_remote_ip
            or env_shared_remote_ip
            or file_registry_remote_ip
            or service_registry_defaults.remote_ip
        ),
        port=_coerce_int(
            env_registry_port,
            _coerce_int(file_registry_port, service_registry_defaults.port),
        ),
        url=(env_registry_url or file_registry_url or None) or None,
        key=(env_registry_key or file_registry_key or service_registry_defaults.key),
        heartbeat=_coerce_float(
            env_registry_heartbeat,
            _coerce_float(file_registry_heartbeat, service_registry_defaults.heartbeat),
        ),
        registration_attempts=_coerce_int(
            env_registry_attempts,
            _coerce_int(
                file_registry_attempts, service_registry_defaults.registration_attempts
            ),
        ),
        restart_mode=(env_registry_restart_mode or file_registry_restart_mode or None) or None,
        docker_container=(env_registry_container or file_registry_container or None) or None,
        docker_host=(env_registry_host_container or file_registry_host_container or None) or None,
    )

    resource_templates_path = (
        env_templates_path
        or file_templates_path
        or "data/ai_model_ops/resource_templates.json"
    )

    artifact_base_path_config = file_data.get("artifact_base_path")
    if not isinstance(artifact_base_path_config, str):
        artifact_base_path_config = None
    env_artifact_base_path = _env("AI_MODEL_OPS_ARTIFACT_BASE_PATH")
    env_namespace = _env("AI_MODEL_OPS_NAMESPACE")
    env_progress_channel = _env("AI_MODEL_OPS_PROGRESS_CHANNEL")
    env_result_channel = _env("AI_MODEL_OPS_RESULT_CHANNEL")
    env_activation_channel = _env("AI_MODEL_OPS_ACTIVATION_CHANNEL")
    env_default_resource_template = _env("AI_MODEL_OPS_DEFAULT_RESOURCE_TEMPLATE")
    env_default_hyperparam_algorithm = _env("AI_MODEL_OPS_DEFAULT_HYPERPARAM_ALGORITHM")
    env_data_cache_path = _env("AI_MODEL_OPS_DATA_CACHE_PATH")
    env_data_default_symbol = _env("AI_MODEL_OPS_DATA_DEFAULT_SYMBOL")
    env_data_default_interval = _env("AI_MODEL_OPS_DATA_DEFAULT_INTERVAL")
    env_data_sequence_length = _env("AI_MODEL_OPS_DATA_SEQUENCE_LENGTH")
    env_registry_tracking_uri = _env("AI_MODEL_OPS_REGISTRY_TRACKING_URI")
    env_registry_uri = _env("AI_MODEL_OPS_REGISTRY_URI")
    env_registry_model_name = _env("AI_MODEL_OPS_REGISTRY_MODEL_NAME")
    env_news_activation_channel = _env("AI_MODEL_OPS_NEWS_ACTIVATION_CHANNEL")
    env_news_default_latency = _env("AI_MODEL_OPS_NEWS_DEFAULT_LATENCY_MS")
    env_news_label_template = _env("AI_MODEL_OPS_NEWS_LABEL_TEMPLATE")
    artifact_base_path = (
        env_artifact_base_path or artifact_base_path_config or "data/artifacts"
    )

    data_settings = DataSettings(
        cache_path=env_data_cache_path or data_config.get("cache_path", "data/cache/trend"),
        default_symbol=env_data_default_symbol or data_config.get("default_symbol", "BTC-USDT"),
        default_interval=env_data_default_interval or data_config.get("default_interval", "1h"),
        sequence_length=_coerce_int(
            env_data_sequence_length,
            _coerce_int(data_config.get("sequence_length", 256), 256),
        ),
    )

    registry_settings = RegistrySettings(
        tracking_uri=env_registry_tracking_uri
        or model_registry_config.get("tracking_uri", "file:mlruns"),
        registry_uri=env_registry_uri or model_registry_config.get("registry_uri", "file:mlruns"),
        model_name=env_registry_model_name
        or model_registry_config.get("model_name", "trend_probability"),
    )

    env_catalog_json = os.getenv("AI_MODEL_OPS_MODEL_CATALOG")
    if env_catalog_json:
        try:
            catalog_config = json.loads(env_catalog_json)
        except json.JSONDecodeError as exc:  # pragma: no cover - input validation
            raise ValueError("AI_MODEL_OPS_MODEL_CATALOG must contain valid JSON") from exc
    else:
        catalog_config = file_data.get("model_catalog")
        if catalog_config is None:
            catalog_path = (
                Path(__file__).resolve().parents[2]
                / "config"
                / "models"
                / "model_catalog.yaml"
            )
            if catalog_path.exists():
                catalog_config = _load_settings_from_file(catalog_path)

    parsed_catalog = _parse_model_catalog_configuration(
        catalog_config,
        default_granularity=data_settings.default_interval,
        default_registry_name=registry_settings.model_name,
    )

    settings_data = {
        "namespace": env_namespace or file_data.get("namespace", "ai_model_ops"),
        "progress_channel": env_progress_channel
        or file_data.get("progress_channel", "ai_model_ops.progress"),
        "result_channel": env_result_channel
        or file_data.get("result_channel", "ai_model_ops.result"),
        "activation_channel": env_activation_channel
        or file_data.get("activation_channel", "ai_model_ops.model.activated"),
        "artifact_base_path": artifact_base_path,
        "default_resource_template": env_default_resource_template
        or file_data.get("default_resource_template", "standard-gpu"),
        "default_hyperparam_algorithm": env_default_hyperparam_algorithm
        or file_data.get("default_hyperparam_algorithm", "bayesian"),
        "resource_templates_path": resource_templates_path,
        "model_catalog": parsed_catalog.models,
        "model_families": parsed_catalog.families,
        "dataset_converters": parsed_catalog.converters,
        "data": data_settings,
        "registry": registry_settings,
        "news_integration": NewsIntegrationSettings(
            activation_channel=env_news_activation_channel
            or news_config.get("activation_channel", "news_service.model.activated"),
            default_latency_ms=_coerce_int(
                env_news_default_latency,
                _coerce_int(news_config.get("default_latency_ms", 250), 250),
            ),
            label_template=env_news_label_template
            or news_config.get(
                "label_template",
                "{version} · range={score_min}-{score_max} · dim={embedding_dimension}",
            ),
        ),
        "integration": IntegrationSettings(fusion=fusion_defaults),
        "service_registry": service_registry,
    }
    return AiModelOpsSettings(**settings_data)


def _resolve_scheduler_backend(config_data: Mapping[str, Any]) -> str:
    env_backend = os.getenv("AI_MODEL_OPS_SCHEDULER")
    if env_backend:
        return env_backend.strip().lower()
    scheduler_config = config_data.get("scheduler", {}) if isinstance(config_data, Mapping) else {}
    backend = None
    if isinstance(scheduler_config, Mapping):
        backend = scheduler_config.get("backend") or scheduler_config.get("mode") or scheduler_config.get("scheduler")
    if isinstance(backend, str) and backend.strip():
        return backend.strip().lower()
    return "celery"


@lru_cache()
def _get_container() -> _Container:
    config_data = _load_ai_model_ops_config()
    settings = _build_settings()
    in_memory_backend = InMemoryEventPublisher()
    event_backend = in_memory_backend
    redis_manager = _resolve_redis_manager(os.environ)
    if redis_manager is not None:
        pubsub = PubSubChannel(redis_manager)
        event_backend = FanoutEventPublisher(
            (in_memory_backend, RedisEventPublisher(pubsub)),
            history_backend=in_memory_backend,
        )
    event_publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=event_backend,
    )
    scheduler_backend = _resolve_scheduler_backend(config_data)
    from .scheduler.config import SchedulerSettings
    scheduler_settings = SchedulerSettings.from_mapping(config_data)
    if scheduler_backend == "celery":
        from .scheduler.celery_app import create_celery_app
        scheduler_app = create_celery_app(scheduler_settings)
        scheduler = CeleryScheduler(
            app=scheduler_app,
            scheduler_settings=scheduler_settings,
            event_publisher=event_publisher,
        )
    elif scheduler_backend in {"memory", "inmemory", "in_memory"}:
        scheduler = InMemoryScheduler(event_publisher, settings)
    else:
        raise ValueError(f"Unsupported AI Model Ops scheduler backend: {scheduler_backend}")
    news_catalog = NewsModelCatalog()
    news_bridge = NewsActivationBridge(news_catalog, settings.news_integration.activation_channel)
    templates_path = _resolve_templates_path(settings.resource_templates_path)
    template_repository = ResourceTemplateRepository(
        templates_path,
        default_template=settings.default_resource_template,
        seed_templates=_default_resource_template_seeds(settings.default_resource_template),
    )
    from src.ai.trend_probability.registry import TrendModelRegistry as _TrendModelRegistry

    trend_registry = _TrendModelRegistry.from_settings(settings)
    registry = trend_registry
    model_catalog_service = ModelCatalogService(settings=settings, registry=trend_registry)
    return _Container(
        settings=settings,
        scheduler=scheduler,
        registry=registry,
        event_publisher=event_publisher,
        news_catalog=news_catalog,
        news_bridge=news_bridge,
        resource_templates=template_repository,
        trend_registry=trend_registry,
        model_catalog_service=model_catalog_service,
    )


def get_settings() -> AiModelOpsSettings:
    return _get_container().settings


def get_scheduler() -> SchedulerClient:
    return _get_container().scheduler


def get_event_publisher() -> StructuredEventPublisher:
    return _get_container().event_publisher


def get_model_registry() -> "TrendModelRegistry":
    return _get_container().registry


def get_news_model_catalog() -> NewsModelCatalog:
    return _get_container().news_catalog


def get_news_activation_bridge() -> NewsActivationBridge:
    return _get_container().news_bridge


def get_resource_template_repository() -> ResourceTemplateRepository:
    return _get_container().resource_templates


def get_trend_model_registry() -> "TrendModelRegistry":
    return _get_container().trend_registry


def get_model_catalog_service() -> ModelCatalogService:
    return _get_container().model_catalog_service


SettingsDependency = Depends(get_settings)
SchedulerDependency = Depends(get_scheduler)
EventPublisherDependency = Depends(get_event_publisher)
ModelRegistryDependency = Depends(get_model_registry)
NewsCatalogDependency = Depends(get_news_model_catalog)
NewsActivationBridgeDependency = Depends(get_news_activation_bridge)
ResourceTemplateRepositoryDependency = Depends(get_resource_template_repository)
TrendModelRegistryDependency = Depends(get_trend_model_registry)
ModelCatalogServiceDependency = Depends(get_model_catalog_service)
