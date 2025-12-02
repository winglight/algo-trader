import asyncio
import logging
from typing import Any, Mapping

import pytest

from src.strategy.base import BaseStrategy, StrategyError, StrategyManager
from src.strategy.registry import StrategyConfigModel, StrategyRegistry
from src.strategy.runner import StrategyRunner
from src.strategy.templates import DomMomentumStrategy

class _StubPubSub:
    async def listen(self, channel: str):
        async def _generator():
            try:
                while True:
                    await asyncio.sleep(3600)
                    if False:  # pragma: no cover - generator placeholder
                        yield {}
            except asyncio.CancelledError:
                raise
        return _generator()


class _StubDomService:
    def __init__(self) -> None:
        self.running = True
        self.started_symbols: list[Any] = []
        self.stopped_symbols: list[str] = []

    def is_running(self) -> bool:
        return self.running

    async def start(self) -> None:
        self.running = True

    async def start_symbol(self, config) -> None:
        self.started_symbols.append(config)

    async def stop_symbol(self, symbol: str) -> None:
        self.stopped_symbols.append(symbol)


class _RecordingStrategy(BaseStrategy):
    def __init__(self, name: str = "Recorder") -> None:
        super().__init__(name=name)
        self.events: list[Mapping[str, Any]] = []

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        self.events.append(dict(event))
        processed = getattr(self, "event_processed", None)
        if processed is not None:
            processed.set()

    async def generate_orders(self) -> list[Mapping[str, Any]]:
        return []


class _BarStrategy(BaseStrategy):
    required_market_data_streams = ("bar",)

    def __init__(self, name: str, symbol: str, interval: str) -> None:
        super().__init__(name=name)
        self.symbol = symbol
        self.interval = interval
        self.events: list[Mapping[str, Any]] = []
        self.event_processed: asyncio.Event | None = None

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        self.events.append(dict(event))
        if self.event_processed is not None:
            self.event_processed.set()

    async def generate_orders(self) -> list[Mapping[str, Any]]:
        return []


class _DomStrategy(BaseStrategy):
    required_market_data_streams = ("dom",)

    def __init__(self, name: str, symbol: str) -> None:
        super().__init__(name=name)
        self.symbol = symbol
        self.events: list[Mapping[str, Any]] = []
        self.event_processed: asyncio.Event | None = None

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        self.events.append(dict(event))
        if self.event_processed is not None:
            self.event_processed.set()

    async def generate_orders(self) -> list[Mapping[str, Any]]:
        return []


class _KlineStrategy(BaseStrategy):
    required_market_data_streams = ("bar",)
    is_kline_strategy = True

    def __init__(self, name: str, *, symbol: str = "ES", interval=None, timeframe=None):
        super().__init__(name=name)
        self.symbol = symbol
        self.interval = interval
        self.timeframe = timeframe
        self.events: list[Mapping[str, Any]] = []
        self.event_processed: asyncio.Event | None = None

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        self.events.append(dict(event))
        if self.event_processed is not None:
            self.event_processed.set()

    async def generate_orders(self) -> list[Mapping[str, Any]]:
        return []


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_strategy_runner_start_stop_and_dispatch():
    manager = StrategyManager()
    registry = StrategyRegistry()
    registry.register(DomMomentumStrategy)

    config = StrategyConfigModel(
        strategy_type="dom_momentum", title="DOM", enabled=True
    )
    strategy = registry.create_instance(config)
    manager.set_shared_dependencies(pubsub=_StubPubSub(), dom_service=_StubDomService())
    manager.register(strategy)

    received: list[tuple[str, list[dict[str, object]]]] = []

    async def order_handler(strategy, orders):
        received.append((strategy.name, list(orders)))

    runner = StrategyRunner(manager, order_handler=order_handler)
    manager.set_shared_dependencies(event_dispatcher=runner.dispatch_market_event)

    async def scenario():
        await runner.start_strategy("DOM", ignore_schedule=True)
        await runner.dispatch_market_event("DOM", {"bid_volume": 400, "ask_volume": 10})
        await asyncio.sleep(0.1)
        await runner.stop_strategy("DOM")
        await runner.shutdown()

    asyncio.run(scenario())
    assert received, "expected generated orders"
    assert received[0][0] == "DOM"
    assert received[0][1][0]["side"] == "BUY"


def test_dispatch_market_event_without_active_strategy_logs_warning(caplog):
    manager = StrategyManager()
    registry = StrategyRegistry()
    registry.register(DomMomentumStrategy)

    config = StrategyConfigModel(
        strategy_type="dom_momentum", title="DOM", enabled=True
    )
    strategy = registry.create_instance(config)
    manager.set_shared_dependencies(pubsub=_StubPubSub(), dom_service=_StubDomService())
    manager.register(strategy)

    runner = StrategyRunner(manager)

    async def scenario():
        await runner.dispatch_market_event("DOM", {"type": "market_data"})

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())

    assert any(
        "Dropping market event" in message and "market_data" in message
        for message in (record.getMessage() for record in caplog.records)
    ), "expected warning when dispatching without active consumer"


def test_events_queued_during_start_are_processed():
    manager = StrategyManager()
    strategy = _RecordingStrategy()
    manager.register(strategy)

    runner = StrategyRunner(manager)

    async def on_started(started_strategy: BaseStrategy):
        await runner.dispatch_market_event(
            started_strategy.name, {"type": "warmup", "payload": 1}
        )

    runner.add_lifecycle_listener(on_started=on_started)

    async def scenario():
        event_processed = asyncio.Event()
        strategy.event_processed = event_processed
        await runner.start_strategy("Recorder", ignore_schedule=True)
        await asyncio.wait_for(event_processed.wait(), timeout=1)
        await runner.stop_strategy("Recorder")
        await runner.shutdown()

    asyncio.run(scenario())

    assert strategy.events
    assert strategy.events[0]["type"] == "warmup"


@pytest.mark.asyncio
async def test_mixed_strategy_events_are_filtered():
    manager = StrategyManager()
    bar_strategy = _BarStrategy("bar", symbol="ES", interval="1m")
    dom_strategy = _DomStrategy("dom", symbol="NQ")
    manager.register(bar_strategy)
    manager.register(dom_strategy)

    runner = StrategyRunner(manager)

    bar_strategy.event_processed = asyncio.Event()
    dom_strategy.event_processed = asyncio.Event()

    await runner.start_strategy("bar", ignore_schedule=True)
    await runner.start_strategy("dom", ignore_schedule=True)

    await runner.dispatch_market_event(
        "bar",
        {
            "symbol": "ES",
            "interval": "1m",
            "open": 1,
            "high": 2,
            "low": 0,
            "close": 1.5,
        },
    )
    await runner.dispatch_market_event(
        "dom",
        {"type": "dom", "symbol": "NQ", "bid_volume": 10, "ask_volume": 5},
    )
    await runner.dispatch_market_event(
        "bar",
        {
            "symbol": "CL",
            "interval": "5m",
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
        },
    )

    await asyncio.wait_for(bar_strategy.event_processed.wait(), timeout=1)
    await asyncio.wait_for(dom_strategy.event_processed.wait(), timeout=1)

    await runner.shutdown()

    assert len(bar_strategy.events) == 1
    assert bar_strategy.events[0]["symbol"] == "ES"
    assert len(dom_strategy.events) == 1
    assert dom_strategy.events[0]["symbol"] == "NQ"


@pytest.mark.asyncio
async def test_bar_events_missing_interval_are_dropped():
    manager = StrategyManager()
    bar_strategy = _BarStrategy("bar", symbol="ES", interval="5m")
    manager.register(bar_strategy)

    runner = StrategyRunner(manager)

    bar_strategy.event_processed = asyncio.Event()

    await runner.start_strategy("bar", ignore_schedule=True)

    await runner.dispatch_market_event(
        "bar",
        {
            "symbol": "ES",
            "open": 1,
            "high": 2,
            "low": 0,
            "close": 1.5,
        },
    )

    await asyncio.sleep(0.05)

    assert not bar_strategy.event_processed.is_set()
    assert not bar_strategy.events

    bar_strategy.event_processed = asyncio.Event()

    await runner.dispatch_market_event(
        "bar",
        {
            "symbol": "ES",
            "timeframe": "bar_5m",
            "open": 1,
            "high": 2,
            "low": 0,
            "close": 1.5,
        },
    )

    await asyncio.wait_for(bar_strategy.event_processed.wait(), timeout=1)
    await runner.shutdown()

    assert len(bar_strategy.events) == 1
    assert bar_strategy.events[0]["timeframe"] == "bar_5m"


def test_kline_subscription_requires_interval():
    manager = StrategyManager()
    strategy = _KlineStrategy("kline", interval=None, timeframe="bar_5m")
    manager.register(strategy)
    runner = StrategyRunner(manager)

    subscriptions = runner._build_subscriptions(strategy)

    assert subscriptions[0].interval == "5m"


def test_kline_subscription_without_interval_raises():
    manager = StrategyManager()
    strategy = _KlineStrategy("kline_missing")
    manager.register(strategy)
    runner = StrategyRunner(manager)

    with pytest.raises(StrategyError):
        runner._build_subscriptions(strategy)


@pytest.mark.asyncio
async def test_kline_strategy_queues_only_closed_unique_bars():
    manager = StrategyManager()
    strategy = _KlineStrategy("kline", symbol="ES", interval="1m")
    manager.register(strategy)

    runner = StrategyRunner(manager)

    strategy.event_processed = asyncio.Event()
    await runner.start_strategy("kline", ignore_schedule=True)

    await runner.dispatch_market_event(
        "kline",
        {
            "type": "bar",
            "symbol": "ES",
            "interval": "1m",
            "open": 1,
            "high": 2,
            "low": 0.5,
            "close": 1.5,
            "is_closed": False,
            "end": "2024-01-01T00:01:00Z",
        },
    )

    await asyncio.sleep(0.05)
    assert not strategy.events

    strategy.event_processed = asyncio.Event()
    await runner.dispatch_market_event(
        "kline",
        {
            "type": "bar",
            "symbol": "ES",
            "interval": "1m",
            "open": 1,
            "high": 2,
            "low": 0.5,
            "close": 1.6,
            "is_closed": True,
            "end": "2024-01-01T00:01:00Z",
        },
    )

    await asyncio.wait_for(strategy.event_processed.wait(), timeout=1)
    assert len(strategy.events) == 1

    strategy.event_processed = asyncio.Event()
    await runner.dispatch_market_event(
        "kline",
        {
            "type": "bar",
            "symbol": "ES",
            "interval": "1m",
            "open": 1,
            "high": 2,
            "low": 0.5,
            "close": 1.7,
            "closed": True,
            "end": "2024-01-01T00:01:00Z",
        },
    )

    await asyncio.sleep(0.05)
    assert len(strategy.events) == 1

    strategy.event_processed = asyncio.Event()
    await runner.dispatch_market_event(
        "kline",
        {
            "type": "bar",
            "symbol": "ES",
            "interval": "1m",
            "open": 1,
            "high": 2,
            "low": 0.5,
            "close": 1.8,
            "is_closed": True,
            "end": "2024-01-01T00:02:00Z",
        },
    )

    await asyncio.wait_for(strategy.event_processed.wait(), timeout=1)
    assert len(strategy.events) == 2

    await runner.shutdown()
