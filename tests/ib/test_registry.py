from __future__ import annotations

import pytest

from ib import SessionRegistry, SessionAcquisitionError, ConnectionState


def test_session_registry_allocation_and_reuse() -> None:
    registry = SessionRegistry(client_id_base=1000)

    lease_a = registry.acquire("orders", "stream")
    lease_b = registry.acquire("orders", "execution")

    assert lease_a.client_id == 1001
    assert lease_b.client_id == 1002

    registry.release(lease_a.client_id)
    lease_c = registry.acquire("market", "stream")
    assert lease_c.client_id == 1001  # reused from the free list


def test_session_registry_prevents_duplicate_scope() -> None:
    registry = SessionRegistry(client_id_base=2000)

    registry.acquire("orders", "stream")
    with pytest.raises(SessionAcquisitionError):
        registry.acquire("orders", "stream")


def test_session_registry_connection_history() -> None:
    registry = SessionRegistry(client_id_base=3000)

    registry.record_connection_event(host="gw", port=4001, state=ConnectionState.CONNECTING, attempt=1)
    registry.record_connection_event(host="gw", port=4001, state=ConnectionState.READY, attempt=1)

    history = list(registry.history())
    assert len(history) == 2
    assert history[0].state is ConnectionState.CONNECTING
    assert history[1].state is ConnectionState.READY
