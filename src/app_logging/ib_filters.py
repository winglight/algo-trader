"""Logging filters for Interactive Brokers integrations."""

from __future__ import annotations

import logging

__all__ = ["IBError300Filter"]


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
