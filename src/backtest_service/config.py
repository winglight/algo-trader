"""Configuration model for the Backtest service."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlparse
import os
from pathlib import Path


@dataclass(frozen=True)
class BacktestServiceSettings:
    service_name: str = "backtest-service"
    host: str = "0.0.0.0"
    port: int = 8108
    account_id: str = "BACKTEST"
    currency: str = "USD"
    initial_cash: float = 100000.0
    default_price: float = 100.0
    redis_url: str | None = None
    mariadb_url: str | None = None
    redis_db: int = 8
    mariadb_database: str = "algo_trader_backtest"
    cors_enabled: bool = True
    cors_allow_origins: tuple[str, ...] = ("*",)
    cors_allow_methods: tuple[str, ...] = ("*",)
    cors_allow_headers: tuple[str, ...] = ("*",)
    cors_allow_credentials: bool = True
    market_data_service_url: str | None = None
    market_data_root: str = "data/market-data"
    feature_cache_root: str = "data/backtest-cache"
    log_dir: str = "logs/backtest_service"
    log_retention_days: int = 7
    service_registry_enabled: bool = True
    service_registry_name: str = "backtest"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8108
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
    try:
        return int(value)
    except ValueError:
        return default



def _coerce_float(value: str | None, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        return default



def _parse_redis_db(url: str | None, default: int) -> int:
    if not url:
        return default
    parsed = urlparse(url)
    if parsed.path and parsed.path.strip("/"):
        try:
            return int(parsed.path.strip("/"))
        except ValueError:
            return default
    return default



def _parse_mariadb_database(url: str | None, default: str) -> str:
    if not url:
        return default
    parsed = urlparse(url)
    token = parsed.path.strip("/") if parsed.path else ""
    return token or default


def _normalize_market_data_service_url(
    value: str | None, *, host: str = "127.0.0.1", port: int = 8102
) -> str:
    if value is not None:
        normalized = value.strip().rstrip("/")
        if normalized:
            return normalized
    host_value = host.strip() or "127.0.0.1"
    if host_value in {"0.0.0.0", "::"}:
        host_value = "127.0.0.1"
    return f"http://{host_value}:{port}"


def _coerce_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes"}


def _coerce_path(value: str | None, default: str) -> str:
    token = (value or "").strip()
    if not token:
        token = default
    return str(Path(token))


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    parts = [item.strip() for item in value.split(",")]
    return tuple(item for item in parts if item)


@lru_cache()
def load_settings() -> BacktestServiceSettings:
    env = os.environ
    host = (env.get("BACKTEST_SERVICE_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    port = _coerce_int(env.get("BACKTEST_SERVICE_PORT"), 8108)
    redis_url = (env.get("BACKTEST_REDIS_URL") or env.get("REDIS_URL") or "").strip() or None
    mariadb_url = (env.get("BACKTEST_MARIADB_URL") or env.get("MARIADB_URL") or "").strip() or None
    market_data_service_url = _normalize_market_data_service_url(
        env.get("BACKTEST_MARKET_DATA_SERVICE_URL")
        or env.get("MARKET_DATA_SERVICE_URL")
        or env.get("MARKET_DATA_BASE_URL"),
    )
    return BacktestServiceSettings(
        service_name=(env.get("BACKTEST_SERVICE_NAME") or "backtest-service").strip()
        or "backtest-service",
        host=host,
        port=port,
        account_id=(env.get("BACKTEST_ACCOUNT_ID") or "BACKTEST").strip() or "BACKTEST",
        currency=(env.get("BACKTEST_ACCOUNT_CURRENCY") or "USD").strip() or "USD",
        initial_cash=_coerce_float(env.get("BACKTEST_INITIAL_CASH"), 100000.0),
        default_price=_coerce_float(env.get("BACKTEST_DEFAULT_PRICE"), 100.0),
        redis_url=redis_url,
        mariadb_url=mariadb_url,
        redis_db=_parse_redis_db(redis_url, _coerce_int(env.get("BACKTEST_REDIS_DB"), 8)),
        mariadb_database=_parse_mariadb_database(
            mariadb_url,
            (env.get("BACKTEST_MARIADB_DATABASE") or "algo_trader_backtest").strip()
            or "algo_trader_backtest",
        ),
        cors_enabled=_coerce_bool(env.get("BACKTEST_CORS_ENABLED"), True),
        cors_allow_origins=_split_env_list(env.get("BACKTEST_CORS_ALLOW_ORIGINS"))
        or ("*",),
        cors_allow_methods=_split_env_list(env.get("BACKTEST_CORS_ALLOW_METHODS"))
        or ("*",),
        cors_allow_headers=_split_env_list(env.get("BACKTEST_CORS_ALLOW_HEADERS"))
        or ("*",),
        cors_allow_credentials=_coerce_bool(
            env.get("BACKTEST_CORS_ALLOW_CREDENTIALS"), True
        ),
        market_data_service_url=market_data_service_url,
        market_data_root=_coerce_path(env.get("BACKTEST_MARKET_DATA_ROOT"), "data/market-data"),
        feature_cache_root=_coerce_path(
            env.get("BACKTEST_FEATURE_CACHE_ROOT"), "data/backtest-cache"
        ),
        log_dir=_coerce_path(env.get("BACKTEST_LOG_DIR"), "logs/backtest_service"),
        log_retention_days=max(1, _coerce_int(env.get("BACKTEST_LOG_RETENTION_DAYS"), 7)),
        service_registry_enabled=_coerce_bool(
            env.get("BACKTEST_SERVICE_REGISTRY_ENABLED"),
            True,
        ),
        service_registry_name=(
            env.get("BACKTEST_SERVICE_REGISTRY_NAME") or "backtest"
        ).strip()
        or "backtest",
        service_registry_scheme=(
            env.get("BACKTEST_SERVICE_REGISTRY_SCHEME") or "http"
        ).strip()
        or "http",
        service_registry_host=(
            env.get("BACKTEST_SERVICE_REGISTRY_HOST") or "127.0.0.1"
        ).strip()
        or "127.0.0.1",
        service_registry_port=_coerce_int(
            env.get("BACKTEST_SERVICE_REGISTRY_PORT"),
            8108,
        ),
        service_registry_url=(
            (env.get("BACKTEST_SERVICE_REGISTRY_URL") or "").strip() or None
        ),
        service_registry_key=(
            env.get("BACKTEST_SERVICE_REGISTRY_KEY") or "services:registry"
        ).strip()
        or "services:registry",
        service_registry_heartbeat=max(
            1.0,
            _coerce_float(env.get("BACKTEST_SERVICE_REGISTRY_HEARTBEAT"), 30.0),
        ),
        service_registry_registration_attempts=max(
            1,
            _coerce_int(
                env.get("BACKTEST_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"),
                10,
            ),
        ),
        service_registry_restart_mode=(
            (env.get("BACKTEST_SERVICE_REGISTRY_RESTART_MODE") or "").strip() or None
        ),
        service_registry_docker_container=(
            (env.get("BACKTEST_SERVICE_REGISTRY_DOCKER_CONTAINER") or "").strip()
            or None
        ),
        service_registry_docker_host=(
            (env.get("BACKTEST_SERVICE_REGISTRY_DOCKER_HOST") or "").strip() or None
        ),
    )


__all__ = ["BacktestServiceSettings", "load_settings"]
