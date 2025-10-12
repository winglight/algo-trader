from __future__ import annotations

import asyncio

import pytest

from src.orders.models import OrderSide
from src.risk.strategy_manager import (
    StrategyOrderRequest,
    StrategyRiskConfig,
    StrategyRiskDecision,
    StrategyRiskManager,
)


class StubStopHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def trigger_stop(self, strategy_id: str, symbol: str, reason: str) -> None:
        self.calls.append((strategy_id, symbol, reason))


def _build_request(**kwargs) -> StrategyOrderRequest:
    defaults: dict[str, object] = {
        "symbol": "ES",
        "side": OrderSide.BUY,
        "quantity": 1.0,
        "current_position": 0.0,
        "realized_pnl": 0.0,
        "unrealized_pnl": 0.0,
    }
    defaults.update(kwargs)
    return StrategyOrderRequest(**defaults)  # type: ignore[arg-type]


def test_rejects_orders_exceeding_position_limit() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(StrategyRiskConfig(strategy_id="alpha", max_position=2.0))

    decision = manager.assess_order(
        "alpha",
        _build_request(quantity=3.0),
    )

    assert isinstance(decision, StrategyRiskDecision)
    assert not decision.permitted
    assert any(violation.code == "max_position" for violation in decision.violations)


def test_blocks_add_on_orders_when_disabled() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id="beta", max_position=5.0, allow_add_ons=False)
    )

    decision = manager.assess_order(
        "beta",
        _build_request(current_position=1.5, quantity=0.5, side=OrderSide.BUY),
    )

    assert not decision.permitted
    assert any(violation.code == "add_on_blocked" for violation in decision.violations)


def test_enforces_daily_loss_limit() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id="gamma", max_daily_loss=100.0)
    )

    decision = manager.assess_order(
        "gamma",
        _build_request(realized_pnl=-60.0, unrealized_pnl=-50.0),
    )

    assert not decision.permitted
    assert any(violation.code == "max_daily_loss" for violation in decision.violations)


def test_schedules_stop_when_position_open() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id="delta", stop_timeout=0.05, allow_add_ons=True)
        )

        await manager.record_execution("delta", symbol="ES", net_position=1.0)
        await asyncio.sleep(0.08)

        assert handler.calls == [("delta", "ES", "scheduled_stop_timeout")]

    asyncio.run(_run())


def test_cancel_scheduled_stop_when_flat() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id="epsilon", stop_timeout=0.05)
        )

        await manager.record_execution("epsilon", symbol="ES", net_position=1.0)
        await manager.record_execution("epsilon", symbol="ES", net_position=0.0)
        await asyncio.sleep(0.08)

        assert handler.calls == []

    asyncio.run(_run())

