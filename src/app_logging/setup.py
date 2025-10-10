"""Bootstrap logic for configuring project loggers."""

from __future__ import annotations

import json
import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from .config import LoggingConfig
from .context import ContextRequestIdManager, RequestIdFilter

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

    logger = logging.getLogger(config.module_name)
    logger.setLevel(_coerce_level(config.level))
    logger.handlers.clear()
    logger.propagate = False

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
    logger.addHandler(handler)

    if config.stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(_coerce_level(config.level))
        stream_handler.addFilter(RequestIdFilter(manager))
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    logger.debug("Logger configured", extra={"log_path": str(Path(log_path))})
    return logger
