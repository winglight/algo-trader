"""Bootstrap logic for configuring project loggers."""

from __future__ import annotations

import json
import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from .config import LoggingConfig
from .context import ContextRequestIdManager, RequestIdFilter


class _IBAsyncCancellationFilter(logging.Filter):
    """Filter out expected IB cancellation errors from the logs."""

    _CANCELLATION_PHRASES = (
        "historical market data service error message:api historical data query cancelled",
    )

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401 - inherited
        if record.name != "ib_async.wrapper":
            return True
        message = record.getMessage().lower()
        return not any(phrase in message for phrase in self._CANCELLATION_PHRASES)


def _install_ib_async_filters() -> None:
    """Ensure benign IB cancellation errors do not surface as log noise."""

    ib_logger = logging.getLogger("ib_async.wrapper")
    for existing in ib_logger.filters:
        if isinstance(existing, _IBAsyncCancellationFilter):
            return
    ib_logger.addFilter(_IBAsyncCancellationFilter())

__all__ = ["setup_logging"]


class JSONFormatter(logging.Formatter):
    """A minimal JSON formatter for structured logging."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: D401 - inherited
        record_dict: dict[str, Any] = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        if record.exc_info:
            record_dict["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            record_dict["stack_info"] = self.formatStack(record.stack_info)
        for key, value in record.__dict__.items():
            if key.startswith("_") or key in record_dict:
                continue
            if key in {"args", "msg"}:
                continue
            try:
                json.dumps(value)
                record_dict[key] = value
            except TypeError:
                record_dict[key] = repr(value)
        return json.dumps(record_dict, ensure_ascii=False)


def _coerce_level(level: Any) -> int:
    if isinstance(level, str):
        return logging._nameToLevel.get(level.upper(), logging.INFO)
    return int(level)


def setup_logging(config: LoggingConfig) -> logging.Logger:
    """Configure and return a logger for the provided configuration."""

    level = _coerce_level(config.level)
    log_path = config.resolve_log_path()
    handler = TimedRotatingFileHandler(
        filename=str(log_path),
        when=config.rotation,
        interval=1,
        backupCount=max(config.retention_days, 0),
        encoding="utf-8",
        utc=False,
    )

    manager = ContextRequestIdManager()
    handler.addFilter(RequestIdFilter(manager))

    formatter: logging.Formatter
    if config.json_format:
        formatter = JSONFormatter(**config.formatter_kwargs)
    else:
        default_format = config.formatter_kwargs.get(
            "fmt",
            "%(asctime)s - %(name)s - %(levelname)s - %(request_id)s - %(message)s",
        )
        formatter = logging.Formatter(
            fmt=default_format,
            datefmt=config.formatter_kwargs.get("datefmt"),
        )
    handler.setFormatter(formatter)

    handler._algo_trader_managed = True  # type: ignore[attr-defined]

    root_logger = logging.getLogger()
    for existing in list(root_logger.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            root_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    root_logger.setLevel(level)
    root_logger.addHandler(handler)

    stream_handler: logging.Handler | None = None
    if config.stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.addFilter(RequestIdFilter(manager))
        stream_handler.setFormatter(formatter)
        stream_handler._algo_trader_managed = True  # type: ignore[attr-defined]
        root_logger.addHandler(stream_handler)

    _install_ib_async_filters()

    logger = logging.getLogger(config.module_name)
    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = True

    extra = {
        "log_path": str(Path(log_path)),
        "level": logging.getLevelName(level),
        "stream_enabled": stream_handler is not None,
    }
    logger.debug("Logger configured", extra=extra)
    return logger
