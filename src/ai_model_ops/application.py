"""FastAPI application factory for the AI Model Ops service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Mapping
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.middleware.cors import CORSMiddleware

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from src.redis_client.manager import RedisClientManager, RedisDependencyError
from src.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from src.redis_client.settings import RedisSettings

from .api import router
from .dependencies import AiModelOpsSettings, get_settings

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)

APP_TITLE = "AI Model Ops Service"
APP_VERSION = "0.1.0"
APP_DOCS_URL = "/docs"
APP_OPENAPI_URL = "/openapi.json"

_TRUTHY = {"1", "true", "yes", "on"}
_FALSEY = {"0", "false", "no", "off"}


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    normalised = value.strip().lower()
    if not normalised:
        return None
    if normalised in _TRUTHY:
        return True
    if normalised in _FALSEY:
        return False
    return None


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
        db_segment = parsed.path.strip("/")
        try:
            settings.db = int(db_segment)
        except ValueError as exc:  # pragma: no cover - configuration error
            raise ValueError("Redis URL database must be an integer") from exc

    settings.use_ssl = parsed.scheme == "rediss"

    query = parse_qs(parsed.query, keep_blank_values=True)
    for raw_key, raw_values in query.items():
        if not raw_key:
            continue
        value = raw_values[-1] if raw_values else ""
        key = raw_key.strip()
        normalized = key.lower()
        bool_value = _parse_bool(value)
        if normalized in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        if normalized == "decode_responses" and bool_value is not None:
            settings.decode_responses = bool_value
            continue
        if normalized == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                LOGGER.warning("Invalid socket_timeout value in REDIS_URL: %s", value)
            continue
        if normalized == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid socket_connect_timeout value in REDIS_URL: %s", value
                )
            continue
        if normalized == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s",
                    value,
                )
            continue
        if normalized == "db":
            try:
                settings.db = int(value)
            except ValueError:
                LOGGER.warning("Invalid db value in REDIS_URL query: %s", value)
            continue
        settings.extra_options[key] = value

    return settings


def _should_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("AI_MODEL_OPS_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return bool(env.get("AI_MODEL_OPS_REDIS_URL") or env.get("REDIS_URL"))


def _resolve_redis_manager(env: Mapping[str, str]) -> RedisClientManager | None:
    if not _should_configure_redis(env):
        return None

    redis_url = env.get("AI_MODEL_OPS_REDIS_URL") or env.get("REDIS_URL")
    if not redis_url:
        return None
    try:
        settings = _redis_settings_from_url(redis_url)
    except ValueError as exc:
        LOGGER.warning("Invalid Redis configuration for AI Model Ops: %s", exc)
        return None

    if settings.socket_timeout is None:
        settings.socket_timeout = 30.0
    if settings.socket_connect_timeout is None:
        settings.socket_connect_timeout = 30.0

    return RedisClientManager(settings)


def _build_registration_metadata(settings: AiModelOpsSettings) -> dict[str, str]:
    rest_config = ServiceRestConfig(
        base_url=resolve_service_base_url(
            settings.service_registry.url,
            settings.service_registry.scheme,
            settings.service_registry.host,
            settings.service_registry.port,
            settings.service_registry.remote_ip,
        ),
        remote_ip=settings.service_registry.remote_ip,
    )

    redis_channels = {
        key: value
        for key, value in {
            "progress": settings.progress_channel,
            "results": settings.result_channel,
        }.items()
        if value
    }
    redis_config = None
    if redis_channels:
        redis_config = ServiceRedisConfig(channels=redis_channels)

    config_metadata = ServiceConfigMetadata(redis=redis_config, rest=rest_config)
    extra: dict[str, str] = {}
    if settings.service_registry.restart_mode:
        extra["restart_mode"] = settings.service_registry.restart_mode
    if settings.service_registry.docker_container:
        extra["docker_container"] = settings.service_registry.docker_container
    if settings.service_registry.docker_host:
        extra["docker_host"] = settings.service_registry.docker_host

    return build_service_metadata(
        version=APP_VERSION,
        docs_url=APP_DOCS_URL,
        openapi_url=APP_OPENAPI_URL,
        config=config_metadata,
        extra_metadata=extra or None,
    )


def create_app(
    *,
    env: Mapping[str, str] | None = None,
    redis_manager: RedisClientManager | None = None,
) -> FastAPI:
    """Create and configure the AI Model Ops FastAPI application."""

    env_map: dict[str, str] = dict(env or {})
    env_map.update(os.environ)

    logging_config = build_logging_config(
        module_name="ai_model_ops",
        app_name=APP_TITLE,
        env=env_map,
        fallback_module_name="ai_model_ops",
    )

    manager = redis_manager
    manager_created = False
    if manager is None:
        manager = _resolve_redis_manager(env_map)
        manager_created = manager is not None

    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        docs_url=APP_DOCS_URL,
        openapi_url=APP_OPENAPI_URL,
    )

    @app.get("/swagger", include_in_schema=False)
    async def swagger_redirect() -> RedirectResponse:
        return RedirectResponse(url=APP_DOCS_URL)

    # Configure CORS for frontend access
    cors_enabled_raw = env_map.get("AI_MODEL_OPS_CORS_ENABLED")
    cors_enabled = True if cors_enabled_raw is None else (_parse_bool(cors_enabled_raw) is True)
    if cors_enabled:
        origins_raw = env_map.get("AI_MODEL_OPS_CORS_ALLOW_ORIGINS", "")
        if origins_raw.strip():
            cors_origins = [o.strip() for o in origins_raw.split(",") if o.strip()]
        else:
            cors_origins = [
                "http://localhost:5173",
                "http://127.0.0.1:5173",
                "http://localhost:5174",
                "http://127.0.0.1:5174",
            ]

        methods_raw = (env_map.get("AI_MODEL_OPS_CORS_ALLOW_METHODS", "*") or "").strip()
        headers_raw = (env_map.get("AI_MODEL_OPS_CORS_ALLOW_HEADERS", "*") or "").strip()
        allow_credentials_raw = env_map.get("AI_MODEL_OPS_CORS_ALLOW_CREDENTIALS")
        allow_credentials = True if allow_credentials_raw is None else (
            _parse_bool(allow_credentials_raw) is True
        )

        wildcard_credentials = allow_credentials and ("*" in cors_origins)
        if wildcard_credentials:
            allow_origin_regex = ".*"
            allow_origins_list = [origin for origin in cors_origins if origin != "*"]
            if not allow_origins_list:
                allow_origins_list = ["*"]
        else:
            allow_origin_regex = None
            allow_origins_list = list(cors_origins)
            if "*" in cors_origins:
                allow_origins_list = ["*"]

        if methods_raw == "*" or methods_raw == "":
            allow_methods = ["*"]
        else:
            normalized_methods = {m.strip().upper() for m in methods_raw.split(",") if m.strip()}
            normalized_methods.add("OPTIONS")
            allow_methods = sorted(normalized_methods)

        if headers_raw == "*" or headers_raw == "":
            allow_headers = ["*"]
        else:
            allow_headers = sorted({h.strip().lower() for h in headers_raw.split(",") if h.strip()})

        cors_kwargs = dict(
            allow_origins=allow_origins_list,
            allow_methods=allow_methods,
            allow_headers=allow_headers,
            allow_credentials=allow_credentials,
        )
        if allow_origin_regex is not None:
            cors_kwargs["allow_origin_regex"] = allow_origin_regex

        app.add_middleware(CORSMiddleware, **cors_kwargs)

    @app.get("/healthz", summary="Health check")
    async def health(request: Request) -> dict[str, object]:
        """Return overall AI Model Ops service health information."""

        redis_ready = True
        if getattr(request.app.state, "redis_manager", None) is not None:
            redis_ready = getattr(request.app.state, "redis_client", None) is not None

        dependencies = {"redis": redis_ready}
        status = "ok" if all(dependencies.values()) else "degraded"

        return {
            "status": status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "dependencies": dependencies,
        }

    app.include_router(router)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        logger_handle = setup_logging(logging_config)
        application.state.logger = logger_handle

        settings = get_settings()
        application.state.settings = settings

        registrar: ServiceRegistrar | None = None
        redis_client = None
        try:
            if manager is not None:
                try:
                    redis_client = await manager.init_pool()
                except RedisDependencyError as exc:  # pragma: no cover - optional dependency
                    raise RuntimeError(
                        "Redis support is required but the dependency is not available."
                    ) from exc
                application.state.redis_client = redis_client
                application.state.redis_manager = manager

                if settings.service_registry.enabled:
                    registration = ServiceRegistrationConfig(
                        name=settings.service_registry.name,
                        registry_key=settings.service_registry.key,
                        url=settings.service_registry.url,
                        scheme=settings.service_registry.scheme,
                        host=settings.service_registry.host,
                        remote_ip=settings.service_registry.remote_ip,
                        port=settings.service_registry.port,
                        metadata=_build_registration_metadata(settings),
                        heartbeat_interval=settings.service_registry.heartbeat,
                    )
                    registrar = ServiceRegistrar(
                        manager,
                        registration,
                        retry_attempts=settings.service_registry.registration_attempts,
                    )
                    try:
                        await registrar.start()
                    except ServiceRegistrationError as exc:
                        attempts = settings.service_registry.registration_attempts
                        attempt_description = (
                            f"{attempts} attempts"
                            if attempts and attempts > 0
                            else "multiple attempts"
                        )
                        cause = exc.__cause__ or exc
                        LOGGER.critical(
                            "Failed to register AI Model Ops service in Redis after %s: %s",
                            attempt_description,
                            cause,
                        )
                        raise SystemExit(1) from exc
                    application.state.service_registrar = registrar

            yield
        finally:
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.warning(
                        "Failed to unregister AI Model Ops service cleanly", exc_info=True
                    )
                application.state.service_registrar = None  # type: ignore[attr-defined]
            if redis_client is not None:
                application.state.redis_client = None  # type: ignore[attr-defined]
            if manager is not None and manager_created:
                await manager.close()
            application.state.logger = None  # type: ignore[attr-defined]

    app.router.lifespan_context = lifespan
    return app
