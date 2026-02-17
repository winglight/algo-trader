from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from src.risk.strategy_manager import StrategyRiskConfig, StrategyRiskManager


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
