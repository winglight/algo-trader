from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

import pytest

from src.strategy.base import BaseStrategy, StrategyManager
from src.strategy.guardrails import StrategyGuardrails, StrategyGuardrailsConfig
from src.strategy.playback import PlaybackEvent, StrategyPlaybackEngine
from src.strategy.runner import StrategyRunner


@dataclass
class _PlaybackStrategy(BaseStrategy):
    symbol: str = "MES"
    _pending: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        self._pending.append({"symbol": self.symbol, "side": "BUY", "quantity": 1})

    async def generate_orders(self) -> Sequence[Mapping[str, Any]]:
        orders = list(self._pending)
        self._pending.clear()
        return orders


@pytest.mark.asyncio
async def test_playback_replays_intent_and_records_lifecycle() -> None:
    manager = StrategyManager()
    strategy = _PlaybackStrategy(name="playback-dom")
    manager.register(strategy)
    runner = StrategyRunner(
        manager,
        guardrails=StrategyGuardrails(
            StrategyGuardrailsConfig(
                enabled=True,
                entry_enabled=True,
                entry_timezone="UTC",
                allowed_windows=("00:00-23:59",),
            )
        ),
    )
    engine = StrategyPlaybackEngine(manager, runner)
    report = await engine.run(
        "playback-dom",
        [
            PlaybackEvent(payload={"intent": "PAUSE_ENTRY"}, kind="intent"),
            PlaybackEvent(
                payload={
                    "type": "dom",
                    "symbol": "MES",
                    "timestamp": "2026-02-15T15:00:00+00:00",
                    "vol_ticks": 3.0,
                    "data_quality": {"status": "GREEN"},
                },
                kind="market",
            ),
        ],
    )
    assert report.processed_events == 2
    assert len(report.lifecycle_events) == 1
    assert report.lifecycle_events[0]["intent"] == "PAUSE_ENTRY"
    assert report.orders == []
