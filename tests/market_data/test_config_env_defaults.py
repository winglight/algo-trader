from pathlib import Path

import pytest

from src.market_data import config as md_config


def test_market_data_env_example_overrides_nested_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "market_data_service.env.example"
    env_file.write_text(
        "\n".join(
            (
                "MARKET_DATA_REDIS_DOM_CHANNEL=qa.market.dom",
                "MARKET_DATA_PERSISTENCE_BASE_PATH=/var/market-data",
            )
        )
        + "\n",
        encoding="utf-8",
    )

    caches = [
        md_config._load_market_data_env_defaults,
        md_config._market_data_api_defaults,
        md_config._market_data_persistence_defaults,
        md_config._market_data_service_defaults,
    ]
    for cache in caches:
        cache.cache_clear()

    monkeypatch.setattr(md_config, "_MARKET_DATA_ENV_PATH", env_file)

    try:
        settings = md_config.load_market_data_settings({})
        assert settings.redis_dom_channel == "qa.market.dom"
        assert settings.persistence.base_path == "/var/market-data"
    finally:
        for cache in caches:
            cache.cache_clear()
