from __future__ import annotations

from src.strategy_service.config import load_strategy_service_settings


def test_strategy_settings_include_market_channels() -> None:
    settings = load_strategy_service_settings({"PLACEHOLDER": "1"})

    assert settings.market_data_channel_prefix is None
    assert settings.market_data_dom_channel is None
    assert settings.market_data_ticker_channel is None
    assert settings.market_data_bar_channel is None
    assert settings.market_data_rest_base_url == "http://127.0.0.1:8102"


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


def test_strategy_settings_normalize_market_base_url() -> None:
    env = {"STRATEGY_MARKET_DATA_BASE_URL": " https://market.local/api/ "}

    settings = load_strategy_service_settings(env)

    assert settings.market_data_rest_base_url == "https://market.local/api"


def test_strategy_settings_load_predictive_block(tmp_path) -> None:
    config_path = tmp_path / "strategy_service.yml"
    config_path.write_text(
        """
predictive:
  ai_model_ops_result_channel: runtime.result
  ai_model_ops_activation_channel: runtime.activation
  model_name: custom-model
  fusion_defaults:
    strategy: early
    news_weight: 0.25
    confidence_threshold: 0.7
    enable_news_features: true
    news_model_version: news-v5
""",
        encoding="utf-8",
    )

    settings = load_strategy_service_settings({"STRATEGY_SERVICE_CONFIG": str(config_path)})

    assert settings.predictive.result_channel == "runtime.result"
    assert settings.predictive.activation_channel == "runtime.activation"
    assert settings.predictive.model_name == "custom-model"
    fusion_defaults = settings.predictive.fusion_defaults
    assert fusion_defaults.strategy == "early"
    assert abs(fusion_defaults.news_weight - 0.25) < 1e-9
    assert abs(fusion_defaults.confidence_threshold - 0.7) < 1e-9
    assert fusion_defaults.enable_news_features is True
    assert fusion_defaults.news_model_version == "news-v5"
