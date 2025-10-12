import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from typing import Awaitable, Callable

import pytest

from src.dom import DomDepthUpdate, DomLevel, DomService, DomSnapshot, DomSymbolConfig


class FakeSubscriber:
    def __init__(self) -> None:
        self.callbacks: dict[str, Callable[[DomDepthUpdate], Awaitable[None]]] = {}
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []

    async def subscribe(
        self,
        symbol: str,
        callback: Callable[[DomDepthUpdate], Awaitable[None]],
        *,
        depth_levels: int = 10,
        metadata: dict | None = None,
        force_restart: bool = False,
    ) -> None:
        self.callbacks[symbol] = callback
        self.subscribed.append(symbol)
        self.depth_levels = depth_levels
        self.metadata = metadata or {}
        self.force_restart = force_restart

    async def unsubscribe(self, symbol: str) -> None:
        self.callbacks.pop(symbol, None)
        self.unsubscribed.append(symbol)


class FakeCache:
    def __init__(self) -> None:
        self.updates: list[DomDepthUpdate] = []
        self.snapshots: list[DomSnapshot] = []

    def apply_update(self, update: DomDepthUpdate) -> DomSnapshot:
        self.updates.append(update)
        snapshot = DomSnapshot(
            symbol=update.symbol,
            bids=update.bids,
            asks=update.asks,
            received_at=update.received_at,
            metadata=update.metadata,
        )
        self.snapshots.append(snapshot)
        return snapshot

    async def flush(self) -> None:  # pragma: no cover - not triggered in tests
        pass


class FakeAggregator:
    def __init__(self) -> None:
        self.snapshots: list[DomSnapshot] = []

    def process_snapshot(self, snapshot: DomSnapshot) -> None:
        self.snapshots.append(snapshot)


class FakeTuner:
    def __init__(self) -> None:
        self.snapshots: list[DomSnapshot] = []
        self.called_async = False

    async def observe_snapshot(self, snapshot: DomSnapshot) -> None:
        self.snapshots.append(snapshot)
        self.called_async = True


class FakeTracker:
    def __init__(self) -> None:
        self.snapshots: list[DomSnapshot] = []

    def track_snapshot(self, snapshot: DomSnapshot) -> None:
        self.snapshots.append(snapshot)


def test_dom_service_routes_updates_to_dependencies() -> None:
    asyncio.run(_run_routes_updates())


async def _run_routes_updates() -> None:
    subscriber = FakeSubscriber()
    cache = FakeCache()
    aggregator = FakeAggregator()
    tuner = FakeTuner()
    tracker = FakeTracker()

    service = DomService(
        depth_subscriber=subscriber,
        cache=cache,
        stats_aggregator=aggregator,
        parameter_tuner=tuner,
        signal_tracker=tracker,
    )

    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="ES"))

    update = DomDepthUpdate(
        symbol="ES",
        bids=(DomLevel(price=Decimal("1"), size=Decimal("2")),),
        asks=(DomLevel(price=Decimal("3"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
    )

    await subscriber.callbacks["ES"](update)

    assert cache.updates == [update]
    assert aggregator.snapshots == cache.snapshots
    assert tuner.snapshots == cache.snapshots
    assert tracker.snapshots == cache.snapshots
    assert tuner.called_async is True


def test_dom_service_invokes_registered_listeners() -> None:
    asyncio.run(_run_listener_invocation())


async def _run_listener_invocation() -> None:
    subscriber = FakeSubscriber()
    cache = FakeCache()
    service = DomService(depth_subscriber=subscriber, cache=cache)

    captured: list[DomSnapshot] = []

    def listener(snapshot: DomSnapshot) -> None:
        captured.append(snapshot)

    service.register_listener(listener)

    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="ES"))

    update = DomDepthUpdate(
        symbol="ES",
        bids=(DomLevel(price=Decimal("1"), size=Decimal("2")),),
        asks=(DomLevel(price=Decimal("2"), size=Decimal("4")),),
        received_at=datetime.now(timezone.utc),
    )

    await subscriber.callbacks["ES"](update)

    assert len(captured) == 1
    assert captured[0].symbol == "ES"


def test_stop_symbol_unsubscribes() -> None:
    asyncio.run(_run_stop_symbol_unsubscribes())


async def _run_stop_symbol_unsubscribes() -> None:
    subscriber = FakeSubscriber()
    cache = FakeCache()
    service = DomService(depth_subscriber=subscriber, cache=cache)

    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="CL"))
    await service.stop_symbol("CL")

    assert subscriber.unsubscribed == ["CL"]
    assert service.active_symbols() == ()


def test_stop_flushes_cache_and_unsubscribes_all(monkeypatch) -> None:
    asyncio.run(_run_stop_flushes_cache(monkeypatch))


async def _run_stop_flushes_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    subscriber = FakeSubscriber()
    cache = FakeCache()
    flush_called = asyncio.Event()

    async def flush() -> None:
        flush_called.set()

    cache.flush = flush  # type: ignore[assignment]

    service = DomService(depth_subscriber=subscriber, cache=cache)
    await service.start()
    await service.start_symbol(DomSymbolConfig(symbol="NQ"))

    await service.stop()

    assert subscriber.unsubscribed == ["NQ"]
    assert flush_called.is_set()
    assert service.is_running() is False

