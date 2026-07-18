from __future__ import annotations

import logging
import os
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import Lock

from ati_shared_sdk.app_logging.setup import JSONFormatter

__all__ = ["get_strategy_runtime_logger"]

_RUNTIME_LOGGER_NAME = "strategy_service.runtime_logs"
_RUNTIME_LOG_MODULE = "strategy_runtime"
_RUNTIME_LOG_HANDLER_LOCK = Lock()


def _resolve_runtime_log_path() -> Path:
    base_directory = os.environ.get("LOG_DIRECTORY") or os.environ.get("LOG_DIR") or "logs"
    return Path(base_directory) / _RUNTIME_LOG_MODULE / f"{_RUNTIME_LOG_MODULE}.log"


def _coerce_retention_days(raw: str | None, default: int = 7) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(value, 0)


def get_strategy_runtime_logger() -> logging.Logger:
    logger = logging.getLogger(_RUNTIME_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    log_path = _resolve_runtime_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotation = os.environ.get("LOG_ROTATION") or "midnight"
    retention_days = _coerce_retention_days(os.environ.get("LOG_RETENTION_DAYS"), default=7)
    with _RUNTIME_LOG_HANDLER_LOCK:
        for handler in logger.handlers:
            filename = getattr(handler, "baseFilename", None)
            if filename and Path(str(filename)) == log_path:
                return logger
        handler = TimedRotatingFileHandler(
            log_path,
            when=rotation,
            backupCount=retention_days,
            encoding="utf-8",
        )
        handler.setLevel(logging.INFO)
        handler.setFormatter(JSONFormatter())
        logger.addHandler(handler)
    return logger
