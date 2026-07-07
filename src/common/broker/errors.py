"""Broker runner exception hierarchy."""

from __future__ import annotations

from typing import Any, Mapping


class BrokerError(RuntimeError):
    """Base error raised by broker runner components."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "broker_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "details": self.details,
        }


class BrokerCapabilityError(BrokerError):
    """Raised when the selected adapter does not support an operation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "unsupported_broker_capability",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class BrokerConnectionError(BrokerError):
    """Raised when broker connectivity is unavailable."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="broker_connection_error", details=details)


class IBError(RuntimeError):
    """Base error for Interactive Brokers compatibility callers."""


class BrokerOrderError(BrokerError):
    """Raised for invalid or failed broker order operations."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "broker_order_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


def dom_not_supported() -> BrokerCapabilityError:
    return BrokerCapabilityError(
        "DOM strategies are deprecated and incompatible with broker runner v1",
        code="dom_not_supported",
    )


def options_trading_not_supported() -> BrokerCapabilityError:
    return BrokerCapabilityError(
        "Options trading is not supported by broker runner v1",
        code="options_trading_not_supported",
    )
