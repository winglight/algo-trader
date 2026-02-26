"""Configuration model for the Backtest service."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlparse
import os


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


@lru_cache()
def load_settings() -> BacktestServiceSettings:
    env = os.environ
    redis_url = (env.get("BACKTEST_REDIS_URL") or env.get("REDIS_URL") or "").strip() or None
    mariadb_url = (env.get("BACKTEST_MARIADB_URL") or env.get("MARIADB_URL") or "").strip() or None

    return BacktestServiceSettings(
        service_name=(env.get("BACKTEST_SERVICE_NAME") or "backtest-service").strip()
        or "backtest-service",
        host=(env.get("BACKTEST_SERVICE_HOST") or "0.0.0.0").strip() or "0.0.0.0",
        port=_coerce_int(env.get("BACKTEST_SERVICE_PORT"), 8108),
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
    )


__all__ = ["BacktestServiceSettings", "load_settings"]
