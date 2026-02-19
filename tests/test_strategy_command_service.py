from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

import pytest

from src.strategy.base import BaseStrategy, StrategyManager
from src.strategy.guardrails import StrategyGuardrails, StrategyGuardrailsConfig
from src.strategy.runner import StrategyRunner
from src.strategy_service.strategy_command_service import StrategyCommandService


@dataclass
class _DummyStrategy(BaseStrategy):
    data_feed_mode: ClassVar[str] = "dom"
    symbol: str = "MES"
    position_value: float = 0.0
    reset_reasons: list[str] | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        self.reset_reasons = []
        self._position = float(self.position_value)

    def reset_signals(self, reason: str) -> None:
        assert self.reset_reasons is not None
        self.reset_reasons.append(reason)

    async def current_position(self) -> float:
        return float(self.position_value)


class _FakeOrderExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, object]]]] = []

    async def handle_orders(self, strategy: BaseStrategy, orders: list[dict[str, object]]) -> None:
        self.calls.append((strategy.name, orders))


@pytest.mark.asyncio
async def test_command_service_pause_entry_applies_guardrails_state() -> None:
    manager = StrategyManager()
    strategy = _DummyStrategy(name="dom-cmd")
    manager.register(strategy)
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            allowed_windows=("00:00-23:59",),
            entry_timezone="UTC",
        )
    )
    runner = StrategyRunner(manager, guardrails=guardrails)
    service = StrategyCommandService(
        manager=manager,
        runner=runner,
        order_executor=None,
        publisher=None,
    )
    result = await service.execute(
        strategy=strategy,
        intent="PAUSE_ENTRY",
        params={},
        actor={"type": "user"},
    )
    assert result.applied is True
    assert result.intent == "PAUSE_ENTRY"
    orders = guardrails.filter_orders(
        strategy,
        {"symbol": "MES", "vol_ticks": 10, "timestamp": "2026-02-15T13:00:00+00:00"},
        [{"side": "BUY", "quantity": 1}],
    )
    assert orders == []


@pytest.mark.asyncio
async def test_command_service_flatten_submits_reduce_only_order() -> None:
    manager = StrategyManager()
    strategy = _DummyStrategy(name="dom-cmd", position_value=2.0)
    manager.register(strategy)
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            allowed_windows=("00:00-23:59",),
            entry_timezone="UTC",
        )
    )
    runner = StrategyRunner(manager, guardrails=guardrails)
    order_executor = _FakeOrderExecutor()
    service = StrategyCommandService(
        manager=manager,
        runner=runner,
        order_executor=order_executor,  # type: ignore[arg-type]
        publisher=None,
    )
    result = await service.execute(
        strategy=strategy,
        intent="FLATTEN",
        params={"cooldown_seconds": 60},
        actor={"type": "user"},
    )
    assert result.applied is True
    assert result.details.get("reason") == "flatten_submitted"
    assert len(order_executor.calls) == 1
    _, orders = order_executor.calls[0]
    assert orders[0]["close_position"] is True
    assert orders[0]["reduce_only"] is True
