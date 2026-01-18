"""Configuration helpers for the Optimizer service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping, Tuple

from queue_manager.settings import QueueSettings, RetryPolicy
from scripts.env._env_shared import _parse_env_file

__all__ = [
    "OptimizerServiceSettings",
    "load_optimizer_service_settings",
    "load_optimizer_example_defaults",
]


_ROOT_DIR = Path(__file__).resolve().parents[2]
_DOTENV_CANDIDATES: tuple[Path, ...] = (
    _ROOT_DIR / ".env",
    _ROOT_DIR / "config" / "optimizer_service.env",
)


def _default_execution_max_workers() -> int:
    cpu_total = os.cpu_count() or 1
    if cpu_total is None or cpu_total <= 0:  # pragma: no cover - platform specific
        return 1
    return max(1, min(int(cpu_total), 4))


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
    chunk_combination_threshold: int = 400
    chunk_max_combinations: int = 200
    vector_batch_target_memory_mb: float = 1024.0
    vector_batch_max_combinations: int | None = 128
    topk_summary_limit: int = 50
    execution_backend: str = "synchronous"
    execution_max_workers: int = field(default_factory=_default_execution_max_workers)
    execution_scheduler: str | None = None
    execution_options: Mapping[str, Any] = field(default_factory=dict)
    enable_gpu: bool = False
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
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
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


def _parse_mapping(value: str | None) -> dict[str, Any]:
    if value is None:
        return {}
    items = [segment.strip() for segment in value.split(",") if segment.strip()]
    options: dict[str, Any] = {}
    for item in items:
        key, _, raw_value = item.partition("=")
        key = key.strip()
        if not key:
            continue
        raw_value = raw_value.strip()
        if raw_value == "":
            options[key] = ""
            continue
        lowered = raw_value.lower()
        if lowered in {"true", "false"}:
            options[key] = lowered == "true"
            continue
        try:
            if any(ch in lowered for ch in {".", "e"}):
                numeric = float(raw_value)
            else:
                numeric = int(raw_value)
        except ValueError:
            options[key] = raw_value
        else:
            options[key] = numeric
    return options


def _stringify_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    if isinstance(value, dict):
        return ",".join(f"{key}={value}" for key, value in value.items())
    return str(value)


def load_optimizer_example_defaults() -> dict[str, str]:
    """Return default environment values for the Optimizer service."""

    root_dir = Path(__file__).resolve().parents[2]
    example_path = root_dir / "config" / "optimizer_service.env.example"
    if example_path.exists():
        return _parse_env_file(example_path)

    defaults = OptimizerServiceSettings()
    queue_defaults = defaults.queue_settings
    retry_defaults = queue_defaults.retry_policy

    baseline: dict[str, object] = {
        "OPTIMIZER_APP_NAME": defaults.app_name,
        "OPTIMIZER_APP_VERSION": defaults.version,
        "OPTIMIZER_APP_DEBUG": defaults.debug,
        "OPTIMIZER_DOCS_URL": defaults.docs_url,
        "OPTIMIZER_REDOC_URL": defaults.redoc_url,
        "OPTIMIZER_OPENAPI_URL": defaults.openapi_url,
        "OPTIMIZER_CORS_ENABLED": defaults.cors_enabled,
        "OPTIMIZER_CORS_ALLOW_ORIGINS": defaults.cors_allow_origins,
        "OPTIMIZER_CORS_ALLOW_METHODS": defaults.cors_allow_methods,
        "OPTIMIZER_CORS_ALLOW_HEADERS": defaults.cors_allow_headers,
        "OPTIMIZER_REQUEST_ID_HEADER": defaults.request_id_header,
        "OPTIMIZER_PROGRESS_CHANNEL": defaults.progress_channel,
        "OPTIMIZER_RESULT_CHANNEL": defaults.result_channel,
        "OPTIMIZER_PUBLISH_PROGRESS": defaults.publish_progress,
        "OPTIMIZER_PUBLISH_RESULTS": defaults.publish_results,
        "OPTIMIZER_STRATEGY_OUTPUT_DIR": defaults.strategy_output_dir,
        "OPTIMIZER_STRATEGY_PACKAGE": defaults.strategy_package,
        "OPTIMIZER_QUEUE_NAME": queue_defaults.name,
        "OPTIMIZER_QUEUE_MAX_SIZE": queue_defaults.max_size,
        "OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT": queue_defaults.visibility_timeout.total_seconds(),
        "OPTIMIZER_QUEUE_MAX_ATTEMPTS": retry_defaults.max_attempts,
        "OPTIMIZER_QUEUE_BASE_DELAY": retry_defaults.base_delay,
        "OPTIMIZER_QUEUE_BACKOFF_MULTIPLIER": retry_defaults.multiplier,
        "OPTIMIZER_QUEUE_MAX_DELAY": retry_defaults.max_delay,
        "OPTIMIZER_WORKER_CONCURRENCY": defaults.worker_concurrency,
        "OPTIMIZER_WORKER_POLL_INTERVAL": defaults.worker_poll_interval,
        "OPTIMIZER_CHUNK_COMBINATION_THRESHOLD": defaults.chunk_combination_threshold,
        "OPTIMIZER_CHUNK_MAX_COMBINATIONS": defaults.chunk_max_combinations,
        "OPTIMIZER_VECTOR_BATCH_TARGET_MEMORY_MB": defaults.vector_batch_target_memory_mb,
        "OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS": defaults.vector_batch_max_combinations,
        "OPTIMIZER_TOPK_SUMMARY_LIMIT": defaults.topk_summary_limit,
        "OPTIMIZER_EXECUTION_BACKEND": defaults.execution_backend,
        "OPTIMIZER_EXECUTION_MAX_WORKERS": defaults.execution_max_workers,
        "OPTIMIZER_EXECUTION_SCHEDULER": defaults.execution_scheduler,
        "OPTIMIZER_EXECUTION_OPTIONS": defaults.execution_options,
        "OPTIMIZER_ENABLE_GPU": defaults.enable_gpu,
        "OPTIMIZER_UI_ENABLED": defaults.ui_enabled,
        "OPTIMIZER_UI_INDEX_PATH": defaults.ui_index_path,
        "OPTIMIZER_UI_COMPARE_PATH": defaults.ui_compare_path,
        "OPTIMIZER_UI_STATIC_MOUNT": defaults.ui_static_mount,
        "OPTIMIZER_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "OPTIMIZER_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "OPTIMIZER_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "OPTIMIZER_SERVICE_REGISTRY_HOST": defaults.service_registry_host,
        "OPTIMIZER_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "OPTIMIZER_SERVICE_REGISTRY_URL": defaults.service_registry_url,
        "OPTIMIZER_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "OPTIMIZER_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "OPTIMIZER_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": (
            defaults.service_registry_registration_attempts
        ),
        "OPTIMIZER_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode,
        "OPTIMIZER_SERVICE_REGISTRY_DOCKER_CONTAINER": (
            defaults.service_registry_docker_container
        ),
        "OPTIMIZER_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host,
        "OPTIMIZER_MARKET_DATA_ROOT": defaults.market_data_root,
        "OPTIMIZER_MARKET_DATA_DOM_SUBDIR": defaults.market_data_dom_subdirectory,
        "OPTIMIZER_MARKET_DATA_MIN_POINTS": defaults.market_data_min_points,
    }

    return {key: _stringify_env_value(value) for key, value in baseline.items()}


def _normalise_env(env: dict[str, str] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    for path in _DOTENV_CANDIDATES:
        if path.exists():
            merged.update(_parse_env_file(path))
    for key, value in os.environ.items():
        if value is None:
            continue
        merged[key] = value
    if env:
        for key, value in env.items():
            if value is None:
                continue
            merged[key] = value if isinstance(value, str) else str(value)
    return merged


def load_optimizer_service_settings(
    env: dict[str, str] | None = None,
) -> OptimizerServiceSettings:
    """Load :class:`OptimizerServiceSettings` from environment variables."""

    baseline = load_optimizer_example_defaults()
    explicit_env = _normalise_env(env)

    env_map: dict[str, str] = dict(baseline)
    env_map.update(explicit_env)

    defaults = OptimizerServiceSettings()

    app_name = env_map.get("OPTIMIZER_APP_NAME", defaults.app_name)
    version = env_map.get("OPTIMIZER_APP_VERSION", defaults.version)
    debug = _coerce_bool(env_map.get("OPTIMIZER_APP_DEBUG"), default=defaults.debug)

    docs_url = env_map.get("OPTIMIZER_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env_map.get("OPTIMIZER_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url
    openapi_url = env_map.get("OPTIMIZER_OPENAPI_URL", defaults.openapi_url)

    cors_enabled = _coerce_bool(
        env_map.get("OPTIMIZER_CORS_ENABLED"), default=defaults.cors_enabled
    )
    cors_allow_origins = (
        _split_env_list(env_map.get("OPTIMIZER_CORS_ALLOW_ORIGINS"))
        or defaults.cors_allow_origins
    )
    cors_allow_methods = (
        _split_env_list(env_map.get("OPTIMIZER_CORS_ALLOW_METHODS"))
        or defaults.cors_allow_methods
    )
    cors_allow_headers = (
        _split_env_list(env_map.get("OPTIMIZER_CORS_ALLOW_HEADERS"))
        or defaults.cors_allow_headers
    )

    progress_channel = env_map.get(
        "OPTIMIZER_PROGRESS_CHANNEL", defaults.progress_channel
    )
    result_channel = env_map.get("OPTIMIZER_RESULT_CHANNEL", defaults.result_channel)
    publish_progress = _coerce_bool(
        env_map.get("OPTIMIZER_PUBLISH_PROGRESS"), default=defaults.publish_progress
    )
    publish_results = _coerce_bool(
        env_map.get("OPTIMIZER_PUBLISH_RESULTS"), default=defaults.publish_results
    )

    strategy_output_dir = env_map.get(
        "OPTIMIZER_STRATEGY_OUTPUT_DIR", defaults.strategy_output_dir
    )
    strategy_package = env_map.get(
        "OPTIMIZER_STRATEGY_PACKAGE", defaults.strategy_package
    )

    # Queue level overrides fall back to shared queue environment variables when present.
    queue_name = env_map.get("OPTIMIZER_QUEUE_NAME", defaults.queue_settings.name)
    max_size = _coerce_int(
        env_map.get("OPTIMIZER_QUEUE_MAX_SIZE"),
        default=defaults.queue_settings.max_size,
    )
    visibility_seconds = _coerce_float(
        env_map.get("OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT")
        or env_map.get("QUEUE_VISIBILITY_TIMEOUT"),
        default=defaults.queue_settings.visibility_timeout.total_seconds(),
    )
    retry_max_attempts = _coerce_int(
        env_map.get("OPTIMIZER_QUEUE_MAX_ATTEMPTS")
        or env_map.get("QUEUE_MAX_ATTEMPTS"),
        default=defaults.queue_settings.retry_policy.max_attempts,
    )
    retry_base_delay = _coerce_float(
        env_map.get("OPTIMIZER_QUEUE_BASE_DELAY") or env_map.get("QUEUE_BASE_DELAY"),
        default=defaults.queue_settings.retry_policy.base_delay,
    )
    retry_multiplier = _coerce_float(
        env_map.get("OPTIMIZER_QUEUE_BACKOFF_MULTIPLIER")
        or env_map.get("QUEUE_BACKOFF_MULTIPLIER"),
        default=defaults.queue_settings.retry_policy.multiplier,
    )
    retry_max_delay = _coerce_float(
        env_map.get("OPTIMIZER_QUEUE_MAX_DELAY") or env_map.get("QUEUE_MAX_DELAY"),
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
        env_map.get("OPTIMIZER_WORKER_CONCURRENCY"),
        default=defaults.worker_concurrency,
    )
    worker_poll_interval = _coerce_float(
        env_map.get("OPTIMIZER_WORKER_POLL_INTERVAL"),
        default=defaults.worker_poll_interval,
    )

    chunk_combination_threshold = _coerce_int(
        env_map.get("OPTIMIZER_CHUNK_COMBINATION_THRESHOLD"),
        default=defaults.chunk_combination_threshold,
    )
    chunk_max_combinations = max(
        1,
        _coerce_int(
            env_map.get("OPTIMIZER_CHUNK_MAX_COMBINATIONS"),
            default=defaults.chunk_max_combinations,
        ),
    )

    raw_vector_memory = _coerce_float(
        env_map.get("OPTIMIZER_VECTOR_BATCH_TARGET_MEMORY_MB"),
        default=defaults.vector_batch_target_memory_mb,
    )
    if raw_vector_memory < 0:
        vector_batch_target_memory_mb = max(1.0, defaults.vector_batch_target_memory_mb)
    else:
        vector_batch_target_memory_mb = max(1.0, raw_vector_memory)

    raw_vector_batch_max = env_map.get("OPTIMIZER_VECTOR_BATCH_MAX_COMBINATIONS")
    vector_batch_max_combinations: int | None
    if raw_vector_batch_max is None or raw_vector_batch_max.strip() == "":
        vector_batch_max_combinations = defaults.vector_batch_max_combinations
    else:
        lowered = raw_vector_batch_max.strip().lower()
        if lowered in {"none", "null", "disable", "disabled"}:
            vector_batch_max_combinations = None
        else:
            candidate_max = _coerce_int(
                raw_vector_batch_max,
                default=(
                    defaults.vector_batch_max_combinations
                    if defaults.vector_batch_max_combinations is not None
                    else 128
                ),
            )
            if candidate_max <= 0:
                fallback_max = (
                    defaults.vector_batch_max_combinations
                    if defaults.vector_batch_max_combinations is not None
                    else 128
                )
                vector_batch_max_combinations = max(1, fallback_max)
            else:
                vector_batch_max_combinations = max(1, candidate_max)

    topk_summary_limit = max(
        1,
        _coerce_int(
            env_map.get("OPTIMIZER_TOPK_SUMMARY_LIMIT"),
            default=defaults.topk_summary_limit,
        ),
    )
    topk_cap = chunk_max_combinations
    if vector_batch_max_combinations is not None:
        topk_cap = min(topk_cap, max(1, int(vector_batch_max_combinations)))
    topk_summary_limit = min(topk_summary_limit, topk_cap)

    execution_backend = str(
        env_map.get("OPTIMIZER_EXECUTION_BACKEND", defaults.execution_backend)
    ).strip()
    if not execution_backend:
        execution_backend = defaults.execution_backend
    execution_backend = execution_backend.lower()

    execution_max_workers = _coerce_int(
        env_map.get("OPTIMIZER_EXECUTION_MAX_WORKERS"),
        default=defaults.execution_max_workers,
    )
    if execution_max_workers < 0:
        execution_max_workers = max(1, defaults.execution_max_workers)

    raw_scheduler = env_map.get("OPTIMIZER_EXECUTION_SCHEDULER")
    if raw_scheduler is None:
        execution_scheduler = defaults.execution_scheduler
    else:
        execution_scheduler = raw_scheduler.strip() or None

    execution_options = dict(defaults.execution_options or {})
    execution_options.update(
        _parse_mapping(env_map.get("OPTIMIZER_EXECUTION_OPTIONS"))
    )

    enable_gpu = _coerce_bool(
        env_map.get("OPTIMIZER_ENABLE_GPU"), default=defaults.enable_gpu
    )

    ui_enabled = _coerce_bool(
        env_map.get("OPTIMIZER_UI_ENABLED"), default=defaults.ui_enabled
    )
    ui_index_path = env_map.get(
        "OPTIMIZER_UI_INDEX_PATH", defaults.ui_index_path
    ) or defaults.ui_index_path
    ui_compare_path = env_map.get(
        "OPTIMIZER_UI_COMPARE_PATH", defaults.ui_compare_path
    ) or defaults.ui_compare_path
    ui_static_mount = env_map.get(
        "OPTIMIZER_UI_STATIC_MOUNT", defaults.ui_static_mount
    ) or defaults.ui_static_mount

    market_data_root = env_map.get(
        "OPTIMIZER_MARKET_DATA_ROOT", defaults.market_data_root
    ) or defaults.market_data_root
    market_data_dom_subdirectory = env_map.get(
        "OPTIMIZER_MARKET_DATA_DOM_SUBDIR", defaults.market_data_dom_subdirectory
    ) or defaults.market_data_dom_subdirectory
    market_data_min_points = _coerce_int(
        env_map.get("OPTIMIZER_MARKET_DATA_MIN_POINTS"),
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
        request_id_header=env_map.get(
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
        chunk_combination_threshold=max(0, chunk_combination_threshold),
        chunk_max_combinations=chunk_max_combinations,
        vector_batch_target_memory_mb=vector_batch_target_memory_mb,
        vector_batch_max_combinations=vector_batch_max_combinations,
        topk_summary_limit=topk_summary_limit,
        execution_backend=execution_backend,
        execution_max_workers=execution_max_workers,
        execution_scheduler=execution_scheduler,
        execution_options=execution_options,
        enable_gpu=enable_gpu,
        ui_enabled=ui_enabled,
        ui_index_path=ui_index_path,
        ui_compare_path=ui_compare_path,
        ui_static_mount=ui_static_mount,
        service_registry_enabled=_coerce_bool(
            env_map.get("OPTIMIZER_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env_map.get(
            "OPTIMIZER_SERVICE_REGISTRY_NAME", defaults.service_registry_name
        ),
        service_registry_scheme=env_map.get(
            "OPTIMIZER_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
        ),
        service_registry_host=env_map.get(
            "OPTIMIZER_SERVICE_REGISTRY_HOST", defaults.service_registry_host
        ),
        service_registry_port=_coerce_int(
            env_map.get("OPTIMIZER_SERVICE_REGISTRY_PORT"),
            default=defaults.service_registry_port,
        ),
        service_registry_url=(
            env_map.get(
                "OPTIMIZER_SERVICE_REGISTRY_URL", defaults.service_registry_url or "",
            )
            or None
        ),
        service_registry_key=env_map.get(
            "OPTIMIZER_SERVICE_REGISTRY_KEY", defaults.service_registry_key
        ),
        service_registry_heartbeat=_coerce_float(
            env_map.get("OPTIMIZER_SERVICE_REGISTRY_HEARTBEAT"),
            default=defaults.service_registry_heartbeat,
        ),
        service_registry_registration_attempts=_coerce_int(
            env_map.get("OPTIMIZER_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"),
            default=defaults.service_registry_registration_attempts,
        ),
        service_registry_restart_mode=(
            env_map.get(
                "OPTIMIZER_SERVICE_REGISTRY_RESTART_MODE",
                defaults.service_registry_restart_mode or "",
            )
            or None
        ),
        service_registry_docker_container=(
            env_map.get(
                "OPTIMIZER_SERVICE_REGISTRY_DOCKER_CONTAINER",
                defaults.service_registry_docker_container or "",
            )
            or None
        ),
        service_registry_docker_host=(
            env_map.get(
                "OPTIMIZER_SERVICE_REGISTRY_DOCKER_HOST",
                defaults.service_registry_docker_host or "",
            )
            or None
        ),
        market_data_root=market_data_root,
        market_data_dom_subdirectory=market_data_dom_subdirectory,
        market_data_min_points=max(3, market_data_min_points),
    )
