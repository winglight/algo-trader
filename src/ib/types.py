"""Protocol definitions for IB API adapters."""

from __future__ import annotations

from typing import Protocol


class IBClient(Protocol):
    """Protocol describing the minimal IB API client surface used by the manager."""

    async def connect(self, host: str, port: int, client_id: int, timeout: float | None = None) -> None:
        """Establish the connection to the gateway."""

    async def disconnect(self) -> None:
        """Close the connection to the gateway."""

    def is_connected(self) -> bool:
        """Return whether the client currently considers itself connected."""
