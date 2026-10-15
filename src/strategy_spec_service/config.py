"""Configuration helpers for the Strategy Spec service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ati_shared_sdk.common.env_shared import parse_env_file
from ati_shared_sdk.common.license_state import default_cloud_gateway_url

__all__ = [
    "StrategySpecServiceSettings",
    "load_strategy_spec_service_example_defaults",
    "load_strategy_spec_service_settings",
]


_ENV_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "strategy_spec_service.env.example"
)
_TRUTHY = {"1", "true", "yes", "on"}


@dataclass(slots=True, frozen=True)
class StrategySpecServiceSettings:
    app_name: str = "Strategy Spec Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    request_id_header: str = "X-Request-ID"
    service_registry_enabled: bool = True
    service_registry_name: str = "strategy-spec"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8114
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    cloud_base_url: str | None = default_cloud_gateway_url()
    service_discovery_enabled: bool = True
    service_discovery_registry_key: str = "services:registry"
    orders_service_url: str | None = None
    orders_request_timeout: float = 10.0
    screeners_gateway_shared_secret: str | None = None
    risk_service_url: str | None = None
    risk_request_timeout: float = 10.0
    market_data_service_url: str | None = None
    market_data_request_timeout: float = 10.0
    runtime_heartbeat_interval_seconds: float = 15.0
    runtime_evaluation_scheduler_enabled: bool = False
    runtime_evaluation_scheduler_poll_interval_seconds: float = 60.0
    bundle_signature_key_id: str = "studio-default"
    bundle_signature_secret: str = "strategy-studio-dev-signing-secret"
    require_bundle_signature: bool = True
    ml_bundle_signature_key_id: str = "ml-research-local"
    ml_bundle_signature_secret: str = ""
    require_ml_bundle_signature: bool = True
    ml_inference_runtime_url: str | None = "http://ml-inference-runtime:8120"
    ml_inference_runtime_timeout: float = 5.0
    ml_observation_signing_key_id: str = "local-spec-runtime-observation"
    ml_observation_signing_secret: str = ""
    cloud_service_shared_secret: str | None = None


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _normalize_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    resolved: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        resolved[key] = value if isinstance(value, str) else str(value)
    return resolved


def load_strategy_spec_service_example_defaults() -> dict[str, str]:
    if _ENV_PATH.exists():
        return parse_env_file(_ENV_PATH)
    defaults = StrategySpecServiceSettings()
    return {
        "STRATEGY_SPEC_APP_NAME": defaults.app_name,
        "STRATEGY_SPEC_APP_VERSION": defaults.version,
        "STRATEGY_SPEC_APP_DEBUG": "false",
        "STRATEGY_SPEC_DOCS_URL": defaults.docs_url or "",
        "STRATEGY_SPEC_REDOC_URL": defaults.redoc_url or "",
        "STRATEGY_SPEC_OPENAPI_URL": defaults.openapi_url,
        "STRATEGY_SPEC_REQUEST_ID_HEADER": defaults.request_id_header,
        "STRATEGY_SPEC_SERVICE_REGISTRY_ENABLED": (
            "true" if defaults.service_registry_enabled else "false"
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "STRATEGY_SPEC_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "STRATEGY_SPEC_SERVICE_REGISTRY_HOST": defaults.service_registry_host,
        "STRATEGY_SPEC_SERVICE_REGISTRY_PORT": str(defaults.service_registry_port),
        "STRATEGY_SPEC_SERVICE_REGISTRY_URL": defaults.service_registry_url or "",
        "STRATEGY_SPEC_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "STRATEGY_SPEC_SERVICE_REGISTRY_HEARTBEAT": str(
            defaults.service_registry_heartbeat
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": str(
            defaults.service_registry_registration_attempts
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_RESTART_MODE": (
            defaults.service_registry_restart_mode or ""
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_DOCKER_CONTAINER": (
            defaults.service_registry_docker_container or ""
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_DOCKER_HOST": (
            defaults.service_registry_docker_host or ""
        ),
        "SERVICE_DISCOVERY_ENABLED": (
            "true" if defaults.service_discovery_enabled else "false"
        ),
        "SERVICE_DISCOVERY_REGISTRY_KEY": defaults.service_discovery_registry_key,
        "ORDERS_SERVICE_URL": defaults.orders_service_url or "",
        "ORDERS_SERVICE_TIMEOUT": str(defaults.orders_request_timeout),
        "RISK_SERVICE_URL": defaults.risk_service_url or "",
        "RISK_SERVICE_TIMEOUT": str(defaults.risk_request_timeout),
        "MARKET_DATA_SERVICE_URL": defaults.market_data_service_url or "",
        "MARKET_DATA_SERVICE_TIMEOUT": str(defaults.market_data_request_timeout),
        "STRATEGY_SPEC_RUNTIME_HEARTBEAT_INTERVAL_SECONDS": str(
            defaults.runtime_heartbeat_interval_seconds
        ),
        "SPEC_RUNTIME_EVALUATION_SCHEDULER_ENABLED": (
            "true" if defaults.runtime_evaluation_scheduler_enabled else "false"
        ),
        "SPEC_RUNTIME_EVALUATION_SCHEDULER_POLL_INTERVAL_SECONDS": str(
            defaults.runtime_evaluation_scheduler_poll_interval_seconds
        ),
        "STRATEGY_SPEC_BUNDLE_SIGNATURE_KEY_ID": defaults.bundle_signature_key_id,
        "STRATEGY_SPEC_BUNDLE_SIGNATURE_SECRET": defaults.bundle_signature_secret,
        "STRATEGY_SPEC_REQUIRE_BUNDLE_SIGNATURE": (
            "true" if defaults.require_bundle_signature else "false"
        ),
        "STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_KEY_ID": defaults.ml_bundle_signature_key_id,
        "STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET": defaults.ml_bundle_signature_secret,
        "STRATEGY_SPEC_REQUIRE_ML_BUNDLE_SIGNATURE": (
            "true" if defaults.require_ml_bundle_signature else "false"
        ),
        "ML_INFERENCE_RUNTIME_URL": defaults.ml_inference_runtime_url or "",
        "ML_INFERENCE_RUNTIME_TIMEOUT": str(defaults.ml_inference_runtime_timeout),
        "STRATEGY_SPEC_ML_OBSERVATION_SIGNING_KEY_ID": (
            defaults.ml_observation_signing_key_id
        ),
        "STRATEGY_SPEC_ML_OBSERVATION_SIGNING_SECRET": (
            defaults.ml_observation_signing_secret
        ),
        "STRATEGY_SPEC_CLOUD_SERVICE_SHARED_SECRET": defaults.cloud_service_shared_secret or "",
    }


def load_strategy_spec_service_settings(
    env: Mapping[str, object] | None = None,
) -> StrategySpecServiceSettings:
    env_map = load_strategy_spec_service_example_defaults()
    env_map.update(_normalize_env(env))
    defaults = StrategySpecServiceSettings()
    return StrategySpecServiceSettings(
        screeners_gateway_shared_secret=env_map.get("SCREENERS_GATEWAY_SHARED_SECRET") or None,
        app_name=env_map.get("STRATEGY_SPEC_APP_NAME", defaults.app_name),
        version=env_map.get("STRATEGY_SPEC_APP_VERSION", defaults.version),
        debug=_coerce_bool(
            env_map.get("STRATEGY_SPEC_APP_DEBUG"),
            default=defaults.debug,
        ),
        docs_url=env_map.get("STRATEGY_SPEC_DOCS_URL", defaults.docs_url or "") or None,
        redoc_url=env_map.get("STRATEGY_SPEC_REDOC_URL", defaults.redoc_url or "") or None,
        openapi_url=env_map.get("STRATEGY_SPEC_OPENAPI_URL", defaults.openapi_url),
        request_id_header=env_map.get(
            "STRATEGY_SPEC_REQUEST_ID_HEADER", defaults.request_id_header
        ),
        service_registry_enabled=_coerce_bool(
            env_map.get("STRATEGY_SPEC_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env_map.get(
            "STRATEGY_SPEC_SERVICE_REGISTRY_NAME",
            defaults.service_registry_name,
        ),
        service_registry_scheme=env_map.get(
            "STRATEGY_SPEC_SERVICE_REGISTRY_SCHEME",
            defaults.service_registry_scheme,
        ),
        service_registry_host=env_map.get(
            "STRATEGY_SPEC_SERVICE_REGISTRY_HOST",
            defaults.service_registry_host,
        ),
        service_registry_port=int(
            env_map.get(
                "STRATEGY_SPEC_SERVICE_REGISTRY_PORT",
                str(defaults.service_registry_port),
            )
        ),
        service_registry_url=(
            env_map.get(
                "STRATEGY_SPEC_SERVICE_REGISTRY_URL",
                defaults.service_registry_url or "",
            )
            or None
        ),
        service_registry_key=env_map.get(
            "STRATEGY_SPEC_SERVICE_REGISTRY_KEY",
            defaults.service_registry_key,
        ),
        service_registry_heartbeat=float(
            env_map.get(
                "STRATEGY_SPEC_SERVICE_REGISTRY_HEARTBEAT",
                str(defaults.service_registry_heartbeat),
            )
        ),
        service_registry_registration_attempts=max(
            1,
            int(
                env_map.get(
                    "STRATEGY_SPEC_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
                    str(defaults.service_registry_registration_attempts),
                )
            ),
        ),
        service_registry_restart_mode=(
            env_map.get(
                "STRATEGY_SPEC_SERVICE_REGISTRY_RESTART_MODE",
                defaults.service_registry_restart_mode or "",
            )
            or None
        ),
        service_registry_docker_container=(
            env_map.get(
                "STRATEGY_SPEC_SERVICE_REGISTRY_DOCKER_CONTAINER",
                defaults.service_registry_docker_container or "",
            )
            or None
        ),
        service_registry_docker_host=(
            env_map.get(
                "STRATEGY_SPEC_SERVICE_REGISTRY_DOCKER_HOST",
                defaults.service_registry_docker_host or "",
            )
            or None
        ),
        cloud_base_url=(
            env_map.get("ATI_CLOUD_GATEWAY_INTERNAL_URL")
            or default_cloud_gateway_url()
        ).strip().rstrip("/"),
        service_discovery_enabled=_coerce_bool(
            env_map.get("SERVICE_DISCOVERY_ENABLED"),
            default=defaults.service_discovery_enabled,
        ),
        service_discovery_registry_key=(
            env_map.get(
                "SERVICE_DISCOVERY_REGISTRY_KEY",
                defaults.service_discovery_registry_key,
            )
            or defaults.service_discovery_registry_key
        ),
        orders_service_url=(env_map.get("ORDERS_SERVICE_URL") or "").strip() or None,
        orders_request_timeout=float(
            env_map.get(
                "ORDERS_SERVICE_TIMEOUT",
                str(defaults.orders_request_timeout),
            )
        ),
        risk_service_url=(env_map.get("RISK_SERVICE_URL") or "").strip() or None,
        risk_request_timeout=float(
            env_map.get(
                "RISK_SERVICE_TIMEOUT",
                str(defaults.risk_request_timeout),
            )
        ),
        market_data_service_url=(
            env_map.get("MARKET_DATA_SERVICE_URL")
            or env_map.get("MARKET_DATA_BASE_URL")
            or env_map.get("STRATEGY_SPEC_MARKET_DATA_SERVICE_URL")
            or ""
        ).strip()
        or None,
        market_data_request_timeout=float(
            env_map.get(
                "MARKET_DATA_SERVICE_TIMEOUT",
                str(defaults.market_data_request_timeout),
            )
        ),
        runtime_heartbeat_interval_seconds=float(
            env_map.get(
                "STRATEGY_SPEC_RUNTIME_HEARTBEAT_INTERVAL_SECONDS",
                str(defaults.runtime_heartbeat_interval_seconds),
            )
        ),
        runtime_evaluation_scheduler_enabled=_coerce_bool(
            env_map.get("SPEC_RUNTIME_EVALUATION_SCHEDULER_ENABLED"),
            default=defaults.runtime_evaluation_scheduler_enabled,
        ),
        runtime_evaluation_scheduler_poll_interval_seconds=float(
            env_map.get(
                "SPEC_RUNTIME_EVALUATION_SCHEDULER_POLL_INTERVAL_SECONDS",
                str(defaults.runtime_evaluation_scheduler_poll_interval_seconds),
            )
        ),
        bundle_signature_key_id=env_map.get(
            "STRATEGY_SPEC_BUNDLE_SIGNATURE_KEY_ID",
            defaults.bundle_signature_key_id,
        ),
        bundle_signature_secret=env_map.get(
            "STRATEGY_SPEC_BUNDLE_SIGNATURE_SECRET",
            defaults.bundle_signature_secret,
        ),
        require_bundle_signature=_coerce_bool(
            env_map.get("STRATEGY_SPEC_REQUIRE_BUNDLE_SIGNATURE"),
            default=defaults.require_bundle_signature,
        ),
        ml_bundle_signature_key_id=env_map.get(
            "STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_KEY_ID",
            defaults.ml_bundle_signature_key_id,
        ),
        ml_bundle_signature_secret=env_map.get(
            "STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET",
            defaults.ml_bundle_signature_secret,
        ),
        require_ml_bundle_signature=_coerce_bool(
            env_map.get("STRATEGY_SPEC_REQUIRE_ML_BUNDLE_SIGNATURE"),
            default=defaults.require_ml_bundle_signature,
        ),
        ml_inference_runtime_url=(
            env_map.get(
                "ML_INFERENCE_RUNTIME_URL",
                defaults.ml_inference_runtime_url or "",
            ).strip()
            or None
        ),
        ml_inference_runtime_timeout=max(
            0.5,
            float(
                env_map.get(
                    "ML_INFERENCE_RUNTIME_TIMEOUT",
                    str(defaults.ml_inference_runtime_timeout),
                )
            ),
        ),
        ml_observation_signing_key_id=env_map.get(
            "STRATEGY_SPEC_ML_OBSERVATION_SIGNING_KEY_ID",
            defaults.ml_observation_signing_key_id,
        ),
        ml_observation_signing_secret=env_map.get(
            "STRATEGY_SPEC_ML_OBSERVATION_SIGNING_SECRET",
            defaults.ml_observation_signing_secret,
        ),
        cloud_service_shared_secret=(
            env_map.get("STRATEGY_SPEC_CLOUD_SERVICE_SHARED_SECRET")
            or env_map.get("CLOUD_SERVICE_SHARED_SECRET")
            or defaults.cloud_service_shared_secret
            or None
        ),
    )
