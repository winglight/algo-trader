"""Regression tests for shared logging setup."""

from __future__ import annotations

import logging
from pathlib import Path

from ati_shared_sdk.app_logging.config import LoggingConfig
from ati_shared_sdk.app_logging.setup import setup_logging


def test_shared_logging_keeps_provider_policy_out_of_generic_handlers(tmp_path: Path) -> None:
    """Native adapters install their own policies on their emitting loggers."""

    root_logger = logging.getLogger()
    existing_handlers = list(root_logger.handlers)
    existing_level = root_logger.level
    try:
        setup_logging(
            LoggingConfig(
                module_name="broker_runner_test",
                log_dir=tmp_path,
                stream=True,
            )
        )

        stream_handlers = [
            handler
            for handler in root_logger.handlers
            if isinstance(handler, logging.StreamHandler)
            and not isinstance(handler, logging.FileHandler)
        ]
        assert stream_handlers
        assert all(
            not type(log_filter).__name__.startswith("IB")
            for handler in stream_handlers
            for log_filter in handler.filters
        )
        record = logging.LogRecord("third.provider", logging.ERROR, __file__, 1,
            "Error 366: No historical data query found", (), None)
        assert all(handler.filter(record) for handler in stream_handlers)
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            handler.close()
        for handler in existing_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(existing_level)
