"""Custom exceptions for the IB connection module."""

from __future__ import annotations


class IBConnectionError(RuntimeError):
    """Raised when the connection manager encounters an unrecoverable error."""


class GatewayUnavailableError(IBConnectionError):
    """Raised when no configured gateway is reachable."""


class SessionAcquisitionError(RuntimeError):
    """Raised when a session lease cannot be acquired or released."""
