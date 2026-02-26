"""Deterministic market replay helpers for backtest snapshots."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from typing import MutableMapping


def _stable_symbol_seed(symbol: str) -> int:
    token = symbol.strip().upper().encode("utf-8")
    digest = hashlib.sha1(token).digest()
    return int.from_bytes(digest[:2], "big")


@dataclass(slots=True)
class ReplayEngine:
    default_price: float = 100.0
    _prices: MutableMapping[str, float] = field(default_factory=dict)
    _ticks: MutableMapping[str, int] = field(default_factory=dict)

    def current_price(self, symbol: str) -> float:
        key = symbol.strip().upper()
        if key not in self._prices:
            self._prices[key] = float(self.default_price)
        return float(self._prices[key])

    def next_price(self, symbol: str) -> float:
        key = symbol.strip().upper()
        current = self.current_price(key)
        tick = self._ticks.get(key, 0) + 1
        self._ticks[key] = tick

        # Small deterministic oscillation to emulate replay progression.
        delta = ((_stable_symbol_seed(key) % 7) - 3) * 0.02
        cycle = (tick % 5) - 2
        next_value = max(0.01, current + delta + cycle * 0.01)
        self._prices[key] = round(next_value, 4)
        return self._prices[key]


__all__ = ["ReplayEngine"]
