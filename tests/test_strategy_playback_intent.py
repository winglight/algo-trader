from __future__ import annotations

import asyncio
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


@dataclass
class _NoOrderPlaybackStrategy(BaseStrategy):
    symbol: str = "MES"

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        return None

    async def generate_orders(self) -> Sequence[Mapping[str, Any]]:
        return []


@dataclass
class _ObservedBarStrategy(BaseStrategy):
    symbol: str = "MES"
    received_events: list[Mapping[str, Any]] = field(default_factory=list, init=False, repr=False)

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        self.received_events.append(dict(event))

    async def generate_orders(self) -> Sequence[Mapping[str, Any]]:
        return []


class _SpyGuardrails:
    def __init__(self) -> None:
        self.calls = 0
        self.last_orders: list[Mapping[str, Any]] | None = None

    def filter_orders(
        self,
        strategy: BaseStrategy,
        event: Mapping[str, Any],
        orders: Sequence[Mapping[str, Any]],
    ) -> list[Mapping[str, Any]]:
        self.calls += 1
        self.last_orders = list(orders)
        return list(orders)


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


@pytest.mark.asyncio
async def test_runner_invokes_guardrails_even_when_strategy_generates_no_orders() -> None:
    manager = StrategyManager()
    strategy = _NoOrderPlaybackStrategy(name="playback-dom-no-orders")
    manager.register(strategy)
    guardrails = _SpyGuardrails()
    runner = StrategyRunner(manager, guardrails=guardrails)
    await runner.start_strategy("playback-dom-no-orders")
    await runner.dispatch_market_event(
        "playback-dom-no-orders",
        {
            "type": "bar",
            "symbol": "MES",
            "timestamp": "2026-02-15T15:00:00+00:00",
            "close": 100.0,
        },
    )
    await asyncio.sleep(0.05)
    await runner.stop_strategy("playback-dom-no-orders")

    assert guardrails.calls == 1
    assert guardrails.last_orders == []


@pytest.mark.asyncio
async def test_runner_matches_nested_bar_payloads() -> None:
    manager = StrategyManager()
    strategy = _ObservedBarStrategy(name="playback-nested-bar")
    manager.register(strategy)
    runner = StrategyRunner(manager)

    await runner.start_strategy("playback-nested-bar")
    await runner.dispatch_market_event(
        "playback-nested-bar",
        {
            "bar": {
                "symbol": "MES",
                "interval": "1m",
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
            },
            "timestamp": "2026-02-15T15:00:00+00:00",
        },
    )
    await asyncio.sleep(0.05)
    await runner.stop_strategy("playback-nested-bar")

    assert len(strategy.received_events) == 1
