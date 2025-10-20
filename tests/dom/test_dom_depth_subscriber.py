import asyncio
from dataclasses import dataclass
from typing import Any, Callable, Optional

import pytest

from src.dom.depth_subscriber import DepthSubscriber, DepthSubscriptionError


class FakeLevel:
    def __init__(self, price: float, size: float) -> None:
        self.price = price
        self.size = size


class FakeUpdateEvent:
    def __init__(self) -> None:
        self.handlers: list[Callable[..., None]] = []

    def __iadd__(self, handler: Callable[..., None]):
        self.handlers.append(handler)
        return self

    def clear(self) -> None:
        self.handlers.clear()

    def fire(self) -> None:
        for handler in list(self.handlers):
            handler()


class FakeTicker:
    def __init__(self, req_id: int | None = None) -> None:
        self.updateEvent = FakeUpdateEvent()
        self.domBids: list[FakeLevel] = []
        self.domAsks: list[FakeLevel] = []
        self.reqId: int | None = req_id

    def push(self, bids: list[tuple[float, float]], asks: list[tuple[float, float]]) -> None:
        self.domBids = [FakeLevel(*bid) for bid in bids]
        self.domAsks = [FakeLevel(*ask) for ask in asks]
        self.updateEvent.fire()


class FakeErrorEvent:
    def __init__(self) -> None:
        self.handlers: list[Callable[..., None]] = []

    def __iadd__(self, handler: Callable[..., None]):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler: Callable[..., None]):
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def emit(self, payload: tuple[Any, ...]) -> None:
        for handler in list(self.handlers):
            handler(*payload)


class FakeIB:
    def __init__(self) -> None:
        self.cancelled: list[tuple[Any, bool]] = []
        self.requests: list[tuple[Any, int, bool, FakeTicker]] = []
        self._next_req_id = 1
        self.errorEvent = FakeErrorEvent()
        self.client = self

    def reqMktDepth(self, contract: Any, numRows: int, isSmartDepth: bool) -> FakeTicker:
        ticker = FakeTicker(self._next_req_id)
        self._next_req_id += 1
        self.requests.append((contract, numRows, isSmartDepth, ticker))
        return ticker

    def cancelMktDepth(self, contract: Any, isSmartDepth: bool = False) -> None:
        self.cancelled.append((contract, isSmartDepth))


class FakeConnectionManager:
    def __init__(self, ib: FakeIB) -> None:
        self._ib = ib
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    def get_ib_instance(self) -> FakeIB:
        return self._ib

    def run_in_connection_thread(self, func: Callable[[], Any], *, timeout: float | None = None) -> Any:
        return func()


@dataclass
class FakeContract:
    symbol: str
    exchange: str = ""
    primaryExchange: Optional[str] = None


class FakeContracts:
    def __init__(self) -> None:
        self.stock_requests: list[tuple[str, str]] = []

    def get_future_contract(self, symbol: str, exchange: str = "CME") -> FakeContract:
        return FakeContract(symbol=symbol, exchange=exchange, primaryExchange=exchange)

    def get_stock_contract(self, symbol: str, *, exchange: str | None = None) -> FakeContract:
        chosen_exchange = (exchange or "SMART").upper()
        self.stock_requests.append((symbol, chosen_exchange))
        primary = chosen_exchange if chosen_exchange != "SMART" else "NASDAQ"
        return FakeContract(symbol=symbol, exchange=chosen_exchange, primaryExchange=primary)

    INDEX_FUTURE_SYMBOLS = {"ES", "NQ"}


def test_subscribe_forwards_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_run_subscribe_forwards_updates(monkeypatch))


async def _run_subscribe_forwards_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    subscriber = DepthSubscriber(manager)
    monkeypatch.setattr(
        DepthSubscriber,
        "_resolve_ibkr_client",
        staticmethod(lambda: FakeContracts()),
    )

    updates = []

    async def callback(update):
        updates.append(update)

    await subscriber.subscribe("ES", callback, depth_levels=5)

    assert subscriber.active_symbols() == ("ES",)
    assert ib.requests[0][1] == 5
    assert ib.requests[0][2] is False
    ticker = ib.requests[0][3]
    ticker.push(bids=[(100.0, 2.0)], asks=[(101.0, 3.0)])
    await asyncio.sleep(0.05)

    assert len(updates) == 1
    update = updates[0]
    assert update.symbol == "ES"
    assert str(update.bids[0].price) == "100.0"
    assert str(update.asks[0].price) == "101.0"
    assert update.metadata == {}


def test_subscribe_uses_primary_exchange_when_smart_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asyncio.run(_run_subscribe_uses_primary_exchange_when_smart_contract(monkeypatch))


async def _run_subscribe_uses_primary_exchange_when_smart_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    subscriber = DepthSubscriber(manager)
    contracts = FakeContracts()
    monkeypatch.setattr(
        DepthSubscriber,
        "_resolve_ibkr_client",
        staticmethod(lambda: contracts),
    )

    await subscriber.subscribe("AAPL", lambda update: None)

    assert len(ib.requests) == 1
    contract, _, is_smart_depth, _ = ib.requests[0]
    assert isinstance(contract, FakeContract)
    assert contract.exchange == "NASDAQ"
    assert is_smart_depth is False


def test_subscribe_uses_metadata_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_run_subscribe_uses_metadata_exchange(monkeypatch))


async def _run_subscribe_uses_metadata_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    subscriber = DepthSubscriber(manager)
    contracts = FakeContracts()
    monkeypatch.setattr(
        DepthSubscriber,
        "_resolve_ibkr_client",
        staticmethod(lambda: contracts),
    )

    metadata = {"exchange": "island"}
    await subscriber.subscribe("AAPL", lambda update: None, metadata=metadata)

    assert contracts.stock_requests[0] == ("AAPL", "ISLAND")
    contract, _, is_smart_depth, _ = ib.requests[0]
    assert contract.exchange == "ISLAND"
    assert is_smart_depth is False


def test_subscribe_respects_metadata_override(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_run_subscribe_respects_metadata_override(monkeypatch))


async def _run_subscribe_respects_metadata_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    subscriber = DepthSubscriber(manager)
    contracts = FakeContracts()
    monkeypatch.setattr(
        DepthSubscriber,
        "_resolve_ibkr_client",
        staticmethod(lambda: contracts),
    )

    await subscriber.subscribe("ES", lambda update: None, metadata={"is_smart_depth": True})

    assert len(ib.requests) == 1
    _, _, is_smart_depth, _ = ib.requests[0]
    assert is_smart_depth is True


def test_unsubscribe_cancels_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_run_unsubscribe_cancels_stream(monkeypatch))


async def _run_unsubscribe_cancels_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    subscriber = DepthSubscriber(manager)
    monkeypatch.setattr(
        DepthSubscriber,
        "_resolve_ibkr_client",
        staticmethod(lambda: FakeContracts()),
    )

    async def callback(update):
        return None

    await subscriber.subscribe("AAPL", callback)
    await subscriber.unsubscribe("AAPL")

    assert len(ib.cancelled) == 1
    cancel_arg, cancel_smart = ib.cancelled[0]
    assert cancel_arg == ib.requests[0][3].reqId
    assert cancel_smart is False
    assert subscriber.active_symbols() == ()


def test_unsubscribe_respects_smart_depth_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asyncio.run(_run_unsubscribe_respects_smart_depth_flag(monkeypatch))


async def _run_unsubscribe_respects_smart_depth_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    subscriber = DepthSubscriber(manager)
    monkeypatch.setattr(
        DepthSubscriber,
        "_resolve_ibkr_client",
        staticmethod(lambda: FakeContracts()),
    )

    await subscriber.subscribe(
        "AAPL",
        lambda update: None,
        metadata={"is_smart_depth": True},
    )
    await subscriber.unsubscribe("AAPL")

    assert len(ib.cancelled) == 1
    cancel_arg, cancel_smart = ib.cancelled[0]
    assert cancel_arg == ib.requests[0][3].reqId
    assert cancel_smart is True


def test_error_when_connection_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_run_error_when_connection_missing(monkeypatch))


async def _run_error_when_connection_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    manager.connected = False
    subscriber = DepthSubscriber(manager)

    with pytest.raises(DepthSubscriptionError):
        await subscriber.subscribe("ES", lambda update: None)


def test_subscribe_records_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_run_subscribe_records_permission_error(monkeypatch))


async def _run_subscribe_records_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    subscriber = DepthSubscriber(manager)
    monkeypatch.setattr(
        DepthSubscriber,
        "_resolve_ibkr_client",
        staticmethod(lambda: FakeContracts()),
    )

    await subscriber.subscribe("AAPL", lambda update: None)

    assert subscriber.active_symbols() == ("AAPL",)
    request_contract, _, _, ticker = ib.requests[0]

    ib.errorEvent.emit((ticker.reqId, 10089, "Permission denied", request_contract))
    await asyncio.sleep(0.05)

    assert subscriber.active_symbols() == ()
    message, status = subscriber.get_last_error()
    assert status == 403
    assert message is not None and "Error 10089" in message
    assert len(ib.cancelled) == 1
    cancel_arg, cancel_smart = ib.cancelled[0]
    assert cancel_arg == ticker.reqId
    assert cancel_smart is False

