"""Runtime settings for the backtest FastAPI application."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

from ..database.settings import DatabaseSettings
from ..redis_client.settings import RedisSettings

__all__ = ["BacktestAppSettings"]


@dataclass(slots=True)
class BacktestAppSettings:
    """Bundle runtime configuration used by :func:`create_app`."""

    database: DatabaseSettings
    redis: RedisSettings
    jwt_secret: str
    request_id_header: str = "X-Request-ID"
    redis_channel_prefix: str = "backtest:runs"
    docs_url: str | None = "/docs"
    openapi_url: str | None = "/openapi.json"
    artifacts_root: Path = Path("data/backtest")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "BacktestAppSettings":
        source = env or os.environ
        database = DatabaseSettings.from_env(env=source)
        redis_url = (
            source.get("BACKTEST_REDIS_URL")
            or source.get("REDIS_URL")
            or "redis://localhost:6379/0"
        )
        redis_settings = _redis_settings_from_url(redis_url)
        if redis_settings.socket_timeout is None:
            redis_settings.socket_timeout = 30.0
        if redis_settings.socket_connect_timeout is None:
            redis_settings.socket_connect_timeout = 30.0
        jwt_secret = source.get("BACKTEST_JWT_SECRET", "change-me")
        request_id_header = source.get("BACKTEST_REQUEST_ID_HEADER", "X-Request-ID")
        prefix = source.get("BACKTEST_REDIS_STATE_PREFIX", "backtest:runs")
        docs_url = source.get("BACKTEST_DOCS_URL", "/docs")
        openapi_url = source.get("BACKTEST_OPENAPI_URL", "/openapi.json")
        artifacts_root = Path(source.get("BACKTEST_ARTIFACT_ROOT", "data/backtest"))

        return cls(
            database=database,
            redis=redis_settings,
            jwt_secret=jwt_secret,
            request_id_header=request_id_header,
            redis_channel_prefix=prefix,
            docs_url=docs_url,
            openapi_url=openapi_url,
            artifacts_root=artifacts_root,
        )


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"}:
        raise ValueError("Unsupported Redis URL scheme")

    settings = RedisSettings()
    if parsed.hostname:
        settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.username:
        settings.extra_options["username"] = parsed.username
    if parsed.path and parsed.path.strip("/"):
        try:
            settings.db = int(parsed.path.strip("/"))
        except ValueError as exc:  # pragma: no cover - invalid configuration
            raise ValueError("Redis database must be an integer") from exc
    settings.use_ssl = parsed.scheme == "rediss"

    query = parse_qs(parsed.query, keep_blank_values=True)
    for raw_key, raw_values in query.items():
        if not raw_key:
            continue
        value = raw_values[-1] if raw_values else ""
        key = raw_key.strip()
        normalized = key.lower()

        if normalized == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                pass
            continue
        if normalized == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                pass
            continue

    return settings
