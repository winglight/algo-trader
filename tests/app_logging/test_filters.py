"""Tests for application logging filters."""

from __future__ import annotations

import logging

from src.app_logging.ib_filters import IBError300Filter


def _build_record(
    name: str,
    msg: str,
    *,
    level: int = logging.INFO,
    extra: dict[str, object] | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name=name,
        level=level,
        pathname=__file__,
        lineno=10,
        msg=msg,
        args=(),
        exc_info=None,
    )
    for key, value in (extra or {}).items():
        setattr(record, key, value)
    return record


def test_ib_error_filter_blocks_known_message() -> None:
    filt = IBError300Filter()
    record = _build_record(
        "ib_async.wrapper",
        "ERROR 300: Can't find EId for ticker",
        level=logging.ERROR,
    )

    assert filt.filter(record) is False


def test_ib_error_filter_blocks_extra_payload() -> None:
    filt = IBError300Filter()
    record = _build_record(
        "ib_async.wrapper",
        "IB error received",
        extra={"payload": {"code": 300, "message": "Can't find EId for order"}},
    )

    assert filt.filter(record) is False


def test_ib_error_filter_allows_other_messages() -> None:
    filt = IBError300Filter()
    record = _build_record("ib_async.wrapper", "order placed successfully")

    assert filt.filter(record) is True


def test_ib_error_filter_allows_other_loggers() -> None:
    filt = IBError300Filter()
    record = _build_record("ib_async.client", "ERROR 300: Can't find EId for ticker")

    assert filt.filter(record) is True
