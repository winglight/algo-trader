from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from src.market_data import MarketDataApiSettings, create_app


def test_market_data_app_configures_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("LOG_STREAM", "1")

    app = create_app(settings=MarketDataApiSettings())

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config
    assert config.module_name == "market_data_service"
    assert Path(config.log_dir) == tmp_path / "market_data_service"
    assert config.stream is True

