"""Custom exceptions for the :mod:`ib_async` integration layer."""

from ati_shared_sdk.common.broker.errors import IBError


class IBConnectionError(IBError):
    """Raised when the client cannot connect to the IB gateway."""


class IBOrderError(IBError):
    """Raised for order submission failures."""


class IBMarketDataError(IBError):
    """Raised when market data subscriptions cannot be established."""
