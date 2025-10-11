from __future__ import annotations

from pathlib import Path

import pytest

from scripts.generate_market_data_env import generate_market_data_env


def test_generate_market_data_env_writes_expected_template(tmp_path: Path) -> None:
    output = tmp_path / "market.env"
    path = generate_market_data_env(output)

    assert path == output
    content = output.read_text(encoding="utf-8")
    assert "# Market Data service environment configuration" in content
    assert "MARKET_DATA_REDIS_DOM_CHANNEL=" in content
    assert "IB_GATEWAY_HOST=" in content
    assert content.endswith("\n")


def test_generate_market_data_env_requires_explicit_overwrite(tmp_path: Path) -> None:
    output = tmp_path / "market.env"
    output.write_text("existing", encoding="utf-8")

    with pytest.raises(SystemExit):
        generate_market_data_env(output)

    path = generate_market_data_env(output, overwrite=True)
    assert path == output
    assert "Market Data service environment configuration" in output.read_text(encoding="utf-8")


def test_generate_market_data_env_respects_existing_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MARKET_DATA_REDIS_CHANNEL_PREFIX", "prod.")
    monkeypatch.setenv("REDIS_URL", "redis://10.0.0.1:6380/2")
    monkeypatch.setenv("MARKET_DATA_PATH", "/srv/market-data")

    output = tmp_path / "market.env"
    generate_market_data_env(output, overwrite=True)

    content = output.read_text(encoding="utf-8")
    assert 'MARKET_DATA_REDIS_CHANNEL_PREFIX="prod."' in content
    assert "REDIS_URL=redis://10.0.0.1:6380/2" in content
    assert "MARKET_DATA_PATH=/srv/market-data" in content

