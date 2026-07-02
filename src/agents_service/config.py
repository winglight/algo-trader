"""Configuration for Agents Service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse, urlunparse

from src.common.env_shared import parse_env_file

__all__ = ["AgentsServiceSettings", "load_agents_service_settings"]

_ENV_EXAMPLE_PATH = Path(__file__).resolve().parents[2] / "config" / "agents_service.env.example"
_TRUTHY = {"1", "true", "yes", "on"}
_CONTAINER_STRATEGY_STUDIO_HOSTS = {"strategy-studio-service", "cloud-strategy-studio-service"}
_LOCAL_STRATEGY_STUDIO_HOSTS = {"127.0.0.1", "localhost", "0.0.0.0"}


@dataclass(slots=True, frozen=True)
class AgentsServiceSettings:
    app_name: str = "Agents Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    request_id_header: str = "X-Request-ID"
    data_path: str = "data/agents_service"
    log_dir: str = "logs/agents_service"
    audit_enabled: bool = True
    guest_access_enabled: bool = True
    default_agent: str = "strategy_studio_agent"
    strategy_studio_url: str = "http://127.0.0.1:8112"
    llm_provider_config_path: str = "data/agents_service/llm_providers.json"
    prompt_templates_path: str = "data/agents_service/prompt_templates.json"
    chat_session_path: str = "data/agents_service/chat_sessions.json"
    action_run_path: str = "data/agents_service/action_runs.json"
    agent_registry_path: str = "data/agents_service/agents.json"
    service_registry_enabled: bool = True
    service_registry_name: str = "agents"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8113
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    session_updates_channel: str = "agents.session"
    run_updates_channel: str = "agents.run"
    cloud_platform_url: str | None = None
    cloud_service_shared_secret: str | None = None
    llm_tokens_per_credit: int = 1000


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _running_in_container(env: Mapping[str, str]) -> bool:
    if env.get("DOCKER_CONTAINER", "").strip().lower() in _TRUTHY:
        return True
    return Path("/.dockerenv").exists()


def _normalize_strategy_studio_url(url: str, env: Mapping[str, str]) -> str:
    value = (url or "").strip()
    if not value:
        return value
    parsed = urlparse(value)
    if _running_in_container(env):
        if parsed.hostname not in _LOCAL_STRATEGY_STUDIO_HOSTS:
            return value
        container_host = env.get("AGENTS_CONTAINER_STRATEGY_STUDIO_HOST", "cloud-strategy-studio-service").strip()
        if not container_host:
            container_host = "cloud-strategy-studio-service"
        netloc = parsed.netloc.replace(parsed.hostname or "", container_host, 1)
        return urlunparse(parsed._replace(netloc=netloc))
    if parsed.hostname not in _CONTAINER_STRATEGY_STUDIO_HOSTS:
        return value
    netloc = parsed.netloc.replace(parsed.hostname, "127.0.0.1", 1)
    return urlunparse(parsed._replace(netloc=netloc))


def _normalize_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    result: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        result[key] = value if isinstance(value, str) else str(value)
    return result


def _load_example_defaults() -> dict[str, str]:
    if _ENV_EXAMPLE_PATH.exists():
        return parse_env_file(_ENV_EXAMPLE_PATH)
    defaults = AgentsServiceSettings()
    return {
        "AGENTS_APP_NAME": defaults.app_name,
        "AGENTS_APP_VERSION": defaults.version,
        "AGENTS_DOCS_URL": defaults.docs_url or "",
        "AGENTS_REDOC_URL": defaults.redoc_url or "",
        "AGENTS_OPENAPI_URL": defaults.openapi_url,
    }


def load_agents_service_settings(env: Mapping[str, object] | None = None) -> AgentsServiceSettings:
    env_map = _load_example_defaults()
    env_map.update(_normalize_env(env))
    defaults = AgentsServiceSettings()
    return AgentsServiceSettings(
        app_name=env_map.get("AGENTS_APP_NAME", defaults.app_name),
        version=env_map.get("AGENTS_APP_VERSION", defaults.version),
        debug=_coerce_bool(env_map.get("AGENTS_APP_DEBUG"), default=defaults.debug),
        docs_url=env_map.get("AGENTS_DOCS_URL", defaults.docs_url or "") or None,
        redoc_url=env_map.get("AGENTS_REDOC_URL", defaults.redoc_url or "") or None,
        openapi_url=env_map.get("AGENTS_OPENAPI_URL", defaults.openapi_url),
        request_id_header=env_map.get("AGENTS_REQUEST_ID_HEADER", defaults.request_id_header),
        data_path=env_map.get("AGENTS_DATA_PATH", defaults.data_path),
        log_dir=env_map.get("AGENTS_LOG_DIR", defaults.log_dir),
        audit_enabled=_coerce_bool(env_map.get("AGENTS_AUDIT_ENABLED"), default=defaults.audit_enabled),
        guest_access_enabled=_coerce_bool(
            env_map.get("AGENTS_GUEST_ACCESS_ENABLED"),
            default=defaults.guest_access_enabled,
        ),
        default_agent=env_map.get("AGENTS_DEFAULT_AGENT", defaults.default_agent),
        strategy_studio_url=_normalize_strategy_studio_url(
            env_map.get("AGENTS_STRATEGY_STUDIO_URL", defaults.strategy_studio_url),
            env_map,
        ),
        llm_provider_config_path=env_map.get("AGENTS_LLM_PROVIDER_CONFIG_PATH", defaults.llm_provider_config_path),
        prompt_templates_path=env_map.get("AGENTS_PROMPT_TEMPLATES_PATH", defaults.prompt_templates_path),
        chat_session_path=env_map.get("AGENTS_CHAT_SESSION_PATH", defaults.chat_session_path),
        action_run_path=env_map.get("AGENTS_ACTION_RUN_PATH", defaults.action_run_path),
        agent_registry_path=env_map.get("AGENTS_AGENT_REGISTRY_PATH", defaults.agent_registry_path),
        service_registry_enabled=_coerce_bool(
            env_map.get("AGENTS_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env_map.get("AGENTS_SERVICE_REGISTRY_NAME", defaults.service_registry_name),
        service_registry_scheme=env_map.get("AGENTS_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme),
        service_registry_host=env_map.get("AGENTS_SERVICE_REGISTRY_HOST", defaults.service_registry_host),
        service_registry_port=int(env_map.get("AGENTS_SERVICE_REGISTRY_PORT", str(defaults.service_registry_port))),
        service_registry_url=env_map.get("AGENTS_SERVICE_REGISTRY_URL", defaults.service_registry_url or "") or None,
        service_registry_key=env_map.get("AGENTS_SERVICE_REGISTRY_KEY", defaults.service_registry_key),
        service_registry_heartbeat=float(env_map.get("AGENTS_SERVICE_REGISTRY_HEARTBEAT", str(defaults.service_registry_heartbeat))),
        service_registry_registration_attempts=max(
            1,
            int(
                env_map.get(
                    "AGENTS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
                    str(defaults.service_registry_registration_attempts),
                )
            ),
        ),
        service_registry_restart_mode=env_map.get("AGENTS_SERVICE_REGISTRY_RESTART_MODE", defaults.service_registry_restart_mode or "") or None,
        service_registry_docker_container=env_map.get("AGENTS_SERVICE_REGISTRY_DOCKER_CONTAINER", defaults.service_registry_docker_container or "") or None,
        service_registry_docker_host=env_map.get("AGENTS_SERVICE_REGISTRY_DOCKER_HOST", defaults.service_registry_docker_host or "") or None,
        session_updates_channel=env_map.get("AGENTS_SESSION_UPDATES_CHANNEL", defaults.session_updates_channel),
        run_updates_channel=env_map.get("AGENTS_RUN_UPDATES_CHANNEL", defaults.run_updates_channel),
        cloud_platform_url=(
            (env_map.get("AGENTS_CLOUD_PLATFORM_URL") or env_map.get("CLOUD_PLATFORM_URL") or "").strip()
            or None
        ),
        cloud_service_shared_secret=(
            (env_map.get("AGENTS_CLOUD_SERVICE_SHARED_SECRET") or env_map.get("CLOUD_SERVICE_SHARED_SECRET") or "").strip()
            or None
        ),
        llm_tokens_per_credit=max(
            1,
            int(env_map.get("AGENTS_LLM_TOKENS_PER_CREDIT", str(defaults.llm_tokens_per_credit))),
        ),
    )
