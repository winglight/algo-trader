from __future__ import annotations

from src.strategy_service.config import load_strategy_service_settings


def test_strategy_settings_include_market_channels() -> None:
    settings = load_strategy_service_settings({"PLACEHOLDER": "1"})

    assert settings.market_data_channel_prefix == ""
    assert settings.market_data_dom_channel == "market.dom"
    assert settings.market_data_ticker_channel == "market.ticker"
    assert settings.market_data_bar_channel == "market.bar"
    assert settings.market_data_rest_base_url == "http://127.0.0.1:8102"
    assert settings.market_data_instruments == ()
    assert settings.market_data_dom_throttle_seconds == 0.05
    assert settings.market_data_ticker_throttle_seconds == 0.05
    assert settings.market_data_bar_throttle_seconds == 1.0


def test_strategy_settings_respect_market_channel_overrides() -> None:
    env = {
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": "prod.",
        "MARKET_DATA_REDIS_DOM_CHANNEL": "prod.market.dom",
        "MARKET_DATA_REDIS_TICKER_CHANNEL": "prod.market.ticker",
        "MARKET_DATA_REDIS_BAR_CHANNEL": "prod.market.bar",
    }

    settings = load_strategy_service_settings(env)

    assert settings.market_data_channel_prefix == "prod."
    assert settings.market_data_dom_channel == "prod.market.dom"
    assert settings.market_data_ticker_channel == "prod.market.ticker"
    assert settings.market_data_bar_channel == "prod.market.bar"


def test_strategy_settings_parse_market_data_rest_overrides() -> None:
    env = {
        "STRATEGY_MARKET_DATA_REST_BASE_URL": "http://market/api",
        "STRATEGY_MARKET_DATA_INSTRUMENTS": "ES:1s, NQ",
        "STRATEGY_MARKET_DATA_DOM_THROTTLE_SECONDS": "0.1",
        "STRATEGY_MARKET_DATA_TICKER_THROTTLE_SECONDS": "0.02",
        "STRATEGY_MARKET_DATA_BAR_THROTTLE_SECONDS": "2",
    }

    settings = load_strategy_service_settings(env)

    assert settings.market_data_rest_base_url == "http://market/api"
    assert settings.market_data_instruments == (("ES", "1s"), ("NQ", None))
    assert settings.market_data_dom_throttle_seconds == 0.1
    assert settings.market_data_ticker_throttle_seconds == 0.02
    assert settings.market_data_bar_throttle_seconds == 2.0
