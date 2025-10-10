"""Custom exceptions for the :mod:`ib_async` integration layer."""

from __future__ import annotations


class IBError(RuntimeError):
    """Base error for IB integration issues."""


class IBConnectionError(IBError):
    """Raised when the client cannot connect to the IB gateway."""


class IBOrderError(IBError):
    """Raised for order submission failures."""


class IBMarketDataError(IBError):
    """Raised when market data subscriptions cannot be established."""
