"""Bootstrap logic for configuring project loggers."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from logging.handlers import DatagramHandler, SocketHandler, TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from .config import LoggingConfig
from .context import ContextRequestIdManager, RequestIdFilter
from .ib_filters import (
    IBError300Filter,
    IBCancelMktDepthFilter,
    IBHistoricalCancelFilter,
    IBWrapperInfoFilter,
)

__all__ = ["setup_logging"]


class JSONFormatter(logging.Formatter):
    """A minimal JSON formatter for structured logging."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: D401 - inherited
        record_dict: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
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
                sanitized = self._sanitize(value)
                json.dumps(sanitized, ensure_ascii=False, allow_nan=False)
                record_dict[key] = sanitized
            except (TypeError, ValueError):
                record_dict[key] = repr(value)
        sanitized_record = self._sanitize(record_dict)
        try:
            return json.dumps(sanitized_record, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            fallback = {key: repr(value) for key, value in record_dict.items()}
            return json.dumps(fallback, ensure_ascii=False)

    def _sanitize(self, value: Any) -> Any:
        if isinstance(value, float):
            if math.isfinite(value):
                return value
            return str(value)
        if isinstance(value, Mapping):
            return {str(key): self._sanitize(sub_value) for key, sub_value in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self._sanitize(item) for item in value]
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return [self._sanitize(item) for item in value]
        return value


class StaticFieldFilter(logging.Filter):
    """Inject static fields into every log record."""

    def __init__(self, fields: Mapping[str, object] | None = None) -> None:
        super().__init__()
        self._fields = dict(fields or {})

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401 - inherited
        for key, value in self._fields.items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


def _coerce_level(level: Any) -> int:
    if isinstance(level, str):
        return logging._nameToLevel.get(level.upper(), logging.INFO)
    return int(level)


def _remove_managed_handlers(logger: logging.Logger) -> None:
    for existing in list(logger.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass


def setup_logging(config: LoggingConfig) -> logging.Logger:
    """Configure and return a logger for the provided configuration."""

    level = _coerce_level(config.level)
    log_path = config.resolve_log_path()
    try:
        log_path.touch(exist_ok=True)
    except Exception:
        pass
    handler = TimedRotatingFileHandler(
        filename=str(log_path),
        when=config.rotation,
        interval=1,
        backupCount=max(config.retention_days, 0),
        encoding="utf-8",
        utc=False,
    )

    manager = ContextRequestIdManager()
    request_id_filter = RequestIdFilter(manager)
    ib_filter = IBError300Filter()
    ib_cancel_filter = IBCancelMktDepthFilter()
    ib_hist_cancel_filter = IBHistoricalCancelFilter()
    ib_info_filter = IBWrapperInfoFilter()
    static_field_filter = StaticFieldFilter(config.elk_extra_fields)
    handler.addFilter(request_id_filter)
    handler.addFilter(ib_filter)
    handler.addFilter(ib_cancel_filter)
    handler.addFilter(ib_hist_cancel_filter)
    handler.addFilter(ib_info_filter)
    handler.addFilter(static_field_filter)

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
    handler.setLevel(level)

    handler._algo_trader_managed = True  # type: ignore[attr-defined]

    handler_logger_name = config.handler_logger_name or config.module_name
    handler_logger = logging.getLogger(handler_logger_name)
    handler_logger.setLevel(level)
    _remove_managed_handlers(handler_logger)
    handler_logger.addHandler(handler)

    logger = logging.getLogger(config.module_name)
    logger.setLevel(level)
    logger.propagate = True

    for existing in list(logger.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    for existing in list(root_logger.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            root_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    root_logger.addHandler(handler)

    stream_handler: logging.Handler | None = None
    if config.stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.addFilter(request_id_filter)
        stream_handler.addFilter(ib_filter)
        stream_handler.addFilter(ib_cancel_filter)
        stream_handler.addFilter(ib_hist_cancel_filter)
        stream_handler.addFilter(ib_info_filter)
        stream_handler.addFilter(static_field_filter)
        stream_handler.setFormatter(formatter)
        stream_handler._algo_trader_managed = True  # type: ignore[attr-defined]
        root_logger.addHandler(stream_handler)

    elk_handler: logging.Handler | None = None
    if config.elk_enabled and config.elk_host and config.elk_port:
        if config.elk_protocol == "udp":
            elk_handler = DatagramHandler(config.elk_host, config.elk_port)
        else:
            elk_handler = SocketHandler(config.elk_host, config.elk_port)
        elk_handler.setLevel(level)
        elk_handler.addFilter(request_id_filter)
        elk_handler.addFilter(ib_filter)
        elk_handler.addFilter(ib_cancel_filter)
        elk_handler.addFilter(ib_hist_cancel_filter)
        elk_handler.addFilter(ib_info_filter)
        elk_handler.addFilter(static_field_filter)
        elk_handler.setFormatter(formatter)
        elk_handler._algo_trader_managed = True  # type: ignore[attr-defined]
        root_logger.addHandler(elk_handler)

    extra = {
        "log_path": str(Path(log_path)),
        "level": logging.getLevelName(level),
        "stream_enabled": stream_handler is not None,
        "handler_logger": handler_logger_name,
        "elk_enabled": elk_handler is not None,
        "elk_endpoint": (
            f"{config.elk_host}:{config.elk_port}" if elk_handler is not None else None
        ),
    }
    logger.debug("Logger configured", extra=extra)
    return logger
