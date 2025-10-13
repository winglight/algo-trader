from __future__ import annotations

from pathlib import Path

from scripts.generate_market_data_env import generate_market_data_env
from scripts.generate_risk_env import generate_risk_env
from scripts.generate_strategy_env import generate_strategy_env
from scripts.pubsub_channels import (
    MARKET_CHANNEL_ENV_VARS,
    resolve_market_data_channels,
)


def _extract_channels(content: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in content.splitlines():
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if key not in MARKET_CHANNEL_ENV_VARS:
            continue
        values[key] = raw_value.strip().strip('"')
    return values


def test_pubsub_channels_are_shared(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MARKET_DATA_REDIS_CHANNEL_PREFIX", "uat.")
    monkeypatch.setenv("MARKET_DATA_REDIS_DOM_CHANNEL", "uat.market.dom")
    monkeypatch.setenv("MARKET_DATA_REDIS_TICKER_CHANNEL", "uat.market.ticker")
    monkeypatch.setenv("MARKET_DATA_REDIS_BAR_CHANNEL", "uat.market.bar")

    expected = resolve_market_data_channels(None)

    md_env = generate_market_data_env(tmp_path / "market.env", overwrite=True)
    strategy_env = generate_strategy_env(tmp_path / "strategy.env", overwrite=True)
    risk_env = generate_risk_env(tmp_path / "risk.env", overwrite=True)

    md_values = _extract_channels(md_env.read_text(encoding="utf-8"))
    strategy_values = _extract_channels(strategy_env.read_text(encoding="utf-8"))
    risk_values = _extract_channels(risk_env.read_text(encoding="utf-8"))

    assert md_values == expected
    assert strategy_values == expected
    assert risk_values == expected
