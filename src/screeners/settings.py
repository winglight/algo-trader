"""Configuration for the local Screeners service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ati_shared_sdk.common.env_shared import parse_env_file


_ENV_PATH = Path(__file__).resolve().parents[2] / "config" / "screeners_service.env.example"
_TRUTHY = {"1", "true", "yes", "on"}


@dataclass(slots=True, frozen=True)
class ScreenersSettings:
    app_name: str = "Screeners Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/redoc"
    openapi_url: str = "/openapi.json"
    request_id_header: str = "X-Request-ID"
    host: str = "127.0.0.1"
    port: int = 8116
    redis_url: str | None = None
    database_required: bool = True
    redis_required: bool = True
    service_registry_enabled: bool = True
    service_registry_name: str = "screeners"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8116
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    service_discovery_enabled: bool = True
    broker_runner_service_name: str = "broker-runner"
    broker_runner_service_url: str | None = None
    market_data_service_name: str = "market-data"
    market_data_service_url: str | None = None
    strategy_spec_service_name: str = "strategy-spec"
    strategy_spec_service_url: str | None = None
    # Must exceed the 60-second Preview field budget; otherwise the HTTP client
    # aborts first and loses the upstream resource diagnosis.
    dependency_timeout_seconds: float = 75.0
    retention_days: int = 7
    retention_cleanup_interval_seconds: float = 3600.0
    retention_cleanup_enabled: bool = True
    catalog_sync_enabled: bool = True
    catalog_sync_timezone: str = "America/New_York"
    catalog_sync_hour: int = 3
    catalog_sync_minute: int = 15
    catalog_lock_key: str = "screeners:catalog:sync:ib"
    catalog_lock_ttl_seconds: int = 300
    catalog_max_xml_bytes: int = 4 * 1024 * 1024
    catalog_min_count_ratio: float = 0.5
    catalog_stale_after_hours: int = 48
    catalog_retry_attempts: int = 3
    catalog_retry_delay_seconds: float = 1.0
    preview_stage_timeout_seconds: float = 30.0
    preview_field_timeout_seconds: float = 60.0
    preview_symbol_concurrency: int = 1
    runtime_enabled: bool = True
    runtime_max_active_definitions: int = 3
    runtime_history_concurrency: int = 4
    runtime_candidate_concurrency: int = 8
    runtime_detach_delay_seconds: float = 5.0
    runtime_session_check_interval_seconds: float = 15.0
    runtime_heartbeat_interval_seconds: float = 10.0
    runtime_adapter_check_interval_seconds: float = 30.0
    runtime_reconnect_initial_seconds: float = 1.0
    runtime_reconnect_max_seconds: float = 30.0
    runtime_trace_payload_bytes: int = 16 * 1024
    admin_preview_enabled: bool = False
    gateway_shared_secret: str | None = None


def _bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _optional(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().strip('"').strip("'")
    return normalized or None


def _normalize_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    return {str(key): str(value) for key, value in env.items() if value is not None}


def load_screeners_example_defaults() -> dict[str, str]:
    return parse_env_file(_ENV_PATH) if _ENV_PATH.exists() else {}


def load_screeners_settings(env: Mapping[str, object] | None = None) -> ScreenersSettings:
    values = load_screeners_example_defaults()
    values.update(_normalize_env(env))
    defaults = ScreenersSettings()
    return ScreenersSettings(
        app_name=values.get("SCREENERS_APP_NAME", defaults.app_name),
        version=values.get("SCREENERS_APP_VERSION", defaults.version),
        debug=_bool(values.get("SCREENERS_APP_DEBUG"), defaults.debug),
        docs_url=_optional(values.get("SCREENERS_DOCS_URL", defaults.docs_url)),
        redoc_url=_optional(values.get("SCREENERS_REDOC_URL", defaults.redoc_url)),
        openapi_url=values.get("SCREENERS_OPENAPI_URL", defaults.openapi_url),
        request_id_header=values.get("SCREENERS_REQUEST_ID_HEADER", defaults.request_id_header),
        host=values.get("SCREENERS_HOST", defaults.host),
        port=int(values.get("SCREENERS_PORT", defaults.port)),
        redis_url=(
            _optional(values.get("SCREENERS_REDIS_URL")) or _optional(values.get("REDIS_URL"))
        ),
        database_required=_bool(
            values.get("SCREENERS_DATABASE_REQUIRED"), defaults.database_required
        ),
        redis_required=_bool(values.get("SCREENERS_REDIS_REQUIRED"), defaults.redis_required),
        service_registry_enabled=_bool(
            values.get("SCREENERS_SERVICE_REGISTRY_ENABLED"),
            defaults.service_registry_enabled,
        ),
        service_registry_name=values.get(
            "SCREENERS_SERVICE_REGISTRY_NAME", defaults.service_registry_name
        ),
        service_registry_scheme=values.get(
            "SCREENERS_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
        ),
        service_registry_host=values.get(
            "SCREENERS_SERVICE_REGISTRY_HOST", defaults.service_registry_host
        ),
        service_registry_port=int(
            values.get("SCREENERS_SERVICE_REGISTRY_PORT", defaults.service_registry_port)
        ),
        service_registry_url=_optional(values.get("SCREENERS_SERVICE_REGISTRY_URL")),
        service_registry_key=values.get(
            "SCREENERS_SERVICE_REGISTRY_KEY", defaults.service_registry_key
        ),
        service_registry_heartbeat=max(
            1.0,
            float(
                values.get(
                    "SCREENERS_SERVICE_REGISTRY_HEARTBEAT",
                    defaults.service_registry_heartbeat,
                )
            ),
        ),
        service_registry_registration_attempts=max(
            1,
            int(
                values.get(
                    "SCREENERS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
                    defaults.service_registry_registration_attempts,
                )
            ),
        ),
        service_registry_restart_mode=_optional(
            values.get("SCREENERS_SERVICE_REGISTRY_RESTART_MODE")
        ),
        service_registry_docker_container=_optional(
            values.get("SCREENERS_SERVICE_REGISTRY_DOCKER_CONTAINER")
        ),
        service_registry_docker_host=_optional(
            values.get("SCREENERS_SERVICE_REGISTRY_DOCKER_HOST")
        ),
        service_discovery_enabled=_bool(
            values.get("SCREENERS_SERVICE_DISCOVERY_ENABLED"),
            defaults.service_discovery_enabled,
        ),
        broker_runner_service_name=values.get(
            "SCREENERS_BROKER_RUNNER_SERVICE_NAME", defaults.broker_runner_service_name
        ),
        broker_runner_service_url=_optional(
            _optional(values.get("SCREENERS_BROKER_RUNNER_SERVICE_URL"))
            or _optional(values.get("BROKER_RUNNER_SERVICE_URL"))
        ),
        market_data_service_name=values.get(
            "SCREENERS_MARKET_DATA_SERVICE_NAME", defaults.market_data_service_name
        ),
        market_data_service_url=_optional(
            _optional(values.get("SCREENERS_MARKET_DATA_SERVICE_URL"))
            or _optional(values.get("MARKET_DATA_SERVICE_URL"))
        ),
        strategy_spec_service_name=values.get(
            "SCREENERS_STRATEGY_SPEC_SERVICE_NAME",
            defaults.strategy_spec_service_name,
        ),
        strategy_spec_service_url=_optional(
            _optional(values.get("SCREENERS_STRATEGY_SPEC_SERVICE_URL"))
            or _optional(values.get("STRATEGY_SPEC_SERVICE_URL"))
        ),
        dependency_timeout_seconds=max(
            0.1,
            float(
                values.get(
                    "SCREENERS_DEPENDENCY_TIMEOUT_SECONDS",
                    defaults.dependency_timeout_seconds,
                )
            ),
        ),
        retention_days=max(1, int(values.get("SCREENERS_RETENTION_DAYS", defaults.retention_days))),
        retention_cleanup_interval_seconds=max(
            60.0,
            float(
                values.get(
                    "SCREENERS_RETENTION_CLEANUP_INTERVAL_SECONDS",
                    defaults.retention_cleanup_interval_seconds,
                )
            ),
        ),
        retention_cleanup_enabled=_bool(
            values.get("SCREENERS_RETENTION_CLEANUP_ENABLED"),
            defaults.retention_cleanup_enabled,
        ),
        catalog_sync_enabled=_bool(
            values.get("SCREENERS_CATALOG_SYNC_ENABLED"), defaults.catalog_sync_enabled
        ),
        catalog_sync_timezone=values.get(
            "SCREENERS_CATALOG_SYNC_TIMEZONE", defaults.catalog_sync_timezone
        ),
        catalog_sync_hour=min(
            23,
            max(
                0,
                int(values.get("SCREENERS_CATALOG_SYNC_HOUR", defaults.catalog_sync_hour)),
            ),
        ),
        catalog_sync_minute=min(
            59,
            max(
                0,
                int(values.get("SCREENERS_CATALOG_SYNC_MINUTE", defaults.catalog_sync_minute)),
            ),
        ),
        catalog_lock_key=values.get("SCREENERS_CATALOG_LOCK_KEY", defaults.catalog_lock_key),
        catalog_lock_ttl_seconds=max(
            30,
            int(
                values.get(
                    "SCREENERS_CATALOG_LOCK_TTL_SECONDS",
                    defaults.catalog_lock_ttl_seconds,
                )
            ),
        ),
        catalog_max_xml_bytes=max(
            1024,
            int(values.get("SCREENERS_CATALOG_MAX_XML_BYTES", defaults.catalog_max_xml_bytes)),
        ),
        catalog_min_count_ratio=min(
            1.0,
            max(
                0.1,
                float(
                    values.get(
                        "SCREENERS_CATALOG_MIN_COUNT_RATIO",
                        defaults.catalog_min_count_ratio,
                    )
                ),
            ),
        ),
        preview_stage_timeout_seconds=max(
            1.0,
            float(
                values.get(
                    "SCREENERS_PREVIEW_STAGE_TIMEOUT_SECONDS",
                    defaults.preview_stage_timeout_seconds,
                )
            ),
        ),
        preview_field_timeout_seconds=max(
            1.0,
            float(
                values.get(
                    "SCREENERS_PREVIEW_FIELD_TIMEOUT_SECONDS",
                    defaults.preview_field_timeout_seconds,
                )
            ),
        ),
        preview_symbol_concurrency=min(
            10,
            max(
                1,
                int(
                    values.get(
                        "SCREENERS_PREVIEW_SYMBOL_CONCURRENCY",
                        defaults.preview_symbol_concurrency,
                    )
                ),
            ),
        ),
        runtime_enabled=_bool(values.get("SCREENERS_RUNTIME_ENABLED"), defaults.runtime_enabled),
        runtime_max_active_definitions=min(
            20,
            max(
                1,
                int(
                    values.get(
                        "SCREENERS_RUNTIME_MAX_ACTIVE_DEFINITIONS",
                        defaults.runtime_max_active_definitions,
                    )
                ),
            ),
        ),
        runtime_history_concurrency=min(
            20,
            max(
                1,
                int(
                    values.get(
                        "SCREENERS_RUNTIME_HISTORY_CONCURRENCY",
                        defaults.runtime_history_concurrency,
                    )
                ),
            ),
        ),
        runtime_candidate_concurrency=min(
            100,
            max(
                1,
                int(
                    values.get(
                        "SCREENERS_RUNTIME_CANDIDATE_CONCURRENCY",
                        defaults.runtime_candidate_concurrency,
                    )
                ),
            ),
        ),
        runtime_detach_delay_seconds=max(
            0.0,
            float(
                values.get(
                    "SCREENERS_RUNTIME_DETACH_DELAY_SECONDS",
                    defaults.runtime_detach_delay_seconds,
                )
            ),
        ),
        runtime_session_check_interval_seconds=max(
            0.1,
            float(
                values.get(
                    "SCREENERS_RUNTIME_SESSION_CHECK_INTERVAL_SECONDS",
                    defaults.runtime_session_check_interval_seconds,
                )
            ),
        ),
        runtime_heartbeat_interval_seconds=max(
            0.1,
            float(
                values.get(
                    "SCREENERS_RUNTIME_HEARTBEAT_INTERVAL_SECONDS",
                    defaults.runtime_heartbeat_interval_seconds,
                )
            ),
        ),
        runtime_adapter_check_interval_seconds=max(
            0.1,
            float(
                values.get(
                    "SCREENERS_RUNTIME_ADAPTER_CHECK_INTERVAL_SECONDS",
                    defaults.runtime_adapter_check_interval_seconds,
                )
            ),
        ),
        runtime_reconnect_initial_seconds=max(
            0.0,
            float(
                values.get(
                    "SCREENERS_RUNTIME_RECONNECT_INITIAL_SECONDS",
                    defaults.runtime_reconnect_initial_seconds,
                )
            ),
        ),
        runtime_reconnect_max_seconds=max(
            0.1,
            float(
                values.get(
                    "SCREENERS_RUNTIME_RECONNECT_MAX_SECONDS",
                    defaults.runtime_reconnect_max_seconds,
                )
            ),
        ),
        runtime_trace_payload_bytes=max(
            1024,
            min(
                256 * 1024,
                int(
                    values.get(
                        "SCREENERS_RUNTIME_TRACE_PAYLOAD_BYTES",
                        defaults.runtime_trace_payload_bytes,
                    )
                ),
            ),
        ),
        catalog_stale_after_hours=max(
            1,
            int(
                values.get(
                    "SCREENERS_CATALOG_STALE_AFTER_HOURS",
                    defaults.catalog_stale_after_hours,
                )
            ),
        ),
        catalog_retry_attempts=min(
            5,
            max(
                1,
                int(
                    values.get(
                        "SCREENERS_CATALOG_RETRY_ATTEMPTS",
                        defaults.catalog_retry_attempts,
                    )
                ),
            ),
        ),
        catalog_retry_delay_seconds=max(
            0.0,
            float(
                values.get(
                    "SCREENERS_CATALOG_RETRY_DELAY_SECONDS",
                    defaults.catalog_retry_delay_seconds,
                )
            ),
        ),
        admin_preview_enabled=_bool(
            values.get("SCREENERS_ENABLED", values.get("SCREENERS_ADMIN_PREVIEW_ENABLED")),
            defaults.admin_preview_enabled,
        ),
        gateway_shared_secret=_optional(values.get("SCREENERS_GATEWAY_SHARED_SECRET")),
    )


__all__ = [
    "ScreenersSettings",
    "load_screeners_example_defaults",
    "load_screeners_settings",
]
