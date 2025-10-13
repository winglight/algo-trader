"""Configuration helpers for the Optimizer service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Tuple

from ..queue_manager.settings import QueueSettings, RetryPolicy

__all__ = ["OptimizerServiceSettings", "load_optimizer_service_settings"]


@dataclass(slots=True, frozen=True)
class OptimizerServiceSettings:
    """Runtime configuration and scheduling knobs for the optimizer service."""

    app_name: str = "Optimizer Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    cors_enabled: bool = False
    cors_allow_origins: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_methods: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_headers: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    request_id_header: str = "X-Request-ID"
    progress_channel: str = "optimizer.progress"
    result_channel: str = "optimizer.result"
    publish_progress: bool = True
    publish_results: bool = True
    strategy_output_dir: str = "src/strategies"
    strategy_package: str = "src.strategies"
    queue_settings: QueueSettings = field(
        default_factory=lambda: QueueSettings(name="optimizer.tasks")
    )
    worker_concurrency: int = 1
    worker_poll_interval: float = 0.2
    ui_enabled: bool = True
    ui_index_path: str = "/"
    ui_compare_path: str = "/compare"
    ui_static_mount: str = "/optimizer-static"
    service_registry_enabled: bool = True
    service_registry_name: str = "optimizer"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8104
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    market_data_root: str = "data/market-data"
    market_data_dom_subdirectory: str = "dom"
    market_data_min_points: int = 10


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _coerce_float(value: str | None, *, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _coerce_int(value: str | None, *, default: int) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


def load_optimizer_service_settings(
    env: dict[str, str] | None = None,
) -> OptimizerServiceSettings:
    """Load :class:`OptimizerServiceSettings` from environment variables."""

    env = env or os.environ
    defaults = OptimizerServiceSettings()

    app_name = env.get("OPTIMIZER_APP_NAME", defaults.app_name)
    version = env.get("OPTIMIZER_APP_VERSION", defaults.version)
    debug = _coerce_bool(env.get("OPTIMIZER_APP_DEBUG"), default=defaults.debug)

    docs_url = env.get("OPTIMIZER_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env.get("OPTIMIZER_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url
    openapi_url = env.get("OPTIMIZER_OPENAPI_URL", defaults.openapi_url)

    cors_enabled = _coerce_bool(
        env.get("OPTIMIZER_CORS_ENABLED"), default=defaults.cors_enabled
    )
    cors_allow_origins = (
        _split_env_list(env.get("OPTIMIZER_CORS_ALLOW_ORIGINS"))
        or defaults.cors_allow_origins
    )
    cors_allow_methods = (
        _split_env_list(env.get("OPTIMIZER_CORS_ALLOW_METHODS"))
        or defaults.cors_allow_methods
    )
    cors_allow_headers = (
        _split_env_list(env.get("OPTIMIZER_CORS_ALLOW_HEADERS"))
        or defaults.cors_allow_headers
    )

    progress_channel = env.get("OPTIMIZER_PROGRESS_CHANNEL", defaults.progress_channel)
    result_channel = env.get("OPTIMIZER_RESULT_CHANNEL", defaults.result_channel)
    publish_progress = _coerce_bool(
        env.get("OPTIMIZER_PUBLISH_PROGRESS"), default=defaults.publish_progress
    )
    publish_results = _coerce_bool(
        env.get("OPTIMIZER_PUBLISH_RESULTS"), default=defaults.publish_results
    )

    strategy_output_dir = env.get("OPTIMIZER_STRATEGY_OUTPUT_DIR", defaults.strategy_output_dir)
    strategy_package = env.get("OPTIMIZER_STRATEGY_PACKAGE", defaults.strategy_package)

    # Queue level overrides fall back to shared queue environment variables when present.
    queue_name = env.get("OPTIMIZER_QUEUE_NAME", defaults.queue_settings.name)
    max_size = _coerce_int(
        env.get("OPTIMIZER_QUEUE_MAX_SIZE"),
        default=defaults.queue_settings.max_size,
    )
    visibility_seconds = _coerce_float(
        env.get("OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT")
        or env.get("QUEUE_VISIBILITY_TIMEOUT"),
        default=defaults.queue_settings.visibility_timeout.total_seconds(),
    )
    retry_max_attempts = _coerce_int(
        env.get("OPTIMIZER_QUEUE_MAX_ATTEMPTS") or env.get("QUEUE_MAX_ATTEMPTS"),
        default=defaults.queue_settings.retry_policy.max_attempts,
    )
    retry_base_delay = _coerce_float(
        env.get("OPTIMIZER_QUEUE_BASE_DELAY") or env.get("QUEUE_BASE_DELAY"),
        default=defaults.queue_settings.retry_policy.base_delay,
    )
    retry_multiplier = _coerce_float(
        env.get("OPTIMIZER_QUEUE_BACKOFF_MULTIPLIER")
        or env.get("QUEUE_BACKOFF_MULTIPLIER"),
        default=defaults.queue_settings.retry_policy.multiplier,
    )
    retry_max_delay = _coerce_float(
        env.get("OPTIMIZER_QUEUE_MAX_DELAY") or env.get("QUEUE_MAX_DELAY"),
        default=defaults.queue_settings.retry_policy.max_delay,
    )

    queue_settings = QueueSettings(
        name=queue_name,
        max_size=max_size,
        visibility_timeout=timedelta(seconds=max(visibility_seconds, 0.1)),
        retry_policy=RetryPolicy(
            max_attempts=max(0, retry_max_attempts),
            base_delay=max(0.0, retry_base_delay),
            multiplier=max(1.0, retry_multiplier),
            max_delay=max(0.0, retry_max_delay),
        ),
    )

    worker_concurrency = _coerce_int(
        env.get("OPTIMIZER_WORKER_CONCURRENCY"), default=defaults.worker_concurrency
    )
    worker_poll_interval = _coerce_float(
        env.get("OPTIMIZER_WORKER_POLL_INTERVAL"),
        default=defaults.worker_poll_interval,
    )

    ui_enabled = _coerce_bool(
        env.get("OPTIMIZER_UI_ENABLED"), default=defaults.ui_enabled
    )
    ui_index_path = env.get(
        "OPTIMIZER_UI_INDEX_PATH", defaults.ui_index_path
    ) or defaults.ui_index_path
    ui_compare_path = env.get(
        "OPTIMIZER_UI_COMPARE_PATH", defaults.ui_compare_path
    ) or defaults.ui_compare_path
    ui_static_mount = env.get(
        "OPTIMIZER_UI_STATIC_MOUNT", defaults.ui_static_mount
    ) or defaults.ui_static_mount

    market_data_root = env.get(
        "OPTIMIZER_MARKET_DATA_ROOT", defaults.market_data_root
    ) or defaults.market_data_root
    market_data_dom_subdirectory = env.get(
        "OPTIMIZER_MARKET_DATA_DOM_SUBDIR", defaults.market_data_dom_subdirectory
    ) or defaults.market_data_dom_subdirectory
    market_data_min_points = _coerce_int(
        env.get("OPTIMIZER_MARKET_DATA_MIN_POINTS"),
        default=defaults.market_data_min_points,
    )

    return OptimizerServiceSettings(
        app_name=app_name,
        version=version,
        debug=debug,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        cors_enabled=cors_enabled,
        cors_allow_origins=cors_allow_origins,
        cors_allow_methods=cors_allow_methods,
        cors_allow_headers=cors_allow_headers,
        request_id_header=env.get(
            "OPTIMIZER_REQUEST_ID_HEADER", defaults.request_id_header
        ),
        progress_channel=progress_channel,
        result_channel=result_channel,
        publish_progress=publish_progress,
        publish_results=publish_results,
        strategy_output_dir=strategy_output_dir,
        strategy_package=strategy_package,
        queue_settings=queue_settings,
        worker_concurrency=max(1, worker_concurrency),
        worker_poll_interval=max(0.01, worker_poll_interval),
        ui_enabled=ui_enabled,
        ui_index_path=ui_index_path,
        ui_compare_path=ui_compare_path,
        ui_static_mount=ui_static_mount,
        service_registry_enabled=_coerce_bool(
            env.get("OPTIMIZER_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env.get(
            "OPTIMIZER_SERVICE_REGISTRY_NAME", defaults.service_registry_name
        ),
        service_registry_scheme=env.get(
            "OPTIMIZER_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
        ),
        service_registry_host=env.get(
            "OPTIMIZER_SERVICE_REGISTRY_HOST", defaults.service_registry_host
        ),
        service_registry_port=_coerce_int(
            env.get("OPTIMIZER_SERVICE_REGISTRY_PORT"),
            default=defaults.service_registry_port,
        ),
        service_registry_url=(
            env.get(
                "OPTIMIZER_SERVICE_REGISTRY_URL", defaults.service_registry_url or "",
            )
            or None
        ),
        service_registry_key=env.get(
            "OPTIMIZER_SERVICE_REGISTRY_KEY", defaults.service_registry_key
        ),
        service_registry_heartbeat=_coerce_float(
            env.get("OPTIMIZER_SERVICE_REGISTRY_HEARTBEAT"),
            default=defaults.service_registry_heartbeat,
        ),
        market_data_root=market_data_root,
        market_data_dom_subdirectory=market_data_dom_subdirectory,
        market_data_min_points=max(3, market_data_min_points),
    )
