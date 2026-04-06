"""Configuration helpers for the audit service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class AuditServiceSettings:
    app_name: str = "Audit Service"
    version: str = "0.1.0"
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str | None = "/openapi.json"
    api_prefix: str = ""
    events_retention_limit: int = 200000
    max_ingest_batch: int = 1000
    ai_report_max_events: int = 5000
    collector_url: str | None = None
    collector_timeout_seconds: float = 2.0
    api_service_url: str | None = None
    api_timeout_seconds: float = 2.0
    api_auth_token: str | None = None
    llm_api_timeout_seconds: float = 120.0
    orders_service_url: str | None = None
    account_service_url: str | None = None
    service_registry_enabled: bool = True
    service_registry_name: str = "audit"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8109
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None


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


def _coerce_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    text = value.strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _normalize_service_url(
    value: str | None,
    *,
    host: str = "127.0.0.1",
    port: int,
) -> str:
    if value is not None:
        normalized = value.strip().rstrip("/")
        if normalized:
            return normalized
    host_value = host.strip() or "127.0.0.1"
    if host_value in {"0.0.0.0", "::"}:
        host_value = "127.0.0.1"
    return f"http://{host_value}:{port}"


def load_audit_service_settings(env: Mapping[str, str] | None = None) -> AuditServiceSettings:
    env_map = dict(env or {})
    env_map.update(os.environ)
    defaults = AuditServiceSettings()
    collector_url = _normalize_service_url(
        env_map.get("AUDIT_COLLECTOR_URL")
        or env_map.get("SERVICE_WATCHDOG_COLLECTOR_URL"),
        port=8110,
    )
    api_service_url = (
        env_map.get("AUDIT_API_SERVICE_URL")
        or env_map.get("API_SERVICE_URL")
        or ""
    ).strip()
    api_auth_token = (
        env_map.get("AUDIT_API_AUTH_TOKEN")
        or env_map.get("API_AUTH_TOKEN")
        or ""
    ).strip()
    orders_service_url = (
        env_map.get("AUDIT_ORDERS_SERVICE_URL")
        or env_map.get("ORDERS_SERVICE_URL")
        or "http://algo-trader-orders:8101"
    ).strip()
    account_service_url = (
        env_map.get("AUDIT_ACCOUNT_SERVICE_URL")
        or env_map.get("ACCOUNT_SERVICE_URL")
        or "http://algo-trader-account:8100"
    ).strip()
    return AuditServiceSettings(
        app_name=env_map.get("AUDIT_APP_NAME", defaults.app_name),
        version=env_map.get("AUDIT_APP_VERSION", defaults.version),
        docs_url=env_map.get("AUDIT_DOCS_URL", defaults.docs_url),
        redoc_url=env_map.get("AUDIT_REDOC_URL", defaults.redoc_url),
        openapi_url=env_map.get("AUDIT_OPENAPI_URL", defaults.openapi_url),
        api_prefix=env_map.get("AUDIT_API_PREFIX", defaults.api_prefix),
        events_retention_limit=_coerce_int(
            env_map.get("AUDIT_EVENTS_RETENTION_LIMIT"), defaults.events_retention_limit
        ),
        max_ingest_batch=_coerce_int(
            env_map.get("AUDIT_MAX_INGEST_BATCH"), defaults.max_ingest_batch
        ),
        ai_report_max_events=_coerce_int(
            env_map.get("AUDIT_AI_REPORT_MAX_EVENTS"), defaults.ai_report_max_events
        ),
        collector_url=collector_url,
        collector_timeout_seconds=_coerce_float(
            env_map.get("AUDIT_COLLECTOR_TIMEOUT_SECONDS"),
            defaults.collector_timeout_seconds,
        ),
        api_service_url=api_service_url or None,
        api_timeout_seconds=_coerce_float(
            env_map.get("AUDIT_API_TIMEOUT_SECONDS"),
            defaults.api_timeout_seconds,
        ),
        api_auth_token=api_auth_token or None,
        llm_api_timeout_seconds=_coerce_float(
            env_map.get("AUDIT_LLM_API_TIMEOUT_SECONDS"),
            defaults.llm_api_timeout_seconds,
        ),
        orders_service_url=orders_service_url or None,
        account_service_url=account_service_url or None,
        service_registry_enabled=_coerce_bool(
            env_map.get("AUDIT_SERVICE_REGISTRY_ENABLED"),
            defaults.service_registry_enabled,
        ),
        service_registry_name=(
            env_map.get("AUDIT_SERVICE_REGISTRY_NAME", defaults.service_registry_name)
            or defaults.service_registry_name
        ),
        service_registry_scheme=(
            env_map.get(
                "AUDIT_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
            )
            or defaults.service_registry_scheme
        ),
        service_registry_host=(
            env_map.get("AUDIT_SERVICE_REGISTRY_HOST", defaults.service_registry_host)
            or defaults.service_registry_host
        ),
        service_registry_port=_coerce_int(
            env_map.get("AUDIT_SERVICE_REGISTRY_PORT"),
            defaults.service_registry_port,
        ),
        service_registry_url=(
            (env_map.get("AUDIT_SERVICE_REGISTRY_URL") or "").strip() or None
        ),
        service_registry_key=(
            env_map.get("AUDIT_SERVICE_REGISTRY_KEY", defaults.service_registry_key)
            or defaults.service_registry_key
        ),
        service_registry_heartbeat=_coerce_float(
            env_map.get("AUDIT_SERVICE_REGISTRY_HEARTBEAT"),
            defaults.service_registry_heartbeat,
        ),
        service_registry_registration_attempts=_coerce_int(
            env_map.get("AUDIT_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"),
            defaults.service_registry_registration_attempts,
        ),
        service_registry_restart_mode=(
            (env_map.get("AUDIT_SERVICE_REGISTRY_RESTART_MODE") or "").strip() or None
        ),
        service_registry_docker_container=(
            (env_map.get("AUDIT_SERVICE_REGISTRY_DOCKER_CONTAINER") or "").strip()
            or None
        ),
        service_registry_docker_host=(
            (env_map.get("AUDIT_SERVICE_REGISTRY_DOCKER_HOST") or "").strip() or None
        ),
    )
