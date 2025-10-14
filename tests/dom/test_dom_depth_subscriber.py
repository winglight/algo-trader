import asyncio
from dataclasses import dataclass
from typing import Any, Callable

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
    def __init__(self) -> None:
        self.updateEvent = FakeUpdateEvent()
        self.domBids: list[FakeLevel] = []
        self.domAsks: list[FakeLevel] = []

    def push(self, bids: list[tuple[float, float]], asks: list[tuple[float, float]]) -> None:
        self.domBids = [FakeLevel(*bid) for bid in bids]
        self.domAsks = [FakeLevel(*ask) for ask in asks]
        self.updateEvent.fire()


class FakeIB:
    def __init__(self) -> None:
        self.cancelled: list[Any] = []
        self.requests: list[tuple[Any, int, bool, FakeTicker]] = []

    def reqMktDepth(self, contract: Any, numRows: int, isSmartDepth: bool) -> FakeTicker:
        ticker = FakeTicker()
        self.requests.append((contract, numRows, isSmartDepth, ticker))
        return ticker

    def cancelMktDepth(self, contract: Any) -> None:
        self.cancelled.append(contract)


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
class FakeContracts:
    def get_future_contract(self, symbol: str, exchange: str = "CME") -> str:
        return f"{symbol}-{exchange}"

    def get_stock_contract(self, symbol: str) -> str:
        return f"{symbol}-STK"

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
    ticker = ib.requests[0][3]
    ticker.push(bids=[(100.0, 2.0)], asks=[(101.0, 3.0)])
    await asyncio.sleep(0.05)

    assert len(updates) == 1
    update = updates[0]
    assert update.symbol == "ES"
    assert str(update.bids[0].price) == "100.0"
    assert str(update.asks[0].price) == "101.0"
    assert update.metadata == {}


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
    cancel_arg = ib.cancelled[0]
    ticker = ib.requests[0][3]
    if getattr(ticker, "reqId", None) is not None:
        assert cancel_arg == ticker.reqId
    else:
        assert cancel_arg is ticker
    assert subscriber.active_symbols() == ()


def test_error_when_connection_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_run_error_when_connection_missing(monkeypatch))


async def _run_error_when_connection_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    ib = FakeIB()
    manager = FakeConnectionManager(ib)
    manager.connected = False
    subscriber = DepthSubscriber(manager)

    with pytest.raises(DepthSubscriptionError):
        await subscriber.subscribe("ES", lambda update: None)

