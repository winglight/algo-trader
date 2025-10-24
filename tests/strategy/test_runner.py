import asyncio
import logging
from typing import Any, Mapping

import pytest

from src.strategy.base import BaseStrategy, StrategyManager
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
