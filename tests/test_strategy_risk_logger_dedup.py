from __future__ import annotations

import logging
from pathlib import Path

from src.strategy import orders_client as orders_client_module


def test_ensure_risk_logger_does_not_duplicate_handlers_for_relative_log_dir(
    monkeypatch,
) -> None:
    logger = logging.getLogger("strategy_service.risk_logs")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    relative_log_dir = Path(".tests-dist") / "risk-logger"
    monkeypatch.setenv("LOG_DIRECTORY", str(relative_log_dir))

    first = orders_client_module._ensure_risk_logger()
    second = orders_client_module._ensure_risk_logger()

    assert first is second
    risk_handlers = [
        handler
        for handler in first.handlers
        if getattr(handler, "baseFilename", None)
    ]
    assert len(risk_handlers) == 1

    for handler in list(first.handlers):
        first.removeHandler(handler)
        handler.close()
