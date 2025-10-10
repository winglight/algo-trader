"""Reusable client wrappers for services interacting with the IB connection stack."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable, Mapping, TypeVar

from .manager import IBConnectionManager
from .registry import SessionLease
from .types import IBClient

__all__ = ["IBServiceClient", "IBServiceSession"]

T = TypeVar("T")


@dataclass(slots=True)
class IBServiceSession:
    """Container bundling an active IB client handle with its session lease."""

    client: IBClient
    lease: SessionLease


class IBServiceClient:
    """Template helper that coordinates session leases for downstream services."""

    def __init__(
        self,
        manager: IBConnectionManager,
        *,
        owner: str,
        default_scope: str,
        default_metadata: Mapping[str, str] | None = None,
        connect_timeout: float | None = None,
    ) -> None:
        self._manager = manager
        self._owner = owner
        self._default_scope = default_scope
        self._default_metadata = dict(default_metadata) if default_metadata else None
        self._connect_timeout = connect_timeout

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def default_scope(self) -> str:
        return self._default_scope

    async def ensure_connection(self, *, timeout: float | None = None) -> IBClient:
        """Ensure the connection manager is running and wait for a ready client."""

        await self._manager.start()
        timeout = self._connect_timeout if timeout is None else timeout
        return await self._manager.wait_until_ready(timeout=timeout)

    @asynccontextmanager
    async def acquire(
        self,
        scope: str | None = None,
        *,
        metadata: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> AsyncIterator[IBServiceSession]:
        """Acquire a temporary session lease and yield the active client context."""

        client = await self.ensure_connection(timeout=timeout)
        lease_metadata = self._merge_metadata(metadata)
        lease = self._manager.registry.acquire(
            self._owner,
            scope or self._default_scope,
            metadata=lease_metadata,
        )

        try:
            yield IBServiceSession(client=client, lease=lease)
        finally:
            self._manager.registry.release(lease.client_id)

    async def execute(
        self,
        handler: Callable[[IBServiceSession], Awaitable[T]],
        *,
        scope: str | None = None,
        metadata: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> T:
        """Acquire a session, invoke ``handler`` with it, and release afterwards."""

        async with self.acquire(scope, metadata=metadata, timeout=timeout) as session:
            return await handler(session)

    def _merge_metadata(self, metadata: Mapping[str, str] | None) -> Mapping[str, str] | None:
        if not self._default_metadata and metadata is None:
            return None

        merged: dict[str, str] = {}
        if self._default_metadata:
            merged.update(self._default_metadata)
        if metadata:
            merged.update(metadata)
        return merged
