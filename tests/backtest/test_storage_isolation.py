from __future__ import annotations

from src.backtest_service.config import load_settings


def test_storage_isolation_configuration_values(monkeypatch) -> None:
    load_settings.cache_clear()
    monkeypatch.setenv("BACKTEST_REDIS_URL", "redis://:pwd@127.0.0.1:6379/8")
    monkeypatch.setenv(
        "BACKTEST_MARIADB_URL",
        "mariadb://app_user:pwd@127.0.0.1:3306/algo_trader_backtest",
    )
    settings = load_settings()

    assert settings.redis_db == 8
    assert settings.mariadb_database == "algo_trader_backtest"
