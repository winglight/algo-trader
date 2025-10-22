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
from src.strategy.types import StrategyIdentifier


class StubStopHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[StrategyIdentifier, str, str]] = []

    async def trigger_stop(
        self, strategy_id: StrategyIdentifier, symbol: str, reason: str
    ) -> None:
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
    manager.register_strategy(StrategyRiskConfig(strategy_id=101, max_position=2.0))

    decision = manager.assess_order(
        101,
        _build_request(quantity=3.0),
    )

    assert isinstance(decision, StrategyRiskDecision)
    assert not decision.permitted
    assert any(violation.code == "max_position" for violation in decision.violations)


def test_blocks_add_on_orders_when_disabled() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=202, max_position=5.0, allow_add_ons=False)
    )

    decision = manager.assess_order(
        202,
        _build_request(current_position=1.5, quantity=0.5, side=OrderSide.BUY),
    )

    assert not decision.permitted
    assert any(violation.code == "add_on_blocked" for violation in decision.violations)


def test_enforces_daily_loss_limit() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=303, max_daily_loss=100.0)
    )

    decision = manager.assess_order(
        303,
        _build_request(realized_pnl=-60.0, unrealized_pnl=-50.0),
    )

    assert not decision.permitted
    assert any(violation.code == "max_daily_loss" for violation in decision.violations)


def test_allows_position_reduction_after_loss_breach() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=404, max_daily_loss=75.0)
    )

    decision = manager.assess_order(
        404,
        _build_request(
            current_position=5.0,
            side=OrderSide.SELL,
            quantity=2.5,
            realized_pnl=-50.0,
            unrealized_pnl=-40.0,
        ),
    )

    assert decision.permitted
    assert all(violation.code != "max_daily_loss" for violation in decision.violations)


def test_blocks_additional_exposure_after_loss_breach() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=505, max_daily_loss=60.0)
    )

    decision = manager.assess_order(
        505,
        _build_request(
            current_position=-3.0,
            side=OrderSide.SELL,
            quantity=2.0,
            realized_pnl=-35.0,
            unrealized_pnl=-35.0,
        ),
    )

    assert not decision.permitted
    assert any(violation.code == "max_daily_loss" for violation in decision.violations)


def test_schedules_stop_when_position_open() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=606, stop_timeout=0.05, allow_add_ons=True)
        )

        await manager.record_execution(606, symbol="ES", net_position=1.0)
        await asyncio.sleep(0.08)

        assert handler.calls == [(606, "ES", "scheduled_stop_timeout")]

    asyncio.run(_run())


def test_cancel_scheduled_stop_when_flat() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=505, stop_timeout=0.05)
        )

        await manager.record_execution(505, symbol="ES", net_position=1.0)
        await manager.record_execution(505, symbol="ES", net_position=0.0)
        await asyncio.sleep(0.08)

        assert handler.calls == []

    asyncio.run(_run())


def test_triggers_loss_stop_once_until_flat() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=707, max_daily_loss=50.0)
        )

        await manager.record_execution(
            707,
            symbol="ES",
            net_position=2.0,
            realized_pnl=-30.0,
            unrealized_pnl=-25.0,
        )
        assert handler.calls == [(707, "ES", "loss_breach")]

        await manager.record_execution(
            707,
            symbol="ES",
            net_position=2.0,
            realized_pnl=-35.0,
            unrealized_pnl=-30.0,
        )
        assert handler.calls == [(707, "ES", "loss_breach")]

        await manager.record_execution(707, symbol="ES", net_position=0.0)

        await manager.record_execution(
            707,
            symbol="ES",
            net_position=-1.5,
            realized_pnl=-40.0,
            unrealized_pnl=-20.0,
        )
        assert handler.calls == [
            (707, "ES", "loss_breach"),
            (707, "ES", "loss_breach"),
        ]

    asyncio.run(_run())

