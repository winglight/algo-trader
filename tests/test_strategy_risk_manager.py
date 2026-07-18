from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import dataclass, field

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.risk.strategy_manager import (
    StrategyOrderRequest,
    StrategyRiskConfig,
    StrategyRiskManager,
)


@dataclass
class _DummyStopHandler:
    calls: list[tuple[int, str, str]] = field(default_factory=list)

    async def trigger_stop(self, strategy_id: int, symbol: str, reason: str) -> None:
        self.calls.append((strategy_id, symbol, reason))


@pytest.mark.asyncio
async def test_loss_duration_stop_not_retriggered_when_subsequent_updates_omit_duration() -> None:
    manager = StrategyRiskManager()
    handler = _DummyStopHandler()
    manager.set_stop_handler(handler)
    manager.register_strategy(
        StrategyRiskConfig(
            strategy_id=1,
            max_position=1.0,
            stop_timeout=5.0,
        )
    )

    await manager.record_execution(
        1,
        symbol="M2K",
        net_position=1.0,
        loss_duration=6.0,
    )
    assert handler.calls == [(1, "M2K", "loss_duration_breach")]

    await manager.record_execution(
        1,
        symbol="M2K",
        net_position=1.0,
        loss_duration=None,
    )
    await manager.record_execution(
        1,
        symbol="M2K",
        net_position=1.0,
        loss_duration=6.0,
    )
    assert handler.calls == [(1, "M2K", "loss_duration_breach")]

    await manager.record_execution(
        1,
        symbol="M2K",
        net_position=0.0,
        loss_duration=0.0,
    )
    await manager.record_execution(
        1,
        symbol="M2K",
        net_position=1.0,
        loss_duration=6.0,
    )
    assert handler.calls == [
        (1, "M2K", "loss_duration_breach"),
        (1, "M2K", "loss_duration_breach"),
    ]


def test_assess_order_resets_stale_loss_duration_when_position_is_flat() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(
            strategy_id=1,
            max_trade_quantity=10.0,
            stop_timeout=1800.0,
        )
    )

    state = manager._state[1]
    state.loss_duration = 1800.11
    state.loss_breach_started_at = datetime.now(timezone.utc)
    state.unrealized_pnl = -99.0

    decision = manager.assess_order(
        1,
        StrategyOrderRequest(
            symbol="M2K",
            side=OrderSide.BUY,
            quantity=1.0,
            current_position=0.0,
            loss_duration=None,
            unrealized_pnl=None,
        ),
    )
    assert decision.permitted is True
    assert all(item.code != "loss_duration" for item in decision.violations)

    snapshot = manager.current_state(1)
    assert snapshot is not None
    assert snapshot["loss_duration"] == 0.0
    assert snapshot["loss_breach_started_at"] is None
