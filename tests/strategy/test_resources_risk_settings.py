from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

import pytest

from src.risk.strategy_manager import StrategyRiskManager
from src.strategy.base import BaseStrategy
from src.strategy.repository import StrategyRiskSettingsRecord
from src.strategy.resources import StrategyServiceResources


@dataclass(slots=True)
class _StubRiskRepository:
    records: Sequence[StrategyRiskSettingsRecord]

    async def list(self) -> Iterable[StrategyRiskSettingsRecord]:
        return tuple(self.records)


class _RecordingStopHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[object, str, str]] = []

    async def trigger_stop(
        self, strategy_id: object, symbol: str, reason: str
    ) -> None:
        self.calls.append((strategy_id, symbol, reason))


class _InactiveStrategy(BaseStrategy):
    def __init__(self, name: str, identifier: int) -> None:
        super().__init__(name)
        self.identifier = identifier
        self.symbol = "ES"


@pytest.mark.asyncio
async def test_refresh_risk_settings_suspends_inactive_strategies() -> None:
    risk_manager = StrategyRiskManager()
    stop_handler = _RecordingStopHandler()
    risk_manager.set_stop_handler(stop_handler)

    now = datetime.now(timezone.utc)
    record = StrategyRiskSettingsRecord(
        id=1,
        strategy_ref_id=123,
        max_position=1,
        forbid_pyramiding=False,
        loss_threshold=None,
        loss_duration_minutes=1,
        notify_on_breach=True,
        created_at=now,
        updated_at=now,
    )

    resources = StrategyServiceResources(
        risk_manager=risk_manager,
        risk_repository=_StubRiskRepository((record,)),
    )

    strategy = _InactiveStrategy("inactive-strategy", identifier=123)
    resources.manager.register(strategy, auto_start=False)

    await resources.refresh_risk_settings()

    state = risk_manager.current_state(123)
    assert state is not None
    assert state["suspended"] is True

    await risk_manager.record_execution(
        123,
        symbol="ES",
        net_position=1,
        loss_duration=120,
    )
    assert stop_handler.calls == []

    await risk_manager.resume_strategy(123)
    await risk_manager.record_execution(
        123,
        symbol="ES",
        net_position=1,
        loss_duration=120,
    )

    assert stop_handler.calls == [(123, "ES", "loss_duration_breach")]
