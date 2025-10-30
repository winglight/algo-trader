from __future__ import annotations

from pathlib import Path

import pytest

from src.common import DEFAULT_PRICE_NORMALIZATION_RULES
from src.market_data import config as md_config
from src.risk_service import config as risk_config
from src.risk_service.config import load_risk_service_settings


def test_risk_settings_include_market_channels() -> None:
    settings = load_risk_service_settings({"PLACEHOLDER": "1"})

    assert settings.market_data_channel_prefix == ""
    assert settings.market_data_dom_channel == "market.dom"
    assert settings.market_data_ticker_channel == "market.ticker"
    assert settings.market_data_bar_channel == "market.bar"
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

    rules = settings.price_normalization_rules
    assert rules.get("FUT:MNQ") == pytest.approx(0.5)
    assert rules.get("ES") == pytest.approx(0.25)
    assert "invalid" not in rules


def test_risk_settings_follow_market_data_env_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market_env = tmp_path / "market_data_service.env.example"
    market_env.write_text(
        "MARKET_DATA_REDIS_DOM_CHANNEL=qa.market.dom\n",
        encoding="utf-8",
    )

    risk_env = tmp_path / "risk_service.env.example"
    risk_env.write_text("", encoding="utf-8")

    market_caches = [
        md_config._load_market_data_env_defaults,
        md_config._market_data_api_defaults,
        md_config._market_data_persistence_defaults,
        md_config._market_data_service_defaults,
    ]
    for cache in market_caches:
        cache.cache_clear()

    risk_config._load_risk_env_defaults.cache_clear()

    monkeypatch.setattr(md_config, "_MARKET_DATA_ENV_PATH", market_env)
    monkeypatch.setattr(risk_config, "_RISK_ENV_PATH", risk_env)

    def fake_shared_env(
        keys: tuple[str, ...] | None = None,
        *,
        keep_quotes: bool = False,
        prefer_env: bool = True,
    ) -> dict[str, str]:
        del keep_quotes, prefer_env
        overrides = {"MARKET_DATA_REDIS_DOM_CHANNEL": "qa.market.dom"}
        if keys is None:
            return overrides
        return {key: overrides.get(key, "") for key in keys}

    monkeypatch.setattr(
        "scripts.pubsub_channels.load_shared_env_values", fake_shared_env
    )

    try:
        settings = load_risk_service_settings({})
        assert settings.market_data_dom_channel == "qa.market.dom"
    finally:
        for cache in market_caches:
            cache.cache_clear()
        risk_config._load_risk_env_defaults.cache_clear()
