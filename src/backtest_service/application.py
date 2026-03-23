"""FastAPI application factory for backtest-service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.redis_client.manager import RedisClientManager
from src.redis_client.service_registry import ServiceRegistrar, ServiceRegistrationConfig
from src.redis_client.settings import RedisSettings

from .api import router
from .config import load_settings
from .repository import BacktestRepository

APP_TITLE = "Backtest Service"
APP_VERSION = "0.1.0"


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise ValueError("Redis URL must include a valid redis:// host")
    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.path and parsed.path.strip("/"):
        settings.db = int(parsed.path.strip("/"))
    settings.use_ssl = parsed.scheme == "rediss"
    query = parse_qs(parsed.query, keep_blank_values=True)
    for key, values in query.items():
        value = values[-1] if values else ""
        lowered = key.strip().lower()
        bool_value = _parse_bool(value)
        if lowered in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        settings.extra_options[key] = value
    return settings


def _build_registration_metadata(settings) -> dict[str, object]:
    metadata: dict[str, object] = {}
    if settings.service_registry_restart_mode:
        metadata["restart_mode"] = settings.service_registry_restart_mode
    if settings.service_registry_docker_container:
        metadata["docker_container"] = settings.service_registry_docker_container
    if settings.service_registry_docker_host:
        metadata["docker_host"] = settings.service_registry_docker_host
    return metadata


@asynccontextmanager
async def _lifespan(app: FastAPI):
    settings = app.state.settings
    registrar = None
    redis_manager = None
    try:
        redis_url = (
            os.getenv("BACKTEST_REDIS_URL")
            or settings.redis_url
            or os.getenv("REDIS_URL")
        )
        if settings.service_registry_enabled and redis_url:
            redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
            await redis_manager.init_pool()
            registrar = ServiceRegistrar(
                redis_manager,
                ServiceRegistrationConfig(
                    name=settings.service_registry_name,
                    registry_key=settings.service_registry_key,
                    url=settings.service_registry_url,
                    scheme=settings.service_registry_scheme,
                    host=settings.service_registry_host,
                    port=settings.service_registry_port,
                    metadata=_build_registration_metadata(settings),
                    heartbeat_interval=settings.service_registry_heartbeat,
                ),
                retry_attempts=settings.service_registry_registration_attempts,
            )
            await registrar.start()
            app.state.service_registrar = registrar
        yield
    finally:
        if registrar is not None:
            await registrar.stop()
        if redis_manager is not None:
            await redis_manager.close()


def create_app() -> FastAPI:
    settings = load_settings()
    logging.getLogger("src.risk.strategy_manager").setLevel(logging.ERROR)
    logging.getLogger("src.strategy.runner").setLevel(logging.ERROR)

    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        docs_url="/docs",
        openapi_url="/openapi.json",
        lifespan=_lifespan,
    )
    app.state.settings = settings
    app.state.repository = BacktestRepository(settings)
    if settings.cors_enabled:
        allowed_origins = list(settings.cors_allow_origins)
        origin_regex = None
        if "*" in allowed_origins and settings.cors_allow_credentials:
            origin_regex = ".*"
            allowed_origins = []
        app.add_middleware(
            CORSMiddleware,
            allow_origins=allowed_origins,
            allow_origin_regex=origin_regex,
            allow_methods=list(settings.cors_allow_methods),
            allow_headers=list(settings.cors_allow_headers),
            allow_credentials=settings.cors_allow_credentials,
        )
    app.include_router(router)
    return app


__all__ = ["create_app"]
