from __future__ import annotations

import pytest

from src.strategy.base import BaseStrategy, StrategyManager
from src.strategy.runner import StrategyRunner


@pytest.mark.asyncio
async def test_start_strategy_dispatches_started_for_already_active_strategy() -> None:
    manager = StrategyManager()
    strategy = BaseStrategy(name="ActiveOnBootstrap", active=True)
    manager.register(strategy)

    runner = StrategyRunner(manager)
    started: list[str] = []
    runner.add_lifecycle_listener(
        on_started=lambda item: started.append(item.name)
    )

    await runner.start_strategy(strategy.name)

    assert started == ["ActiveOnBootstrap"]
    await runner.stop_strategy(strategy.name)


@pytest.mark.asyncio
async def test_start_validator_blocks_strategy_before_runtime_state_changes() -> None:
    manager = StrategyManager()
    strategy = BaseStrategy(name="UnsupportedFuture", active=False)
    manager.register(strategy)
    validated: list[str] = []

    async def reject(item: BaseStrategy) -> None:
        validated.append(item.name)
        raise RuntimeError("active adapter does not support FUT")

    runner = StrategyRunner(manager, start_validator=reject)

    with pytest.raises(RuntimeError, match="does not support FUT"):
        await runner.start_strategy(strategy.name)

    assert validated == [strategy.name]
    assert strategy.active is False
    assert strategy.name not in runner._tasks
    assert not runner.is_strategy_running(strategy.name)
