"""Configuration loading for the news sentiment service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Mapping

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]


@dataclass(frozen=True)
class SourceSettings:
    """Definition of an individual news ingestion source."""

    name: str
    interval_seconds: int = 300
    enabled: bool = True


@dataclass(frozen=True)
class IngestionSettings:
    """Settings used by the news ingestor background worker."""

    cache_path: str = "data/cache/news"
    batch_size: int = 50
    sources: tuple[SourceSettings, ...] = (SourceSettings(name="mock-feed"),)

    def enabled_sources(self) -> Iterable[SourceSettings]:
        """Return the subset of configured sources that are enabled."""

        return tuple(source for source in self.sources if source.enabled)


@dataclass(frozen=True)
class PublisherSettings:
    """Settings related to publishing real-time sentiment signals."""

    signal_channel: str = "news_service.signals"
    event_ttl_seconds: int = 3600


@dataclass(frozen=True)
class CacheSettings:
    """Cache tuning parameters used by the inference layer."""

    ttl_seconds: int = 900
    max_items: int = 200


@dataclass(frozen=True)
class InferenceSettings:
    """Settings controlling the inference and caching behaviour."""

    cache: CacheSettings = CacheSettings()
    default_limit: int = 50
    activation_channel: str = "news_service.model.activated"


@dataclass(frozen=True)
class NewsServiceSettings:
    """Aggregated settings used throughout the news service."""

    namespace: str = "news_service"
    api_prefix: str = "/news-service"
    default_model_version: str = "v0"
    ingestion: IngestionSettings = IngestionSettings()
    publisher: PublisherSettings = PublisherSettings()
    inference: InferenceSettings = InferenceSettings()
    model_registry_path: str = "data/models/news"


def _load_yaml(path: Path) -> Mapping[str, object]:
    if yaml is None:
        return {}

    with path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}

    if not isinstance(payload, Mapping):
        raise ValueError("news_service.yml must contain a mapping at the top level")

    return payload


def _build_settings_from_mapping(data: Mapping[str, object]) -> NewsServiceSettings:
    ingestion_section = data.get("ingestion", {}) if isinstance(data.get("ingestion"), Mapping) else {}
    sources_section = ingestion_section.get("sources", []) if isinstance(ingestion_section, Mapping) else []

    sources: list[SourceSettings] = []
    if isinstance(sources_section, Iterable):
        for raw in sources_section:
            if not isinstance(raw, Mapping):
                continue
            name = str(raw.get("name", "source"))
            interval = int(raw.get("interval_seconds", 300))
            enabled = bool(raw.get("enabled", True))
            sources.append(SourceSettings(name=name, interval_seconds=interval, enabled=enabled))

    ingestion_settings = IngestionSettings(
        cache_path=str(ingestion_section.get("cache_path", "data/cache/news")),
        batch_size=int(ingestion_section.get("batch_size", 50)),
        sources=tuple(sources) if sources else IngestionSettings().sources,
    )

    publisher_section = data.get("publisher", {}) if isinstance(data.get("publisher"), Mapping) else {}
    publisher_settings = PublisherSettings(
        signal_channel=str(publisher_section.get("signal_channel", "news_service.signals")),
        event_ttl_seconds=int(publisher_section.get("event_ttl_seconds", 3600)),
    )

    inference_section = data.get("inference", {}) if isinstance(data.get("inference"), Mapping) else {}
    cache_section = inference_section.get("cache", {}) if isinstance(inference_section, Mapping) else {}
    cache_settings = CacheSettings(
        ttl_seconds=int(cache_section.get("ttl_seconds", 900)),
        max_items=int(cache_section.get("max_items", 200)),
    )
    inference_settings = InferenceSettings(
        cache=cache_settings,
        default_limit=int(inference_section.get("default_limit", 50)),
        activation_channel=str(
            inference_section.get("activation_channel", "news_service.model.activated")
        ),
    )

    return NewsServiceSettings(
        namespace=str(data.get("namespace", "news_service")),
        api_prefix=str(data.get("api_prefix", "/news-service")),
        default_model_version=str(data.get("default_model_version", "v0")),
        ingestion=ingestion_settings,
        publisher=publisher_settings,
        inference=inference_settings,
        model_registry_path=str(data.get("model_registry_path", "data/models/news")),
    )


@lru_cache()
def load_settings() -> NewsServiceSettings:
    """Load news service settings from ``config/news_service.yml`` if available."""

    config_env = os.getenv("NEWS_SERVICE_CONFIG")
    if config_env:
        config_path = Path(config_env)
        if not config_path.is_absolute():
            config_path = (Path.cwd() / config_path).resolve()
    else:
        config_path = Path(__file__).resolve().parents[2] / "config" / "news_service.yml"

    if config_path.exists():
        raw = _load_yaml(config_path)
    else:
        raw = {}

    return _build_settings_from_mapping(raw)


__all__ = [
    "NewsServiceSettings",
    "SourceSettings",
    "IngestionSettings",
    "PublisherSettings",
    "CacheSettings",
    "InferenceSettings",
    "load_settings",
]
