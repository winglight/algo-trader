"""Factory helpers to assemble the IB connection stack."""

from __future__ import annotations

from collections.abc import Callable
from typing import Mapping

from .config import IBSettings
from .manager import IBConnectionManager
from .registry import SessionLease, SessionRegistry
from .types import IBClient


class IBConnectionFactory:
    """Convenience wrapper composing a registry and connection manager."""

    def __init__(
        self,
        settings: IBSettings,
        *,
        client_factory: Callable[[], IBClient],
        registry: SessionRegistry | None = None,
    ) -> None:
        self._settings = settings
        self._client_factory = client_factory
        self._registry = registry or SessionRegistry(settings.gateway.client_id_base)

    @property
    def registry(self) -> SessionRegistry:
        return self._registry

    def create_manager(self) -> IBConnectionManager:
        """Instantiate a connection manager sharing the factory registry."""

        return IBConnectionManager(
            settings=self._settings,
            client_factory=self._client_factory,
            registry=self._registry,
        )

    def acquire_session(
        self,
        owner: str,
        scope: str,
        *,
        metadata: Mapping[str, str] | None = None,
    ) -> SessionLease:
        """Acquire a session lease for ``owner`` and ``scope``."""

        return self._registry.acquire(owner, scope, metadata=metadata)

    def release_session(self, client_id: int) -> SessionLease:
        """Release a previously acquired session lease."""

        return self._registry.release(client_id)
