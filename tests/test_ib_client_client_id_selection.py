import asyncio
from types import SimpleNamespace

import pytest

from src.common.ib_gateway import IBGatewaySettings
from src.ib.client import IBAsyncClient
from src.ib.exceptions import IBConnectionError, IBMarketDataError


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


class _FakeTicker:
    def __init__(self, req_id: int) -> None:
        self.reqId = req_id
        self.updateEvent = _Event()


class _FakeStreamingIB:
    def __init__(self) -> None:
        self.errorEvent = _Event()
        self._connected = True
        self.cancelled: list[int] = []

    def isConnected(self) -> bool:
        return self._connected

    def reqMktData(self, contract, genericTickList, snapshot, regulatorySnapshot):
        return _FakeTicker(7)

    def cancelMktData(self, contract) -> None:
        self.cancelled.append(getattr(contract, "conId", -1))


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


@pytest.mark.asyncio
async def test_competing_live_session_event_does_not_trigger_reconnect() -> None:
    attempts: list[int] = []

    def factory() -> _FakeIB:
        return _FakeIB(attempts)

    client = IBAsyncClient(IBGatewaySettings(client_id=20), ib_factory=factory)
    ib = factory()
    scheduled: list[str | None] = []

    async def fake_schedule_reconnect(*, reason: str | None = None) -> None:
        scheduled.append(reason)

    client._schedule_reconnect = fake_schedule_reconnect  # type: ignore[method-assign]
    client._install_core_listeners_once(ib)
    ib.errorEvent.emit(
        -1,
        10197,
        "No market data during competing live session",
        None,
    )
    await asyncio.sleep(0)

    assert scheduled == []


@pytest.mark.asyncio
async def test_1102_event_does_not_trigger_reconnect() -> None:
    ib = _FakeIB([])
    client = IBAsyncClient(IBGatewaySettings(client_id=20))
    scheduled: list[str | None] = []
    states: list[tuple[str, dict]] = []

    async def fake_schedule_reconnect(*, reason: str | None = None) -> None:
        scheduled.append(reason)

    client._schedule_reconnect = fake_schedule_reconnect  # type: ignore[method-assign]
    client.add_connection_listener(lambda state, payload: states.append((state, dict(payload))))
    client._install_core_listeners_once(ib)
    ib.errorEvent.emit(
        -1,
        1102,
        "Connectivity between IBKR and Trader Workstation has been restored - data maintained.",
        None,
    )
    await asyncio.sleep(0)

    assert scheduled == []
    assert states == [
        (
            "restored",
            {
                "state": "restored",
                "host": "127.0.0.1",
                "port": 4001,
                "client_id": 20,
                "connected_since": None,
                "reconnect_reason": "ib_error_1102",
                "code": 1102,
                "message": "Connectivity between IBKR and Trader Workstation has been restored - data maintained.",
            },
        )
    ]


@pytest.mark.asyncio
async def test_1101_event_triggers_reconnect() -> None:
    ib = _FakeIB([])
    client = IBAsyncClient(IBGatewaySettings(client_id=20))
    scheduled: list[str | None] = []

    async def fake_schedule_reconnect(*, reason: str | None = None) -> None:
        scheduled.append(reason)

    client._schedule_reconnect = fake_schedule_reconnect  # type: ignore[method-assign]
    client._install_core_listeners_once(ib)
    ib.errorEvent.emit(
        -1,
        1101,
        "Connectivity between IBKR and Trader Workstation has been restored - data lost.",
        None,
    )
    await asyncio.sleep(0)

    assert scheduled == ["ib_error_1101"]


@pytest.mark.asyncio
async def test_stream_real_time_price_raises_on_competing_live_session_error() -> None:
    client = IBAsyncClient(IBGatewaySettings(client_id=20))
    fake_ib = _FakeStreamingIB()
    client._ib = fake_ib
    client._connected.set()
    client._loop = asyncio.get_running_loop()

    contract = SimpleNamespace(conId=101, symbol="MES")
    stream = await client.stream_real_time_price(contract)
    next_task = asyncio.create_task(stream.__anext__())
    await asyncio.sleep(0)
    fake_ib.errorEvent.emit(
        7,
        10197,
        "No market data during competing live session",
        None,
    )

    with pytest.raises(IBMarketDataError, match="Real-time market data request rejected by IB"):
        await next_task

    await stream.aclose()
