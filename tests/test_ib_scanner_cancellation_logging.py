from __future__ import annotations

import logging

from algo_trader_broker_adapter_ibkr_paper.logging_policy import (
    IBExpectedScannerCancellationFilter,
    mark_expected_scanner_cancellation,
)


def _record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="ib_async.wrapper",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )


def test_active_scanner_cancel_acknowledgement_is_demoted_once() -> None:
    filter_ = IBExpectedScannerCancellationFilter()
    mark_expected_scanner_cancellation(41)
    expected = _record(
        "Error 162, reqId 41: Historical Market Data Service error message:"
        "API scanner subscription cancelled: 41"
    )

    assert filter_.filter(expected) is True
    assert expected.levelno == logging.DEBUG
    assert expected.levelname == "DEBUG"
    assert expected.ib_expected_cancellation is True  # type: ignore[attr-defined]

    repeated = _record(
        "Error 162, reqId 41: Historical Market Data Service error message:"
        "API scanner subscription cancelled: 41"
    )
    assert filter_.filter(repeated) is True
    assert repeated.levelno == logging.ERROR


def test_untracked_scanner_cancel_and_other_162_errors_remain_errors() -> None:
    filter_ = IBExpectedScannerCancellationFilter()
    untracked = _record(
        "Error 162, reqId 99: Historical Market Data Service error message:"
        "API scanner subscription cancelled: 99"
    )
    competing = _record(
        "Error 162, reqId 42: Trading TWS session is connected from a different IP"
    )

    assert filter_.filter(untracked) is True
    assert untracked.levelno == logging.ERROR
    assert filter_.filter(competing) is True
    assert competing.levelno == logging.ERROR
