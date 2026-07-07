"""Configuration helpers for the Strategy Studio service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

_CLOUD_SERVICE_REGISTRY_KEY = "cloud:services:registry"


@dataclass(frozen=True)
class StrategyStudioServiceSettings:
    app_name: str = "Strategy Studio Service"
    version: str = "0.1.0"
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str | None = "/openapi.json"
    api_prefix: str = ""
    multi_workspace_enabled: bool = False
    default_owner_user_id: str = "guest"
    default_tenant_id: str = "public-cloud"
    default_workspace_id: str = "guest-default-workspace"
    default_workspace_name: str = "Guest Strategy Studio"
    default_workspace_strategy_name: str = "Guest Strategy Studio Workspace"
    # Runtime service endpoints must come from Redis service discovery.
    # This field is kept only for explicit in-process wiring in tests.
    market_data_service_url: str | None = None
    market_data_request_timeout: float = 10.0
    signal_channel: str = "strategy_studio.trade_signals"
    stage_job_channel: str = "strategy_studio.job"
    workflow_run_channel: str = "strategy_studio.run"
    redis_url: str | None = None
    service_discovery_enabled: bool = True
    service_discovery_registry_key: str = _CLOUD_SERVICE_REGISTRY_KEY
    service_registry_enabled: bool = True
    service_registry_name: str = "strategy-studio"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8112
    service_registry_url: str | None = None
    service_registry_key: str = _CLOUD_SERVICE_REGISTRY_KEY
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    websocket_auth_optional: bool = True
    websocket_channels: tuple[str, ...] = (
        "strategy_studio.research",
        "strategy_studio.run",
        "strategy_studio.job",
        "notifications",
    )
    bundle_signature_key_id: str = "studio-default"
    bundle_signature_secret: str = "strategy-studio-dev-signing-secret"
    coded_signal_execution_mode: str = "in_process"
    worker_container_mode: str = "process"
    worker_image: str | None = None
    worker_network: str | None = None
    worker_memory: str = "1024m"
    worker_cpus: str = "1.0"
    worker_pids_limit: int = 256
    worker_mount_app: bool = False
    worker_pool_enabled: bool = False
    worker_pool_container_count: int = 4
    worker_pool_container_concurrency: int = 8
    worker_pool_base_url_template: str = "http://cloud-strategy-studio-worker-{index}:8112"
    user_worker_concurrency: int = 2
    admin_user_worker_concurrency: int = 0
    cloud_platform_url: str | None = None
    cloud_service_shared_secret: str | None = None


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def _coerce_float(value: str | None, default: float) -> float:
    if value is None:
        return default
    text = value.strip()
    if not text:
        return default
    try:
        parsed = float(text)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _coerce_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    text = value.strip()
    if not text:
        return default
    try:
        parsed = int(text)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _coerce_non_negative_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    text = value.strip()
    if not text:
        return default
    try:
        parsed = int(text)
    except ValueError:
        return default
    return parsed if parsed >= 0 else default


def load_strategy_studio_service_settings(
    env: Mapping[str, str] | None = None,
) -> StrategyStudioServiceSettings:
    env_map = dict(env or {})
    env_map.update(os.environ)
    defaults = StrategyStudioServiceSettings()
    return StrategyStudioServiceSettings(
        app_name=env_map.get("STRATEGY_STUDIO_APP_NAME", defaults.app_name),
        version=env_map.get("STRATEGY_STUDIO_APP_VERSION", defaults.version),
        docs_url=env_map.get("STRATEGY_STUDIO_DOCS_URL", defaults.docs_url),
        redoc_url=env_map.get("STRATEGY_STUDIO_REDOC_URL", defaults.redoc_url),
        openapi_url=env_map.get("STRATEGY_STUDIO_OPENAPI_URL", defaults.openapi_url),
        api_prefix=env_map.get("STRATEGY_STUDIO_API_PREFIX", defaults.api_prefix),
        multi_workspace_enabled=bool(
            _parse_bool(env_map.get("STRATEGY_STUDIO_MULTI_WORKSPACE_ENABLED"))
            if env_map.get("STRATEGY_STUDIO_MULTI_WORKSPACE_ENABLED") is not None
            else defaults.multi_workspace_enabled
        ),
        default_owner_user_id=(
            env_map.get("STRATEGY_STUDIO_DEFAULT_OWNER_USER_ID", defaults.default_owner_user_id)
            or defaults.default_owner_user_id
        ),
        default_tenant_id=(
            env_map.get("STRATEGY_STUDIO_DEFAULT_TENANT_ID", defaults.default_tenant_id)
            or defaults.default_tenant_id
        ),
        default_workspace_id=(
            env_map.get("STRATEGY_STUDIO_DEFAULT_WORKSPACE_ID", defaults.default_workspace_id)
            or defaults.default_workspace_id
        ),
        default_workspace_name=(
            env_map.get("STRATEGY_STUDIO_DEFAULT_WORKSPACE_NAME", defaults.default_workspace_name)
            or defaults.default_workspace_name
        ),
        default_workspace_strategy_name=(
            env_map.get(
                "STRATEGY_STUDIO_DEFAULT_WORKSPACE_STRATEGY_NAME",
                defaults.default_workspace_strategy_name,
            )
            or defaults.default_workspace_strategy_name
        ),
        market_data_service_url=defaults.market_data_service_url,
        market_data_request_timeout=_coerce_float(
            env_map.get("STRATEGY_STUDIO_MARKET_DATA_REQUEST_TIMEOUT"),
            defaults.market_data_request_timeout,
        ),
        signal_channel=(
            env_map.get("STRATEGY_STUDIO_SIGNAL_CHANNEL", defaults.signal_channel)
            or defaults.signal_channel
        ),
        stage_job_channel=(
            env_map.get("STRATEGY_STUDIO_STAGE_JOB_CHANNEL", defaults.stage_job_channel)
            or defaults.stage_job_channel
        ),
        workflow_run_channel=(
            env_map.get("STRATEGY_STUDIO_WORKFLOW_RUN_CHANNEL", defaults.workflow_run_channel)
            or defaults.workflow_run_channel
        ),
        redis_url=(
            (env_map.get("STRATEGY_STUDIO_REDIS_URL") or "").strip()
            or defaults.redis_url
        ),
        service_discovery_enabled=bool(
            _parse_bool(env_map.get("STRATEGY_STUDIO_SERVICE_DISCOVERY_ENABLED"))
            if env_map.get("STRATEGY_STUDIO_SERVICE_DISCOVERY_ENABLED") is not None
            else defaults.service_discovery_enabled
        ),
        service_discovery_registry_key=(
            env_map.get(
                "STRATEGY_STUDIO_SERVICE_DISCOVERY_REGISTRY_KEY",
                defaults.service_discovery_registry_key,
            )
            or defaults.service_discovery_registry_key
        ),
        service_registry_enabled=bool(
            _parse_bool(env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_ENABLED"))
            if env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_ENABLED") is not None
            else defaults.service_registry_enabled
        ),
        service_registry_name=(
            env_map.get(
                "STRATEGY_STUDIO_SERVICE_REGISTRY_NAME", defaults.service_registry_name
            )
            or defaults.service_registry_name
        ),
        service_registry_scheme=(
            env_map.get(
                "STRATEGY_STUDIO_SERVICE_REGISTRY_SCHEME",
                defaults.service_registry_scheme,
            )
            or defaults.service_registry_scheme
        ),
        service_registry_host=(
            env_map.get(
                "STRATEGY_STUDIO_SERVICE_REGISTRY_HOST", defaults.service_registry_host
            )
            or defaults.service_registry_host
        ),
        service_registry_port=_coerce_int(
            env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_PORT"),
            defaults.service_registry_port,
        ),
        service_registry_url=(
            (env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_URL") or "").strip() or None
        ),
        service_registry_key=(
            env_map.get(
                "STRATEGY_STUDIO_SERVICE_REGISTRY_KEY", defaults.service_registry_key
            )
            or defaults.service_registry_key
        ),
        service_registry_heartbeat=_coerce_float(
            env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_HEARTBEAT"),
            defaults.service_registry_heartbeat,
        ),
        service_registry_registration_attempts=_coerce_int(
            env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"),
            defaults.service_registry_registration_attempts,
        ),
        service_registry_restart_mode=(
            (env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_RESTART_MODE") or "").strip()
            or None
        ),
        service_registry_docker_container=(
            (env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_DOCKER_CONTAINER") or "").strip()
            or None
        ),
        service_registry_docker_host=(
            (env_map.get("STRATEGY_STUDIO_SERVICE_REGISTRY_DOCKER_HOST") or "").strip()
            or None
        ),
        websocket_auth_optional=bool(
            _parse_bool(env_map.get("STRATEGY_STUDIO_WEBSOCKET_AUTH_OPTIONAL"))
            if env_map.get("STRATEGY_STUDIO_WEBSOCKET_AUTH_OPTIONAL") is not None
            else defaults.websocket_auth_optional
        ),
        websocket_channels=tuple(
            item.strip()
            for item in (
                env_map.get("STRATEGY_STUDIO_WEBSOCKET_CHANNELS")
                or ",".join(defaults.websocket_channels)
            ).split(",")
            if item.strip()
        ),
        bundle_signature_key_id=(
            (env_map.get("STRATEGY_STUDIO_BUNDLE_SIGNATURE_KEY_ID") or "").strip()
            or defaults.bundle_signature_key_id
        ),
        bundle_signature_secret=(
            (env_map.get("STRATEGY_STUDIO_BUNDLE_SIGNATURE_SECRET") or "").strip()
            or defaults.bundle_signature_secret
        ),
        coded_signal_execution_mode=(
            (env_map.get("STRATEGY_STUDIO_CODED_SIGNAL_EXECUTION_MODE") or "").strip().lower()
            or defaults.coded_signal_execution_mode
        ),
        worker_container_mode=(
            (env_map.get("STRATEGY_STUDIO_WORKER_CONTAINER_MODE") or "").strip().lower()
            or defaults.worker_container_mode
        ),
        worker_image=(
            (env_map.get("STRATEGY_STUDIO_WORKER_IMAGE") or "").strip()
            or defaults.worker_image
        ),
        worker_network=(
            (env_map.get("STRATEGY_STUDIO_WORKER_NETWORK") or "").strip()
            or defaults.worker_network
        ),
        worker_memory=(
            (env_map.get("STRATEGY_STUDIO_WORKER_MEMORY") or "").strip()
            or defaults.worker_memory
        ),
        worker_cpus=(
            (env_map.get("STRATEGY_STUDIO_WORKER_CPUS") or "").strip()
            or defaults.worker_cpus
        ),
        worker_pids_limit=_coerce_int(
            env_map.get("STRATEGY_STUDIO_WORKER_PIDS_LIMIT"),
            defaults.worker_pids_limit,
        ),
        worker_mount_app=bool(
            _parse_bool(env_map.get("STRATEGY_STUDIO_WORKER_MOUNT_APP"))
            if env_map.get("STRATEGY_STUDIO_WORKER_MOUNT_APP") is not None
            else defaults.worker_mount_app
        ),
        worker_pool_enabled=bool(
            _parse_bool(env_map.get("STRATEGY_STUDIO_WORKER_POOL_ENABLED"))
            if env_map.get("STRATEGY_STUDIO_WORKER_POOL_ENABLED") is not None
            else defaults.worker_pool_enabled
        ),
        worker_pool_container_count=_coerce_int(
            env_map.get("STRATEGY_STUDIO_WORKER_POOL_CONTAINER_COUNT"),
            defaults.worker_pool_container_count,
        ),
        worker_pool_container_concurrency=_coerce_int(
            env_map.get("STRATEGY_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY"),
            defaults.worker_pool_container_concurrency,
        ),
        worker_pool_base_url_template=(
            (env_map.get("STRATEGY_STUDIO_WORKER_POOL_BASE_URL_TEMPLATE") or "").strip()
            or defaults.worker_pool_base_url_template
        ),
        user_worker_concurrency=_coerce_int(
            env_map.get("STRATEGY_STUDIO_USER_WORKER_CONCURRENCY"),
            defaults.user_worker_concurrency,
        ),
        admin_user_worker_concurrency=_coerce_non_negative_int(
            env_map.get("STRATEGY_STUDIO_ADMIN_USER_WORKER_CONCURRENCY"),
            defaults.admin_user_worker_concurrency,
        ),
        cloud_platform_url=(
            (env_map.get("STRATEGY_STUDIO_CLOUD_PLATFORM_URL") or env_map.get("CLOUD_PLATFORM_URL") or "").strip()
            or None
        ),
        cloud_service_shared_secret=(
            (
                env_map.get("STRATEGY_STUDIO_CLOUD_SERVICE_SHARED_SECRET")
                or env_map.get("CLOUD_SERVICE_SHARED_SECRET")
                or ""
            ).strip()
            or None
        ),
    )
