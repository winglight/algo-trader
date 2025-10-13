import pytest


@pytest.fixture(autouse=True)
def _disable_server_redis_auto_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable server Redis auto-configuration during unit tests by default."""

    monkeypatch.setenv("SERVER_AUTO_CONFIGURE_REDIS", "0")
