"""Logging policy for expected IB scanner cancellation acknowledgements."""

from __future__ import annotations

import logging
import re
import threading
import time


_SCANNER_CANCELLED = re.compile(
    r"Error\s+162,\s*reqId\s+(-?\d+):.*API scanner subscription cancelled",
    re.IGNORECASE,
)
_EXPECTED_TTL_SECONDS = 60.0
_EXPECTED: dict[int, float] = {}
_LOCK = threading.Lock()


def mark_expected_scanner_cancellation(req_id: int | None) -> None:
    """Mark one native reqId before actively cancelling its scanner stream."""

    if req_id is None:
        return
    now = time.monotonic()
    with _LOCK:
        _discard_expired(now)
        _EXPECTED[int(req_id)] = now + _EXPECTED_TTL_SECONDS


class IBExpectedScannerCancellationFilter(logging.Filter):
    """Demote only acknowledgements paired with an active local cancellation."""

    def filter(self, record: logging.LogRecord) -> bool:
        match = _SCANNER_CANCELLED.search(record.getMessage())
        if match is None:
            return True
        req_id = int(match.group(1))
        now = time.monotonic()
        with _LOCK:
            _discard_expired(now)
            expected = _EXPECTED.pop(req_id, None)
        if expected is None:
            return True
        record.levelno = logging.DEBUG
        record.levelname = "DEBUG"
        record.ib_expected_cancellation = True  # type: ignore[attr-defined]
        return True


def _discard_expired(now: float) -> None:
    for req_id, deadline in tuple(_EXPECTED.items()):
        if deadline <= now:
            _EXPECTED.pop(req_id, None)


__all__ = [
    "IBExpectedScannerCancellationFilter",
    "mark_expected_scanner_cancellation",
]
