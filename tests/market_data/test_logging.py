from __future__ import annotations

import json
import logging
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("fastapi")

from src.market_data import create_app


def test_market_data_app_configures_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_data_api_settings_factory,
) -> None:
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("LOG_STREAM", "1")

    settings = market_data_api_settings_factory()
    app = create_app(settings=settings)

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config
    assert config.module_name == "market_data_service"
    assert Path(config.log_dir) == tmp_path / "market_data_service"
    assert config.stream is True
    assert config.handler_logger_name == "src.market_data"


def test_market_data_module_logs_are_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market_data_api_settings_factory,
) -> None:
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("LOG_STREAM", "0")

    settings = market_data_api_settings_factory()
    app = create_app(settings=settings)

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config

    with TestClient(app) as client:
        logger = client.app.state.logger
        assert logger is not None

        message = f"market-data-log-{uuid4()}"
        logger.info(message)

        log_file = config.resolve_log_path()
        if log_file.exists():
            # Trigger any pending writes prior to forcing a flush so we can re-read afterwards.
            log_file.read_text(encoding="utf-8")

        handler_logger_name = config.handler_logger_name or config.module_name
        handler_logger = logging.getLogger(handler_logger_name)
        root_logger = logging.getLogger()

        managed_handlers = [
            handler
            for target_logger in {handler_logger, logger, root_logger}
            for handler in getattr(target_logger, "handlers", [])
            if getattr(handler, "_algo_trader_managed", False)
        ]
        for handler in managed_handlers:
            handler.flush()

        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert any(entry.get("message") == message for entry in entries)

        # cleanup handlers to avoid cross-test interference
        for target_logger in {handler_logger, logger, logging.getLogger()}:
            for handler in list(target_logger.handlers):
                if getattr(handler, "_algo_trader_managed", False):
                    target_logger.removeHandler(handler)
                    handler.close()

