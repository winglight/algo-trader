"""Configuration loading for the news sentiment service."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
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

    source_id: str
    type: str = "mock"
    schedule: Mapping[str, object] = field(default_factory=dict)
    params: Mapping[str, object] = field(default_factory=dict)
    runtime_status: Mapping[str, object] = field(default_factory=dict)
    interval_seconds: int = 300
    enabled: bool = True
    name: str | None = None

    @property
    def source_name(self) -> str:
        return self.name or self.source_id


@dataclass(frozen=True)
class IngestionSettings:
    """Settings used by the news ingestor background worker."""

    cache_path: str = "data/news"
    batch_size: int = 50
    retention_days: int = 7
    sources: tuple[SourceSettings, ...] = ()
    crawler_enabled: bool = True
    crawler_headless: bool = True
    request_timeout_seconds: float = 8.0
    max_concurrency: int = 4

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
    cors_enabled: bool = True
    cors_allow_origins: tuple[str, ...] = (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5183",
        "http://127.0.0.1:5183",
    )
    cors_allow_methods: tuple[str, ...] = (
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "OPTIONS",
    )
    cors_allow_headers: tuple[str, ...] = ("*",)
    cors_allow_credentials: bool = True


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

    publisher_section = data.get("publisher", {}) if isinstance(data.get("publisher"), Mapping) else {}

    inference_section = data.get("inference", {}) if isinstance(data.get("inference"), Mapping) else {}
    cache_section = inference_section.get("cache", {}) if isinstance(inference_section, Mapping) else {}

    service_registry_section = (
        data.get("service_registry", {})
        if isinstance(data.get("service_registry"), Mapping)
        else {}
    )

    env_map = env or os.environ

    def _env(name: str) -> Optional[str]:
        value = env_map.get(name)
        if value is None:
            return None
        stripped = str(value).strip()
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

    def _coerce_mapping(value: object) -> Mapping[str, object]:
        if not isinstance(value, Mapping):
            return {}
        normalized: dict[str, object] = {}
        for key, item in value.items():
            text = str(key).strip()
            if not text:
                continue
            normalized[text] = item
        return normalized

    def _split_env_list(value: object | None) -> tuple[str, ...]:
        if value is None:
            return tuple()
        if isinstance(value, str):
            items = [segment.strip() for segment in value.split(",")]
            return tuple(item for item in items if item)
        if isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
            normalized: list[str] = []
            for item in value:
                text = str(item).strip()
                if text:
                    normalized.append(text)
            return tuple(normalized)
        text = str(value).strip()
        return (text,) if text else tuple()

    def _parse_source_settings(
        raw: Mapping[str, object],
        *,
        default_interval: int,
        default_enabled: bool,
    ) -> SourceSettings:
        source_id = str(
            raw.get("source_id")
            or raw.get("sourceId")
            or raw.get("id")
            or raw.get("name")
            or "source"
        ).strip()
        if not source_id:
            source_id = "source"
        interval_seconds = _coerce_int(raw.get("interval_seconds"), default_interval)
        enabled = _coerce_bool(raw.get("enabled"), default_enabled)
        source_type = str(raw.get("type") or "web_crawler").strip().lower() or "web_crawler"

        schedule = dict(_coerce_mapping(raw.get("schedule")))
        if "interval_seconds" not in schedule and "intervalSeconds" not in schedule:
            schedule["interval_seconds"] = interval_seconds

        params = dict(_coerce_mapping(raw.get("params")))

        runtime_status = _coerce_mapping(
            raw.get("runtime_status", raw.get("runtimeStatus"))
        )

        name = raw.get("name")
        normalized_name = str(name).strip() if name is not None else None
        if normalized_name == "":
            normalized_name = None

        return SourceSettings(
            source_id=source_id,
            type=source_type,
            enabled=enabled,
            schedule=schedule,
            params=params,
            runtime_status=runtime_status,
            interval_seconds=interval_seconds,
            name=normalized_name or source_id,
        )

    env_sources_json = _env("NEWS_SERVICE_SOURCES_JSON")
    env_sources = _env("NEWS_SERVICE_SOURCES")
    env_cache_path = _env("NEWS_SERVICE_CACHE_PATH")
    env_batch_size = env_map.get("NEWS_SERVICE_BATCH_SIZE")
    env_retention_days = env_map.get("NEWS_SERVICE_RETENTION_DAYS")
    env_source_interval = env_map.get("NEWS_SERVICE_SOURCE_INTERVAL_SECONDS")
    env_source_enabled = env_map.get("NEWS_SERVICE_SOURCE_ENABLED")
    env_source_crawler_enabled = env_map.get("NEWS_SOURCE_CRAWLER_ENABLED")
    env_source_crawler_headless = env_map.get("NEWS_SOURCE_CRAWLER_HEADLESS")
    env_source_request_timeout = env_map.get("NEWS_SOURCE_REQUEST_TIMEOUT")
    env_source_max_concurrency = env_map.get("NEWS_SOURCE_MAX_CONCURRENCY")

    sources: list[SourceSettings] = []
    if env_sources_json:
        try:
            parsed_sources = json.loads(env_sources_json)
        except json.JSONDecodeError as exc:
            raise ValueError("NEWS_SERVICE_SOURCES_JSON must contain valid JSON") from exc
        if not isinstance(parsed_sources, list):
            raise ValueError("NEWS_SERVICE_SOURCES_JSON must be a JSON array")
        for raw in parsed_sources:
            if not isinstance(raw, Mapping):
                continue
            sources.append(
                _parse_source_settings(raw, default_interval=300, default_enabled=True)
            )
    elif env_sources:
        default_interval = _coerce_int(env_source_interval, 300)
        default_enabled = _coerce_bool(env_source_enabled, True)
        for name in (segment.strip() for segment in env_sources.split(",")):
            if not name:
                continue
            sources.append(
                SourceSettings(
                    source_id=name,
                    name=name,
                    type="web_crawler",
                    interval_seconds=default_interval,
                    enabled=default_enabled,
                    schedule={"interval_seconds": default_interval},
                )
            )
    elif isinstance(sources_section, Iterable):
        for raw in sources_section:
            if not isinstance(raw, Mapping):
                continue
            interval = _coerce_int(raw.get("interval_seconds"), 300)
            enabled = _coerce_bool(raw.get("enabled"), True)
            sources.append(
                _parse_source_settings(raw, default_interval=interval, default_enabled=enabled)
            )

    ingestion_settings = IngestionSettings(
        cache_path=env_cache_path or str(ingestion_section.get("cache_path", "data/news")),
        batch_size=_coerce_int(env_batch_size, _coerce_int(ingestion_section.get("batch_size"), 50)),
        retention_days=max(
            1,
            _coerce_int(
                env_retention_days,
                _coerce_int(ingestion_section.get("retention_days"), 7),
            ),
        ),
        sources=tuple(sources) if sources else IngestionSettings().sources,
        crawler_enabled=_coerce_bool(
            env_source_crawler_enabled,
            _coerce_bool(ingestion_section.get("crawler_enabled"), True),
        ),
        crawler_headless=_coerce_bool(
            env_source_crawler_headless,
            _coerce_bool(ingestion_section.get("crawler_headless"), True),
        ),
        request_timeout_seconds=_coerce_float(
            env_source_request_timeout,
            _coerce_float(ingestion_section.get("request_timeout_seconds"), 8.0),
        ),
        max_concurrency=max(
            1,
            _coerce_int(
                env_source_max_concurrency,
                _coerce_int(ingestion_section.get("max_concurrency"), 4),
            ),
        ),
    )

    env_signal_channel = _env("NEWS_SERVICE_SIGNAL_CHANNEL")
    env_trade_signal_channel = _env("NEWS_SERVICE_TRADE_SIGNAL_CHANNEL")
    env_event_ttl = env_map.get("NEWS_SERVICE_EVENT_TTL_SECONDS")
    publisher_settings = PublisherSettings(
        signal_channel=env_signal_channel
        or str(publisher_section.get("signal_channel", "news_service.signals")),
        trade_signal_channel=env_trade_signal_channel
        or str(publisher_section.get("trade_signal_channel", "news_service.trade_signals")),
        event_ttl_seconds=_coerce_int(
            env_event_ttl, _coerce_int(publisher_section.get("event_ttl_seconds"), 3600)
        ),
    )

    env_cache_ttl = env_map.get("NEWS_SERVICE_CACHE_TTL_SECONDS")
    env_cache_max_items = env_map.get("NEWS_SERVICE_CACHE_MAX_ITEMS")
    cache_settings = CacheSettings(
        ttl_seconds=_coerce_int(env_cache_ttl, _coerce_int(cache_section.get("ttl_seconds"), 900)),
        max_items=_coerce_int(env_cache_max_items, _coerce_int(cache_section.get("max_items"), 200)),
    )
    env_inference_default_limit = env_map.get("NEWS_SERVICE_INFERENCE_DEFAULT_LIMIT")
    env_activation_channel = _env("NEWS_SERVICE_ACTIVATION_CHANNEL")
    inference_settings = InferenceSettings(
        cache=cache_settings,
        default_limit=_coerce_int(
            env_inference_default_limit,
            _coerce_int(inference_section.get("default_limit"), 50),
        ),
        activation_channel=env_activation_channel
        or str(inference_section.get("activation_channel", "news_service.model.activated")),
    )

    def _registry_env(key: str) -> Optional[str]:
        value = env_map.get(f"NEWS_SERVICE_SERVICE_REGISTRY_{key}")
        if value is None:
            value = env_map.get(f"NEWS_SERVICE_REGISTRY_{key}")
        if value is None:
            return None
        stripped = str(value).strip()
        return stripped if stripped else ""

    defaults = ServiceRegistrySettings()
    registry_enabled = _coerce_bool(
        _registry_env("ENABLED"),
        _coerce_bool(service_registry_section.get("enabled"), defaults.enabled),
    )
    registry_name = _registry_env("NAME") or service_registry_section.get("name", defaults.name)
    registry_scheme = _registry_env("SCHEME") or service_registry_section.get(
        "scheme", defaults.scheme
    )
    registry_host = _registry_env("HOST") or service_registry_section.get("host", defaults.host)
    registry_remote_ip = _registry_env("REMOTE_IP")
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
        _registry_env("PORT"),
        _coerce_int(service_registry_section.get("port"), defaults.port),
    )
    registry_url = _registry_env("URL")
    if registry_url is None:
        registry_url = service_registry_section.get("url") or defaults.url
    if registry_url is not None:
        registry_url = str(registry_url).strip()
    registry_key = _registry_env("KEY") or service_registry_section.get("key", defaults.key)
    registry_heartbeat = _coerce_float(
        _registry_env("HEARTBEAT"),
        _coerce_float(service_registry_section.get("heartbeat"), defaults.heartbeat),
    )
    registry_attempts = _coerce_int(
        _registry_env("REGISTRATION_ATTEMPTS"),
        _coerce_int(
            service_registry_section.get("registration_attempts"),
            defaults.registration_attempts,
        ),
    )
    registry_restart_mode = _registry_env("RESTART_MODE")
    if registry_restart_mode is None:
        registry_restart_mode = service_registry_section.get("restart_mode") or defaults.restart_mode
    if registry_restart_mode is not None:
        registry_restart_mode = str(registry_restart_mode).strip()
    registry_container = _registry_env("DOCKER_CONTAINER")
    if registry_container is None:
        registry_container = (
            service_registry_section.get("docker_container") or defaults.docker_container
        )
    if registry_container is not None:
        registry_container = str(registry_container).strip()
    registry_docker_host = _registry_env("DOCKER_HOST")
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
    defaults = NewsServiceSettings()
    cors_enabled = _coerce_bool(
        env_map.get("NEWS_SERVICE_CORS_ENABLED"),
        _coerce_bool(data.get("cors_enabled"), defaults.cors_enabled),
    )
    cors_allow_origins = (
        _split_env_list(env_map.get("NEWS_SERVICE_CORS_ALLOW_ORIGINS"))
        or _split_env_list(data.get("cors_allow_origins"))
        or defaults.cors_allow_origins
    )
    cors_allow_methods = (
        _split_env_list(env_map.get("NEWS_SERVICE_CORS_ALLOW_METHODS"))
        or _split_env_list(data.get("cors_allow_methods"))
        or defaults.cors_allow_methods
    )
    cors_allow_headers = (
        _split_env_list(env_map.get("NEWS_SERVICE_CORS_ALLOW_HEADERS"))
        or _split_env_list(data.get("cors_allow_headers"))
        or defaults.cors_allow_headers
    )
    cors_allow_credentials = _coerce_bool(
        env_map.get("NEWS_SERVICE_CORS_ALLOW_CREDENTIALS"),
        _coerce_bool(data.get("cors_allow_credentials"), defaults.cors_allow_credentials),
    )

    env_namespace = _env("NEWS_SERVICE_NAMESPACE")
    env_api_prefix = _env("NEWS_SERVICE_API_PREFIX")
    env_default_model_version = _env("NEWS_SERVICE_DEFAULT_MODEL_VERSION")
    env_model_registry_path = _env("NEWS_SERVICE_MODEL_REGISTRY_PATH")

    return NewsServiceSettings(
        namespace=str(env_namespace or data.get("namespace", "news_service")),
        api_prefix=str(env_api_prefix or data.get("api_prefix", "/news-service")),
        default_model_version=str(
            env_default_model_version or data.get("default_model_version", "v0")
        ),
        ingestion=ingestion_settings,
        publisher=publisher_settings,
        inference=inference_settings,
        model_registry_path=str(
            env_model_registry_path or data.get("model_registry_path", "data/models/news")
        ),
        service_registry=service_registry,
        market_data=market_data,
        news_llm_scheduler=news_llm_scheduler,
        cors_enabled=cors_enabled,
        cors_allow_origins=cors_allow_origins,
        cors_allow_methods=cors_allow_methods,
        cors_allow_headers=cors_allow_headers,
        cors_allow_credentials=cors_allow_credentials,
    )


@lru_cache()
def load_settings() -> NewsServiceSettings:
    config_env = os.getenv("NEWS_SERVICE_CONFIG")
    if config_env:
        config_path = Path(config_env)
        if not config_path.is_absolute():
            config_path = (Path.cwd() / config_path).resolve()
        if config_path.exists():
            raw = _load_yaml(config_path)
        else:
            raw = {}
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
