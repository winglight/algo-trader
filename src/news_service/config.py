"""Configuration loading for the news sentiment service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Mapping, Optional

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
    trade_signal_channel: str = "news_service.trade_signals"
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
class ServiceRegistrySettings:
    """Registration settings for service discovery."""

    enabled: bool = True
    name: str = "news-service"
    scheme: str = "http"
    host: str = "127.0.0.1"
    remote_ip: Optional[str] = None
    port: int = 8107
    url: Optional[str] = None
    key: str = "services:registry"
    heartbeat: float = 30.0
    registration_attempts: int = 10
    restart_mode: Optional[str] = None
    docker_container: Optional[str] = None
    docker_host: Optional[str] = None


@dataclass(frozen=True)
class MarketDataClientSettings:
    """Settings for the market data service HTTP client."""

    url: Optional[str] = None
    timeout_seconds: float = 5.0


@dataclass(frozen=True)
class NewsLlmSchedulerSettings:
    """Settings for automated News LLM scheduling."""

    enabled: bool = True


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
    service_registry: ServiceRegistrySettings = ServiceRegistrySettings()
    market_data: MarketDataClientSettings = MarketDataClientSettings()
    news_llm_scheduler: NewsLlmSchedulerSettings = NewsLlmSchedulerSettings()


def _load_yaml(path: Path) -> Mapping[str, object]:
    if yaml is None:
        return {}

    with path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}

    if not isinstance(payload, Mapping):
        raise ValueError("news_service.yml must contain a mapping at the top level")

    return payload


def _build_settings_from_mapping(
    data: Mapping[str, object],
    *,
    env: Mapping[str, str] | None = None,
) -> NewsServiceSettings:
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
        trade_signal_channel=str(
            publisher_section.get("trade_signal_channel", "news_service.trade_signals")
        ),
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

    service_registry_section = (
        data.get("service_registry", {})
        if isinstance(data.get("service_registry"), Mapping)
        else {}
    )

    env_map = env or os.environ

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

    defaults = ServiceRegistrySettings()
    registry_enabled = _coerce_bool(
        env_map.get("NEWS_SERVICE_REGISTRY_ENABLED"),
        _coerce_bool(service_registry_section.get("enabled"), defaults.enabled),
    )
    registry_name = env_map.get("NEWS_SERVICE_REGISTRY_NAME") or service_registry_section.get(
        "name", defaults.name
    )
    registry_scheme = env_map.get("NEWS_SERVICE_REGISTRY_SCHEME") or service_registry_section.get(
        "scheme", defaults.scheme
    )
    registry_host = env_map.get("NEWS_SERVICE_REGISTRY_HOST") or service_registry_section.get(
        "host", defaults.host
    )
    registry_remote_ip = (
        env_map.get("NEWS_SERVICE_SERVICE_REGISTRY_REMOTE_IP")
        or env_map.get("NEWS_SERVICE_REGISTRY_REMOTE_IP")
    )
    if registry_remote_ip is None:
        registry_remote_ip = (
            env_map.get("SERVICE_REMOTE_IP")
            or env_map.get("REMOTE_IP")
            or service_registry_section.get("remote_ip")
            or defaults.remote_ip
        )
    if registry_remote_ip is not None:
        registry_remote_ip = str(registry_remote_ip).strip()
    registry_port = _coerce_int(
        env_map.get("NEWS_SERVICE_REGISTRY_PORT"),
        _coerce_int(service_registry_section.get("port"), defaults.port),
    )
    registry_url = env_map.get("NEWS_SERVICE_REGISTRY_URL")
    if registry_url is None:
        registry_url = service_registry_section.get("url") or defaults.url
    if registry_url is not None:
        registry_url = str(registry_url).strip()
    registry_key = env_map.get("NEWS_SERVICE_REGISTRY_KEY") or service_registry_section.get(
        "key", defaults.key
    )
    registry_heartbeat = _coerce_float(
        env_map.get("NEWS_SERVICE_REGISTRY_HEARTBEAT"),
        _coerce_float(service_registry_section.get("heartbeat"), defaults.heartbeat),
    )
    registry_attempts = _coerce_int(
        env_map.get("NEWS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"),
        _coerce_int(
            service_registry_section.get("registration_attempts"),
            defaults.registration_attempts,
        ),
    )
    registry_restart_mode = env_map.get("NEWS_SERVICE_REGISTRY_RESTART_MODE")
    if registry_restart_mode is None:
        registry_restart_mode = service_registry_section.get("restart_mode") or defaults.restart_mode
    if registry_restart_mode is not None:
        registry_restart_mode = str(registry_restart_mode).strip()
    registry_container = env_map.get("NEWS_SERVICE_REGISTRY_DOCKER_CONTAINER")
    if registry_container is None:
        registry_container = (
            service_registry_section.get("docker_container") or defaults.docker_container
        )
    if registry_container is not None:
        registry_container = str(registry_container).strip()
    registry_docker_host = env_map.get("NEWS_SERVICE_REGISTRY_DOCKER_HOST")
    if registry_docker_host is None:
        registry_docker_host = service_registry_section.get("docker_host") or defaults.docker_host
    if registry_docker_host is not None:
        registry_docker_host = str(registry_docker_host).strip()

    service_registry = ServiceRegistrySettings(
        enabled=registry_enabled,
        name=str(registry_name or defaults.name),
        scheme=str(registry_scheme or defaults.scheme),
        host=str(registry_host or defaults.host),
        remote_ip=(registry_remote_ip or None) or None,
        port=registry_port,
        url=(registry_url or None) or None,
        key=str(registry_key or defaults.key),
        heartbeat=registry_heartbeat,
        registration_attempts=registry_attempts,
        restart_mode=(registry_restart_mode or None) or None,
        docker_container=(registry_container or None) or None,
        docker_host=(registry_docker_host or None) or None,
    )

    market_section = (
        data.get("market_data", {}) if isinstance(data.get("market_data"), Mapping) else {}
    )
    market_url = env_map.get("NEWS_SERVICE_MARKET_DATA_URL")
    if market_url is None:
        market_url = env_map.get("MARKET_DATA_SERVICE_URL")
    if market_url is None:
        market_url = market_section.get("url")
    if market_url is not None:
        market_url = str(market_url).strip() or None
    timeout_seconds = _coerce_float(
        env_map.get("NEWS_SERVICE_MARKET_DATA_TIMEOUT_SECONDS"),
        _coerce_float(market_section.get("timeout_seconds"), 5.0),
    )
    market_data = MarketDataClientSettings(
        url=market_url or None,
        timeout_seconds=timeout_seconds,
    )

    scheduler_section = (
        data.get("news_llm_scheduler", {})
        if isinstance(data.get("news_llm_scheduler"), Mapping)
        else {}
    )
    scheduler_enabled = _coerce_bool(
        env_map.get("NEWS_SERVICE_NEWS_LLM_SCHEDULER_ENABLED"),
        _coerce_bool(scheduler_section.get("enabled"), NewsLlmSchedulerSettings().enabled),
    )
    news_llm_scheduler = NewsLlmSchedulerSettings(enabled=scheduler_enabled)

    return NewsServiceSettings(
        namespace=str(data.get("namespace", "news_service")),
        api_prefix=str(data.get("api_prefix", "/news-service")),
        default_model_version=str(data.get("default_model_version", "v0")),
        ingestion=ingestion_settings,
        publisher=publisher_settings,
        inference=inference_settings,
        model_registry_path=str(data.get("model_registry_path", "data/models/news")),
        service_registry=service_registry,
        market_data=market_data,
        news_llm_scheduler=news_llm_scheduler,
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

    env_map = dict(os.environ)

    return _build_settings_from_mapping(raw, env=env_map)


__all__ = [
    "NewsServiceSettings",
    "SourceSettings",
    "IngestionSettings",
    "PublisherSettings",
    "CacheSettings",
    "InferenceSettings",
    "ServiceRegistrySettings",
    "MarketDataClientSettings",
    "NewsLlmSchedulerSettings",
    "load_settings",
]
