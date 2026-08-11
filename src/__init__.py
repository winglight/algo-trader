"""Algo Trader package initialisation."""

from __future__ import annotations

import logging

from .ib_log_filter import IBExpectedScannerCancellationFilter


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


def _suppress_ib_cancelled_error() -> None:
    """Suppress noisy CancelledError logs from ib_async."""

    class IBCancelledErrorFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            # Suppress "API connection failed: CancelledError()" logs
            # These occur when connection tasks are cancelled during shutdown/restart
            return "API connection failed: CancelledError()" not in record.getMessage()

    logging.getLogger("ib_async.client").addFilter(IBCancelledErrorFilter())
    logging.getLogger("ib_async.wrapper").addFilter(
        IBExpectedScannerCancellationFilter()
    )


_enable_structured_logging()
_suppress_ib_cancelled_error()

__all__ = ["_enable_structured_logging"]
