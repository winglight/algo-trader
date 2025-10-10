"""Application configuration primitives for the FastAPI backend."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Tuple

__all__ = ["AppSettings", "load_app_settings"]


@dataclass(slots=True, frozen=True)
class AppSettings:
    """Runtime configuration for the FastAPI application."""

    app_name: str = "Algo Trader Backend"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/redoc"
    openapi_url: str = "/openapi.json"
    cors_enabled: bool = True
    cors_allow_origins: Tuple[str, ...] = field(
        default_factory=lambda: ("*",),
    )
    cors_allow_methods: Tuple[str, ...] = field(
        default_factory=lambda: ("*",),
    )
    cors_allow_headers: Tuple[str, ...] = field(
        default_factory=lambda: ("*",),
    )


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def load_app_settings(env: dict[str, str] | None = None) -> AppSettings:
    """Load :class:`AppSettings` from environment variables."""

    env = env or os.environ
    app_name = env.get("APP_NAME", AppSettings.app_name)
    version = env.get("APP_VERSION", AppSettings.version)
    debug = env.get("APP_DEBUG", str(AppSettings.debug)).lower() in {"1", "true", "yes"}

    docs_url = env.get("APP_DOCS_URL", AppSettings.docs_url or "") or None
    redoc_url = env.get("APP_REDOC_URL", AppSettings.redoc_url or "") or None
    openapi_url = env.get("APP_OPENAPI_URL", AppSettings.openapi_url)

    cors_enabled = env.get("APP_CORS_ENABLED", "true").lower() in {"1", "true", "yes"}
    cors_origins = _split_env_list(env.get("APP_CORS_ALLOW_ORIGINS")) or (
        "*",
    )
    cors_methods = _split_env_list(env.get("APP_CORS_ALLOW_METHODS")) or ("*",)
    cors_headers = _split_env_list(env.get("APP_CORS_ALLOW_HEADERS")) or ("*",)

    return AppSettings(
        app_name=app_name,
        version=version,
        debug=debug,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        cors_enabled=cors_enabled,
        cors_allow_origins=cors_origins,
        cors_allow_methods=cors_methods,
        cors_allow_headers=cors_headers,
    )
