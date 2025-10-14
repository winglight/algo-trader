"""Algo Trader package initialisation."""

from __future__ import annotations

import logging


def _enable_structured_logging() -> None:
    """Monkey patch logging to accept arbitrary keyword fields."""

    if getattr(logging.Logger, "_algo_trader_structured", False):  # type: ignore[attr-defined]
        return

    original_log = logging.Logger.log
    original__log = logging.Logger._log

    def structured_log(self, level, msg, *args, **kwargs):
        extra = kwargs.pop("extra", None)
        exc_info = kwargs.pop("exc_info", None)
        stack_info = kwargs.pop("stack_info", False)
        stacklevel = kwargs.pop("stacklevel", 1)
        if kwargs:
            merged_extra = dict(extra or {})
            merged_extra.update(kwargs)
            extra = merged_extra
        return original_log(
            self,
            level,
            msg,
            *args,
            extra=extra,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
        )

    def structured__log(
        self,
        level,
        msg,
        args,
        exc_info=None,
        extra=None,
        stack_info=False,
        stacklevel=1,
        **kwargs,
    ):
        if kwargs:
            merged_extra = dict(extra or {})
            merged_extra.update(kwargs)
            extra = merged_extra
        return original__log(
            self,
            level,
            msg,
            args,
            exc_info=exc_info,
            extra=extra,
            stack_info=stack_info,
            stacklevel=stacklevel,
        )

    logging.Logger.log = structured_log  # type: ignore[assignment]
    logging.Logger._log = structured__log  # type: ignore[assignment]
    logging.Logger._algo_trader_structured = True  # type: ignore[attr-defined]


class _IBHistoricalCancellationFilter(logging.Filter):
    """Filter out benign IB historical cancellation errors."""

    _CANCELLATION_FRAGMENT = (
        "Historical Market Data Service error message:API historical data query cancelled"
    )

    def filter(self, record: logging.LogRecord) -> bool:  # pragma: no cover - logging glue
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        if self._CANCELLATION_FRAGMENT in str(message):
            return False
        return True


def _suppress_ib_async_noise() -> None:
    """Prevent noisy cancellation errors from cluttering logs."""

    logger = logging.getLogger("ib_async.wrapper")
    # ``logging.Filter`` instances are not hashable, so we track installation via
    # a sentinel attribute on the logger to avoid attaching duplicates.
    if getattr(logger, "_algo_trader_ib_filter", False):  # type: ignore[attr-defined]
        return
    logger.addFilter(_IBHistoricalCancellationFilter())
    logger._algo_trader_ib_filter = True  # type: ignore[attr-defined]


_enable_structured_logging()
_suppress_ib_async_noise()

__all__ = ["_enable_structured_logging", "_suppress_ib_async_noise"]
