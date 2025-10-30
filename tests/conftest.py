import pytest


@pytest.fixture(autouse=True)
def _disable_server_redis_auto_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable server Redis auto-configuration during unit tests by default."""

    monkeypatch.setenv("SERVER_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("STRATEGY_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("STRATEGY_AUTO_CONFIGURE_DATABASE", "0")
    monkeypatch.setenv("RISK_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("RISK_AUTO_CONFIGURE_DATABASE", "0")
    monkeypatch.setenv("ORDERS_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("ACCOUNT_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("MARKET_DATA_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("OPTIMIZER_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("AI_MODEL_OPS_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("NEWS_SERVICE_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("ANYIO_BACKEND", "asyncio")


@pytest.fixture
def anyio_backend() -> str:
    """Force pytest-anyio to use the asyncio backend by default."""

    return "asyncio"
