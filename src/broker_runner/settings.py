"""Broker runner service settings."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import parse_qs, urlparse

from src.broker_runner.plugin_loader import DEFAULT_ADAPTER_ENTRYPOINT
from src.broker_runner.profile_models import AdapterProfileError, validate_profile_id
from src.broker_runner.profile_settings import (
    parse_enabled_profiles,
    parse_strict_bool,
    profile_settings,
)
from ati_shared_sdk.redis_client.settings import RedisSettings


_TRUTHY = {"1", "true", "yes", "on"}
DEFAULT_APP_NAME = "Broker Runner Service"
DEFAULT_VERSION = "0.1.0"


@dataclass(slots=True)
class BrokerRunnerSettings:
    app_name: str = "Broker Runner Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/redoc"
    openapi_url: str | None = "/openapi.json"
    host: str = "127.0.0.1"
    port: int = 8115
    redis_url: str | None = None
    event_channel_prefix: str = "broker_runner"
    adapter_entrypoint: str = DEFAULT_ADAPTER_ENTRYPOINT
    profile_registry_enabled: bool = False
    database_profile_registry_enabled: bool = False
    credential_kek_base64: str | None = None
    credential_kek_version: str = "v1"
    admin_api_token: str | None = None
    account_hmac_key_base64: str | None = None
    options_certificates_json: str = "[]"
    options_calendar_rules_json: str = "[]"
    controlled_profiles_enabled: bool = False
    profile_state_root: str = "data/broker-profile-state"
    inactive_profile_fund_collection_enabled: bool = False
    inactive_profile_poll_seconds: float = 60.0
    enabled_adapter_ids: tuple[str, ...] = ()
    default_adapter_id: str | None = None
    active_adapter_redis_key: str = "broker_runner:active_adapter_id"
    service_registry_enabled: bool = True
    service_registry_name: str = "broker-runner"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8115
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    request_timeout_seconds: float = 20.0
    stream_queue_size: int = 128

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "BrokerRunnerSettings":
        source = env if env is not None else os.environ
        registry_enabled = parse_strict_bool(
            source.get("BROKER_RUNNER_PROFILE_REGISTRY_ENABLED"),
            name="BROKER_RUNNER_PROFILE_REGISTRY_ENABLED",
            default=False,
        )
        database_registry_enabled = parse_strict_bool(
            source.get("BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED"),
            name="BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED",
            default=False,
        )
        if database_registry_enabled and not source.get("MARIADB_URL"):
            raise AdapterProfileError(
                "broker_profile_database_unavailable",
                "MARIADB_URL is required for the database profile registry",
            )
        if database_registry_enabled and not source.get("BROKER_RUNNER_CREDENTIAL_KEY"):
            raise AdapterProfileError(
                "broker_profile_credential_key_missing",
                "BROKER_RUNNER_CREDENTIAL_KEY is required for the database profile registry",
            )
        if database_registry_enabled and not source.get("BROKER_RUNNER_ADMIN_TOKEN"):
            raise AdapterProfileError(
                "broker_profile_admin_token_missing",
                "BROKER_RUNNER_ADMIN_TOKEN is required for the database profile registry",
            )
        if database_registry_enabled:
            registry_enabled = True
        enabled_adapter_ids: tuple[str, ...] = ()
        default_adapter_id: str | None = None
        if registry_enabled and not database_registry_enabled:
            enabled_adapter_ids = parse_enabled_profiles(
                source.get("BROKER_RUNNER_ENABLED_ADAPTERS")
            )
            for profile_id in enabled_adapter_ids:
                validate_profile_id(profile_id)
            default_adapter_id = validate_profile_id(
                str(source.get("BROKER_RUNNER_DEFAULT_ADAPTER_ID") or "")
            )
            if default_adapter_id not in enabled_adapter_ids:
                raise AdapterProfileError(
                    "broker_default_profile_not_enabled",
                    "BROKER_RUNNER_DEFAULT_ADAPTER_ID must be enabled",
                )
        return cls(
            app_name=source.get("BROKER_RUNNER_APP_NAME", DEFAULT_APP_NAME),
            version=source.get("BROKER_RUNNER_APP_VERSION", DEFAULT_VERSION),
            debug=_bool(source.get("BROKER_RUNNER_APP_DEBUG"), False),
            docs_url=_optional(source.get("BROKER_RUNNER_DOCS_URL"), "/docs"),
            redoc_url=_optional(source.get("BROKER_RUNNER_REDOC_URL"), "/redoc"),
            openapi_url=_optional(source.get("BROKER_RUNNER_OPENAPI_URL"), "/openapi.json"),
            host=source.get("BROKER_RUNNER_HOST", "127.0.0.1"),
            port=_int(source.get("BROKER_RUNNER_PORT"), 8115),
            redis_url=_optional(source.get("BROKER_RUNNER_REDIS_URL") or source.get("REDIS_URL")),
            event_channel_prefix=source.get("BROKER_RUNNER_EVENT_CHANNEL_PREFIX", "broker_runner"),
            adapter_entrypoint=source.get(
                "BROKER_RUNNER_ADAPTER_ENTRYPOINT", DEFAULT_ADAPTER_ENTRYPOINT
            ),
            profile_registry_enabled=registry_enabled,
            database_profile_registry_enabled=database_registry_enabled,
            credential_kek_base64=_optional(source.get("BROKER_RUNNER_CREDENTIAL_KEY")),
            credential_kek_version=(
                str(source.get("BROKER_RUNNER_CREDENTIAL_KEY_VERSION") or "v1").strip()
                or "v1"
            ),
            admin_api_token=_optional(source.get("BROKER_RUNNER_ADMIN_TOKEN")),
            account_hmac_key_base64=_optional(
                source.get("BROKER_RUNNER_ACCOUNT_HMAC_KEY")
            ),
            options_certificates_json=source.get("BROKER_RUNNER_OPTIONS_CERTIFICATES", "[]"),
            options_calendar_rules_json=source.get("BROKER_RUNNER_OPTIONS_CALENDAR_RULES", "[]"),
            controlled_profiles_enabled=_bool(
                source.get("BROKER_RUNNER_CONTROLLED_PROFILES_ENABLED"), False
            ),
            profile_state_root=(
                str(source.get("BROKER_RUNNER_PROFILE_STATE_ROOT") or "data/broker-profile-state").strip()
                or "data/broker-profile-state"
            ),
            inactive_profile_fund_collection_enabled=_bool(
                source.get("BROKER_RUNNER_INACTIVE_PROFILE_FUND_COLLECTION_ENABLED"),
                False,
            ),
            inactive_profile_poll_seconds=_float(
                source.get("BROKER_RUNNER_INACTIVE_PROFILE_POLL_SECONDS"), 60.0
            ),
            enabled_adapter_ids=enabled_adapter_ids,
            default_adapter_id=default_adapter_id,
            active_adapter_redis_key=(
                str(
                    source.get(
                        "BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY",
                        "broker_runner:active_adapter_id",
                    )
                ).strip()
                or "broker_runner:active_adapter_id"
            ),
            service_registry_enabled=_bool(
                source.get("BROKER_RUNNER_SERVICE_REGISTRY_ENABLED"), True
            ),
            service_registry_name=source.get(
                "BROKER_RUNNER_SERVICE_REGISTRY_NAME", "broker-runner"
            ),
            service_registry_scheme=source.get(
                "BROKER_RUNNER_SERVICE_REGISTRY_SCHEME", "http"
            ),
            service_registry_host=source.get(
                "BROKER_RUNNER_SERVICE_REGISTRY_HOST", "127.0.0.1"
            ),
            service_registry_port=_int(
                source.get("BROKER_RUNNER_SERVICE_REGISTRY_PORT"), 8115
            ),
            service_registry_url=_optional(source.get("BROKER_RUNNER_SERVICE_REGISTRY_URL")),
            service_registry_key=source.get(
                "BROKER_RUNNER_SERVICE_REGISTRY_KEY", "services:registry"
            ),
            service_registry_heartbeat=_float(
                source.get("BROKER_RUNNER_SERVICE_REGISTRY_HEARTBEAT"), 30.0
            ),
            service_registry_registration_attempts=_int(
                source.get("BROKER_RUNNER_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"), 10
            ),
            service_registry_restart_mode=_optional(
                source.get("BROKER_RUNNER_SERVICE_REGISTRY_RESTART_MODE")
            ),
            service_registry_docker_container=_optional(
                source.get("BROKER_RUNNER_SERVICE_REGISTRY_DOCKER_CONTAINER")
            ),
            service_registry_docker_host=_optional(
                source.get("BROKER_RUNNER_SERVICE_REGISTRY_DOCKER_HOST")
            ),
            request_timeout_seconds=_float(
                source.get("BROKER_RUNNER_REQUEST_TIMEOUT_SECONDS"), 20.0
            ),
            stream_queue_size=_int(source.get("BROKER_RUNNER_STREAM_QUEUE_SIZE"), 128),
        )

    def redis_settings(self) -> RedisSettings | None:
        if not self.redis_url:
            return None
        return _redis_settings_from_url(self.redis_url)

    def adapter_settings(self, env: Mapping[str, str] | None = None) -> dict[str, object]:
        source = env if env is not None else os.environ
        prefix = "BROKER_RUNNER_SIM_"
        settings: dict[str, object] = {
            "account": source.get(f"{prefix}ACCOUNT", "SIM-001"),
            "currency": source.get(f"{prefix}CURRENCY", "USD"),
            "initial_cash": _float(source.get(f"{prefix}INITIAL_CASH"), 1_000_000.0),
            "commission_per_order": _float(source.get(f"{prefix}COMMISSION_PER_ORDER"), 1.0),
            "slippage_bps": _float(source.get(f"{prefix}SLIPPAGE_BPS"), 1.0),
            "seed": _int(source.get(f"{prefix}SEED"), 20260701),
        }
        for key, value in source.items():
            if key.startswith("BROKER_RUNNER_IB_"):
                settings[key.removeprefix("BROKER_RUNNER_").lower()] = value
        return settings

    def profile_settings(
        self, profile_id: str, env: Mapping[str, str] | None = None
    ) -> dict[str, object]:
        return profile_settings(profile_id, env if env is not None else os.environ)


def _optional(value: str | None, default: str | None = None) -> str | None:
    if value is None:
        return default
    text = value.strip().strip('"').strip("'")
    return text or None


def _bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _int(value: str | None, default: int) -> int:
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(str(value).strip())
    except ValueError:
        return default


def _float(value: str | None, default: float) -> float:
    if value is None or str(value).strip() == "":
        return default
    try:
        return float(str(value).strip())
    except ValueError:
        return default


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
        settings.db = int(parsed.path.strip("/"))
    settings.use_ssl = parsed.scheme == "rediss"
    query = parse_qs(parsed.query, keep_blank_values=True)
    for raw_key, raw_values in query.items():
        value = raw_values[-1] if raw_values else ""
        if raw_key == "socket_timeout":
            settings.socket_timeout = _float(value, 30.0)
        elif raw_key == "socket_connect_timeout":
            settings.socket_connect_timeout = _float(value, 30.0)
        elif raw_key:
            settings.extra_options[raw_key] = value
    return settings
