"""Logging filters for Interactive Brokers integrations."""

from __future__ import annotations

import logging

__all__ = ["IBError300Filter", "IBCancelMktDepthFilter"]


class IBError300Filter(logging.Filter):
    """Filter out noisy IB API error 300 messages."""

    target_logger = "ib_async.wrapper"
    error_code = "300"
    error_message = "Can't find EId"

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401 - inherited
        if record.name != self.target_logger:
            return True

        if self._matches(record.getMessage()):
            return False

        for key, value in record.__dict__.items():
            if key in {"msg", "args"}:
                continue
            if self._matches(value):
                return False

        return True

    @classmethod
    def _matches(cls, value: object) -> bool:
        if value is None:
            return False

        if isinstance(value, str):
            text = value
        else:
            try:
                text = str(value)
            except Exception:
                return False

        return cls.error_code in text and cls.error_message in text


class IBCancelMktDepthFilter(logging.Filter):
    """Filter out noisy IB cancelMktDepth 'No reqId found' messages."""

    target_logger = "ib_async.ib"
    error_patterns = [
        "cancelMktDepth: No reqId found",
        "cancelMktData: No reqId found",
        "cancelHistoricalData: No reqId found",
    ]

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401 - inherited
        if record.name != self.target_logger:
            return True

        message = record.getMessage()
        if any(pattern in message for pattern in self.error_patterns):
            return False

        # Also check other record attributes
        for key, value in record.__dict__.items():
            if key in {"msg", "args"}:
                continue
            if self._matches_patterns(value):
                return False

        return True

    @classmethod
    def _matches_patterns(cls, value: object) -> bool:
        if value is None:
            return False

        if isinstance(value, str):
            text = value
        else:
            try:
                text = str(value)
            except Exception:
                return False

        return any(pattern in text for pattern in cls.error_patterns)
