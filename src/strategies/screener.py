"""Screener strategy implementation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.strategy.base import BaseStrategy


@dataclass(slots=True)
class ScreenerStrategy(BaseStrategy):
    """Strategy wrapper for IB screener configurations."""

    strategy_type: str = "screener"
    screener_profile: dict[str, Any] | None = None
    screener_schedule: dict[str, Any] | None = None

    def describe(self) -> dict[str, Any]:  # type: ignore[override]
        base = super().describe()
        base["strategy_type"] = self.strategy_type
        if self.screener_profile is not None:
            base["screener_profile"] = dict(self.screener_profile)
        if self.screener_schedule is not None:
            base["screener_schedule"] = dict(self.screener_schedule)
        return base

    def apply_screener_profile(self, profile: Mapping[str, Any] | None) -> None:
        if profile is None:
            self.screener_profile = None
            return
        self.screener_profile = dict(profile)

    def apply_screener_schedule(self, schedule: Mapping[str, Any] | None) -> None:
        if schedule is None:
            self.screener_schedule = None
            return
        self.screener_schedule = dict(schedule)
