import asyncio

import pytest

from src.common.ib_gateway import IBGatewaySettings
from src.ib.client import IBAsyncClient
from src.ib.exceptions import IBConnectionError


class _Event:
    def __init__(self) -> None:
        self._handlers: list = []

    def __iadd__(self, handler):
        self._handlers.append(handler)
        return self

    def __isub__(self, handler):
        try:
            self._handlers.remove(handler)
        except ValueError:
            pass
        return self

    def emit(self, *args) -> None:
        for handler in list(self._handlers):
            handler(*args)


class _FakeIB:
    def __init__(
        self,
        attempts: list[int],
        *,
        occupied_ids: set[int] | None = None,
        timeout_ids: set[int] | None = None,
    ) -> None:
        self._attempts = attempts
        self._occupied_ids = occupied_ids or set()
        self._timeout_ids = timeout_ids or set()
        self._connected = False
        self.errorEvent = _Event()

    async def connectAsync(
        self,
        host: str,
        port: int,
        *,
        clientId: int,
        timeout: float,
        readonly: bool,
    ) -> None:
        self._attempts.append(clientId)
        if clientId in self._timeout_ids:
            raise asyncio.TimeoutError()
        if clientId in self._occupied_ids:
            self.errorEvent.emit(
                -1,
                326,
                "Unable to connect as the client id is already in use.",
                None,
            )
            raise ConnectionError("client id is already in use")
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def isConnected(self) -> bool:
        return self._connected


@pytest.mark.asyncio
async def test_connect_reuses_last_successful_client_id_on_reconnect() -> None:
    attempts: list[int] = []

    def factory() -> _FakeIB:
        return _FakeIB(attempts, occupied_ids={20})

    client = IBAsyncClient(IBGatewaySettings(client_id=20), ib_factory=factory)
    await client.connect()

    assert client.client_id == 21
    assert attempts == [20, 21]

    attempts.clear()
    await client.disconnect()
    await client.connect()

    assert client.client_id == 21
    assert attempts == [21]


@pytest.mark.asyncio
async def test_connect_timeout_does_not_switch_client_id_without_conflict() -> None:
    attempts: list[int] = []

    def factory() -> _FakeIB:
        return _FakeIB(attempts, timeout_ids={20})

    client = IBAsyncClient(IBGatewaySettings(client_id=20), ib_factory=factory)

    with pytest.raises(IBConnectionError):
        await client.connect()

    assert attempts == [20]


def test_client_id_fallback_predicate_requires_conflict_signal() -> None:
    assert (
        IBAsyncClient._should_retry_with_client_id_fallback([], asyncio.TimeoutError())
        is False
    )
    assert (
        IBAsyncClient._should_retry_with_client_id_fallback(
            [(326, "client id already in use")], asyncio.TimeoutError()
        )
        is True
    )


def test_competing_live_session_predicate_matches_code_or_message() -> None:
    assert IBAsyncClient._is_competing_live_session_error(
        10197, "No market data during competing live session"
    )
    assert IBAsyncClient._is_competing_live_session_error(
        None, "Error 10197: No market data during competing live session"
    )
    assert IBAsyncClient._is_competing_live_session_error(
        None, "Error 162: Trading TWS session is connected from a different IP address"
    )
    assert IBAsyncClient._is_competing_live_session_error(None, "client id already in use") is False
