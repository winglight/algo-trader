"""Session tracking primitives for IB connection consumers."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from heapq import heappop, heappush
from threading import RLock
from typing import Iterable, Mapping, MutableMapping

from .errors import SessionAcquisitionError
from .states import ConnectionState


@dataclass(slots=True)
class SessionLease:
    """Represents an allocated client id for a consumer of the connection service."""

    client_id: int
    owner: str
    scope: str
    acquired_at: datetime = field(default_factory=lambda: datetime.now(tz=timezone.utc))
    metadata: Mapping[str, str] | None = None


@dataclass(slots=True)
class ConnectionEvent:
    """Audit entry describing connection state changes."""

    timestamp: datetime
    host: str
    port: int
    state: ConnectionState
    attempt: int
    detail: str | None = None


class SessionRegistry:
    """Manage allocation of client identifiers and maintain connection history."""

    def __init__(self, client_id_base: int, *, history_size: int = 256) -> None:
        self._client_id_base = client_id_base
        self._next_client_id = client_id_base + 1  # reserve ``client_id_base`` for the manager itself
        self._history = deque[ConnectionEvent](maxlen=history_size)
        self._leases: MutableMapping[int, SessionLease] = {}
        self._owner_scope_index: MutableMapping[tuple[str, str], int] = {}
        self._free_ids: list[int] = []
        self._lock = RLock()

    @property
    def manager_client_id(self) -> int:
        """Client identifier used by the connection manager itself."""

        return self._client_id_base

    def acquire(self, owner: str, scope: str, *, metadata: Mapping[str, str] | None = None) -> SessionLease:
        """Acquire a new session lease for ``owner`` within ``scope``."""

        key = (owner, scope)
        with self._lock:
            if key in self._owner_scope_index:
                raise SessionAcquisitionError(
                    f"{owner!r} already holds a session lease for scope {scope!r}"
                )

            client_id = self._allocate_client_id()
            lease = SessionLease(client_id=client_id, owner=owner, scope=scope, metadata=metadata)
            self._leases[client_id] = lease
            self._owner_scope_index[key] = client_id
            return lease

    def release(self, client_id: int) -> SessionLease:
        """Release the lease associated with ``client_id``."""

        with self._lock:
            lease = self._leases.pop(client_id, None)
            if lease is None:
                raise SessionAcquisitionError(f"client_id {client_id} is not allocated")

            key = (lease.owner, lease.scope)
            self._owner_scope_index.pop(key, None)
            heappush(self._free_ids, client_id)
            return lease

    def get(self, client_id: int) -> SessionLease | None:
        """Return the active lease for ``client_id`` if available."""

        with self._lock:
            return self._leases.get(client_id)

    def active_leases(self) -> Iterable[SessionLease]:
        """Return a snapshot of all active leases."""

        with self._lock:
            return list(sorted(self._leases.values(), key=lambda lease: lease.client_id))

    def record_connection_event(
        self,
        *,
        host: str,
        port: int,
        state: ConnectionState,
        attempt: int,
        detail: str | None = None,
    ) -> None:
        """Record a connection lifecycle event."""

        event = ConnectionEvent(
            timestamp=datetime.now(tz=timezone.utc),
            host=host,
            port=port,
            state=state,
            attempt=attempt,
            detail=detail,
        )
        with self._lock:
            self._history.append(event)

    def history(self) -> Iterable[ConnectionEvent]:
        """Return the recorded connection history entries."""

        with self._lock:
            return tuple(self._history)

    def _allocate_client_id(self) -> int:
        if self._free_ids:
            return heappop(self._free_ids)

        client_id = self._next_client_id
        self._next_client_id += 1
        return client_id
