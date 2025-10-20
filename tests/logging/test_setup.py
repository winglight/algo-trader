from __future__ import annotations

import json
import logging
from logging import handlers
from pathlib import Path

import pytest

from src.app_logging import (
    LoggingConfig,
    bind_request_id,
    reset_request_id,
    setup_logging,
)
from src.app_logging.ib_filters import IBError300Filter, IBCancelMktDepthFilter


@pytest.fixture()
def temp_log_dir(tmp_path: Path) -> Path:
    return tmp_path / "logs"


def test_setup_logging_creates_file_and_handler(temp_log_dir: Path) -> None:
    config = LoggingConfig(module_name="test", log_dir=temp_log_dir, stream=False)
    logger = setup_logging(config)

    expected_file = config.resolve_log_path()
    assert expected_file.exists(), "log file should be created"

    owner_logger = logging.getLogger(config.module_name)
    handlers_to_check = owner_logger.handlers or logging.getLogger().handlers
    assert any(
        isinstance(handler, handlers.TimedRotatingFileHandler)
        and getattr(handler, "_algo_trader_managed", False)
        for handler in handlers_to_check
    ), "module logger should include managed timed rotating handler"


def test_setup_logging_can_use_distinct_handler_logger(temp_log_dir: Path) -> None:
    config = LoggingConfig(
        module_name="test_distinct",
        log_dir=temp_log_dir,
        stream=False,
        handler_logger_name="src.test",
    )

    logger = setup_logging(config)

    handler_logger = logging.getLogger("src.test")
    assert any(
        isinstance(handler, handlers.TimedRotatingFileHandler)
        and getattr(handler, "_algo_trader_managed", False)
        for handler in handler_logger.handlers
    ), "target handler logger should include managed timed rotating handler"

    module_logger = logging.getLogger(config.module_name)
    assert module_logger.propagate is True
    assert module_logger.handlers == []


def test_setup_logging_captures_nested_loggers(temp_log_dir: Path) -> None:
    config = LoggingConfig(module_name="nested", log_dir=temp_log_dir, stream=False)
    setup_logging(config)

    nested_logger = logging.getLogger("src.market_data.service")
    nested_logger.info("nested message")

    log_file = config.resolve_log_path()
    contents = log_file.read_text(encoding="utf-8")
    assert "nested message" in contents


def test_request_id_is_included_in_log_records(temp_log_dir: Path) -> None:
    config = LoggingConfig(module_name="request", log_dir=temp_log_dir, stream=False)
    logger = setup_logging(config)

    with bind_request_id("RID-123"):
        logger.info("hello")

    reset_request_id()
    logger.info("world")

    log_file = config.resolve_log_path()
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    first_entry = json.loads(lines[0])
    assert first_entry["request_id"] == "RID-123"
    second_entry = json.loads(lines[1])
    assert second_entry["request_id"] == "-"


def test_stream_handler_includes_ib_filters(temp_log_dir: Path) -> None:
    config = LoggingConfig(module_name="stream_filters", log_dir=temp_log_dir, stream=True)
    setup_logging(config)

    root_logger = logging.getLogger()
    managed_stream_handlers = [
        handler
        for handler in root_logger.handlers
        if isinstance(handler, logging.StreamHandler)
        and getattr(handler, "_algo_trader_managed", False)
    ]
    assert managed_stream_handlers, "expected a managed stream handler when stream=True"

    filters = managed_stream_handlers[0].filters
    assert any(isinstance(f, IBError300Filter) for f in filters)
    assert any(isinstance(f, IBCancelMktDepthFilter) for f in filters)
