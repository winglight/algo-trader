"""Utilities for simulated strategy playback and integration testing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from .metrics import StrategyPerformanceService
from .runner import StrategyRunner
from .base import StrategyManager

__all__ = [
    "PlaybackEvent",
    "StrategyPlaybackReport",
    "StrategyPlaybackEngine",
]


@dataclass(slots=True)
class PlaybackEvent:
    """Container describing a market event fed into a strategy."""

    payload: Mapping[str, Any]
    kind: str = "market"


@dataclass(slots=True)
class StrategyPlaybackReport:
    """Outcome of a simulated playback run."""

    strategy_id: str
    processed_events: int
    orders: Sequence[Mapping[str, Any]]
    performance_summary: Mapping[str, Any]
    lifecycle_events: Sequence[Mapping[str, Any]]


class StrategyPlaybackEngine:
    """Drive a strategy instance with prerecorded market data events."""

    def __init__(
        self,
        manager: StrategyManager,
        runner: StrategyRunner,
        *,
        performance_service: StrategyPerformanceService | None = None,
        dispatch_interval: float = 0.0,
        drain_timeout: float = 0.05,
    ) -> None:
        self._manager = manager
        self._runner = runner
        self._performance = performance_service
        self._dispatch_interval = max(0.0, dispatch_interval)
        self._drain_timeout = max(0.0, drain_timeout)

    async def run(
        self,
        strategy_id: str,
        events: Iterable[Mapping[str, Any] | PlaybackEvent],
        *,
        auto_start: bool = True,
        auto_stop: bool = True,
        ignore_schedule: bool = True,
    ) -> StrategyPlaybackReport:
        """Execute a playback session for *strategy_id* using *events*."""

        strategy = self._manager.get(strategy_id)

        orders_collected: list[Mapping[str, Any]] = []
        lifecycle_events: list[Mapping[str, Any]] = []

        async def recorder(strategy, orders: list[Mapping[str, Any]]) -> None:
            orders_collected.extend(orders)

        self._runner.add_order_handler(recorder)

        try:
            if auto_start:
                await self._runner.start_strategy(strategy_id, ignore_schedule=ignore_schedule)

            processed = 0
            for raw in events:
                if isinstance(raw, PlaybackEvent):
                    payload = raw.payload
                    kind = str(raw.kind or "market").strip().lower()
                else:
                    payload = raw
                    kind = str(payload.get("kind") or "market").strip().lower()
                if kind == "intent":
                    intent = str(payload.get("intent") or "").strip().upper()
                    details = self._runner.apply_intent(
                        strategy,
                        intent=intent,
                        payload=payload.get("params")
                        if isinstance(payload.get("params"), Mapping)
                        else payload,
                    )
                    lifecycle_events.append(
                        {
                            "type": "intent",
                            "intent": intent,
                            "details": dict(details),
                        }
                    )
                elif kind == "manual_intervention":
                    self._runner.handle_manual_intervention(payload)
                    lifecycle_events.append(
                        {
                            "type": "manual_intervention",
                            "payload": dict(payload),
                        }
                    )
                else:
                    await self._runner.dispatch_market_event(strategy_id, payload)
                processed += 1
                if self._dispatch_interval:
                    await asyncio.sleep(self._dispatch_interval)
                else:
                    await asyncio.sleep(0)

            if self._drain_timeout:
                await asyncio.sleep(self._drain_timeout)

            if auto_stop:
                await self._runner.stop_strategy(strategy_id)

            summary: Mapping[str, Any] = {}
            is_screener = getattr(strategy, "is_screener", False)
            if self._performance is not None and not is_screener:
                summary = await self._performance.summarize(strategy_id, "all")
            else:
                summary = {
                    "trade_count": len(orders_collected),
                    "win_trades": 0,
                    "loss_trades": 0,
                    "total_pnl": 0.0,
                }

            return StrategyPlaybackReport(
                strategy_id=strategy_id,
                processed_events=processed,
                orders=list(orders_collected),
                performance_summary=summary,
                lifecycle_events=list(lifecycle_events),
            )
        finally:
            self._runner.remove_order_handler(recorder)
