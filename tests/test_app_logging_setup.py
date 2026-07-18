"""Regression tests for shared logging setup."""

from __future__ import annotations

import logging
from pathlib import Path

from ati_shared_sdk.app_logging.config import LoggingConfig
from ati_shared_sdk.app_logging.ib_filters import IBHistoricalNotFoundFilter
from ati_shared_sdk.app_logging.setup import setup_logging


def test_stream_handler_filters_ib_historical_not_found_errors(tmp_path: Path) -> None:
    """Expected IB cancellation races must not become container ERROR logs."""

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
        assert any(
            isinstance(log_filter, IBHistoricalNotFoundFilter)
            for handler in stream_handlers
            for log_filter in handler.filters
        )
    finally:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            handler.close()
        for handler in existing_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(existing_level)
