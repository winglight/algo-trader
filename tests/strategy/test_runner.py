import asyncio

import pytest

from src.strategy.base import StrategyManager
from src.strategy.registry import StrategyConfigModel, StrategyRegistry
from src.strategy.runner import StrategyRunner
from src.strategy.templates import DomMomentumStrategy


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_strategy_runner_start_stop_and_dispatch():
    manager = StrategyManager()
    registry = StrategyRegistry()
    registry.register(DomMomentumStrategy)

    config = StrategyConfigModel(
        strategy_id="dom", strategy_type="dom_momentum", title="DOM", enabled=True
    )
    strategy = registry.create_instance(config)
    manager.register(strategy)

    received: list[tuple[str, list[dict[str, object]]]] = []

    async def order_handler(strategy, orders):
        received.append((strategy.name, list(orders)))

    runner = StrategyRunner(manager, order_handler=order_handler)

    async def scenario():
        await runner.start_strategy("dom", ignore_schedule=True)
        await runner.dispatch_market_event("dom", {"bid_volume": 400, "ask_volume": 10})
        await asyncio.sleep(0.1)
        await runner.stop_strategy("dom")
        await runner.shutdown()

    asyncio.run(scenario())
    assert received, "expected generated orders"
    assert received[0][0] == "dom"
    assert received[0][1][0]["side"] == "BUY"
