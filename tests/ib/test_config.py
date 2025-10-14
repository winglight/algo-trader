import os

import pytest

from src.ib.config import IBGatewaySettings


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("IB_HOST", "ib-host")
    monkeypatch.setenv("IB_PORT", "1234")
    monkeypatch.setenv("IB_CLIENT_ID", "42")
    monkeypatch.setenv("IB_CONNECT_TIMEOUT", "30")
    monkeypatch.setenv("IB_READ_ONLY", "true")
    monkeypatch.setenv("IB_ACCOUNT", "ACC1")
    monkeypatch.setenv("IB_MARKET_DATA_DEPTH_ROWS", "20")
    monkeypatch.setenv("IB_MARKET_DATA_QUEUE_SIZE", "10")

    settings = IBGatewaySettings.from_env()
    assert settings.host == "ib-host"
    assert settings.port == 1234
    assert settings.client_id == 42
    assert settings.connect_timeout == 30.0
    assert settings.read_only is True
    assert settings.account == "ACC1"
    assert settings.market_data_depth_rows == 20
    assert settings.market_data_queue_size == 10


def test_settings_default_timeout_none():
    settings = IBGatewaySettings()
    assert settings.connect_timeout is None


def test_settings_optional_timeout_from_env(monkeypatch):
    monkeypatch.setenv("IB_CONNECT_TIMEOUT", "none")

    settings = IBGatewaySettings.from_env()
    assert settings.connect_timeout is None


def test_settings_validation_errors():
    settings = IBGatewaySettings(host="", port=-1)
    with pytest.raises(ValueError):
        settings.validate()
