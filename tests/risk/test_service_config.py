from __future__ import annotations

from src.common import DEFAULT_PRICE_NORMALIZATION_RULES
from src.risk_service.config import load_risk_service_settings


def test_risk_settings_include_market_channels() -> None:
    settings = load_risk_service_settings({"PLACEHOLDER": "1"})

    assert settings.market_data_channel_prefix == ""
    assert settings.market_data_dom_channel == "market.dom"
    assert settings.market_data_ticker_channel == "market.ticker"
    assert settings.market_data_bar_channel == "market.bar"
    assert settings.market_data_rest_base_url == "http://127.0.0.1:8102"
    assert settings.market_data_instruments == ()
    assert settings.market_data_dom_throttle_seconds is None
    assert settings.market_data_ticker_throttle_seconds == 0.25
    assert settings.market_data_bar_throttle_seconds is None
    assert settings.account_channel_prefix == ""
    assert settings.account_positions_channel == "account.positions"
    assert settings.price_normalization_rules == dict(
        DEFAULT_PRICE_NORMALIZATION_RULES
    )


def test_risk_settings_respect_market_channel_overrides() -> None:
    env = {
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": "qa.",
        "MARKET_DATA_REDIS_DOM_CHANNEL": "qa.market.dom",
        "MARKET_DATA_REDIS_TICKER_CHANNEL": "qa.market.ticker",
        "MARKET_DATA_REDIS_BAR_CHANNEL": "qa.market.bar",
        "ACCOUNT_REDIS_CHANNEL_PREFIX": "qa.",
        "ACCOUNT_REDIS_POSITIONS_CHANNEL": "qa.account.positions",
    }

    settings = load_risk_service_settings(env)

    assert settings.market_data_channel_prefix == "qa."
    assert settings.market_data_dom_channel == "qa.market.dom"
    assert settings.market_data_ticker_channel == "qa.market.ticker"
    assert settings.market_data_bar_channel == "qa.market.bar"
    assert settings.account_channel_prefix == "qa."
    assert settings.account_positions_channel == "qa.account.positions"
    assert settings.price_normalization_rules == dict(
        DEFAULT_PRICE_NORMALIZATION_RULES
    )


def test_risk_settings_parse_price_rules() -> None:
    env = {
        "RISK_PRICE_NORMALIZATION_RULES": "FUT:MNQ=0.5,ES=0.25,invalid, =2",
    }
    settings = load_risk_service_settings(env)

    assert settings.price_normalization_rules["FUT:MNQ"] == 0.5
    assert settings.price_normalization_rules["ES"] == 0.25


def test_risk_settings_parse_market_data_overrides() -> None:
    env = {
        "RISK_MARKET_DATA_REST_BASE_URL": "http://market/api",
        "RISK_MARKET_DATA_INSTRUMENTS": "ES:1s, nq:1s , GC ",
        "RISK_MARKET_DATA_TICKER_THROTTLE_SECONDS": "0.1",
    }

    settings = load_risk_service_settings(env)

    assert settings.market_data_rest_base_url == "http://market/api"
    assert settings.market_data_instruments == (("ES", "1s"), ("NQ", "1s"), ("GC", None))
    assert settings.market_data_ticker_throttle_seconds == 0.1
