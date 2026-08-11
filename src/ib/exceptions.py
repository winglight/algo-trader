"""Custom exceptions for the :mod:`ib_async` integration layer."""

from typing import Any, Mapping

from ati_shared_sdk.common.broker.errors import BrokerError, IBError


class IBConnectionError(IBError):
    """Raised when the client cannot connect to the IB gateway."""


class IBOrderError(IBError):
    """Raised for order submission failures."""


class IBMarketDataError(BrokerError):
    """Raised when market data subscriptions cannot be established."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "broker_market_data_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class IBScreenerError(IBMarketDataError):
    """Stable adapter-neutral projection of a native IB Screener failure."""
