"""Adaptive volatility scaling utilities for DOM strategies."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from statistics import pstdev
from typing import Deque, Tuple


def _normalise_bounds(bounds: Tuple[float, float]) -> Tuple[float, float]:
    low, high = bounds
    low = float(low)
    high = float(high)
    if high < low:
        low, high = high, low
    low = max(0.0, low)
    high = max(low if high < low else low, high)
    if low == high:
        high = low or 1.0
    return low, high


@dataclass(slots=True)
class AdaptiveThresholdState:
    """Track short-term price volatility and scale thresholds accordingly."""

    window_seconds: float = 30.0
    scale_bounds: Tuple[float, float] = (0.75, 1.5)
    smoothing: float = 0.2
    _differences: Deque[tuple[float, float]] = field(default_factory=deque, init=False, repr=False)
    _last_mid_price: float | None = field(default=None, init=False, repr=False)
    _volatility: float = field(default=0.0, init=False, repr=False)
    _baseline_volatility: float | None = field(default=None, init=False, repr=False)
    _volatility_scale: float = field(default=1.0, init=False, repr=False)

    def __post_init__(self) -> None:
        self.window_seconds = max(1.0, float(self.window_seconds))
        self.scale_bounds = _normalise_bounds(tuple(self.scale_bounds))
        self.smoothing = min(1.0, max(0.0, float(self.smoothing))) or 0.2

    # ------------------------------------------------------------------
    @property
    def volatility(self) -> float:
        """Return the latest realised standard deviation of mid-price changes."""

        return self._volatility

    # ------------------------------------------------------------------
    @property
    def volatility_scale(self) -> float:
        """Return the latest normalised volatility multiplier."""

        return self._volatility_scale

    # ------------------------------------------------------------------
    def configure(
        self,
        *,
        window_seconds: float | None = None,
        scale_bounds: Tuple[float, float] | None = None,
    ) -> None:
        """Update configuration parameters and trim the observation window."""

        if window_seconds is not None:
            self.window_seconds = max(1.0, float(window_seconds))
        if scale_bounds is not None:
            self.scale_bounds = _normalise_bounds(tuple(scale_bounds))
        self._trim()

    # ------------------------------------------------------------------
    def update(self, mid_price: float, timestamp: float) -> float:
        """Ingest a new mid-price observation and return the current scale."""

        mid_price = float(mid_price)
        timestamp = float(timestamp)
        previous = self._last_mid_price
        self._last_mid_price = mid_price
        if previous is not None:
            diff = mid_price - previous
            self._differences.append((timestamp, diff))
            self._trim()
            self._update_volatility()
        return self._volatility_scale

    # ------------------------------------------------------------------
    def scale_threshold(
        self,
        threshold: float,
        *,
        minimum: float | None = None,
        maximum: float | None = None,
    ) -> float:
        """Scale *threshold* using the current volatility multiplier and clamp."""

        value = float(threshold) * self._volatility_scale
        if minimum is not None:
            value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    # ------------------------------------------------------------------
    def _trim(self) -> None:
        cutoff = self._differences[-1][0] - self.window_seconds if self._differences else 0.0
        while self._differences and self._differences[0][0] < cutoff:
            self._differences.popleft()

    # ------------------------------------------------------------------
    def _update_volatility(self) -> None:
        if len(self._differences) < 2:
            return
        values = [diff for _, diff in self._differences]
        std_dev = float(pstdev(values))
        self._volatility = std_dev
        baseline = self._baseline_volatility
        alpha = self.smoothing
        if baseline is None:
            baseline = std_dev or 1.0
        else:
            baseline = (1.0 - alpha) * baseline + alpha * std_dev
            if baseline <= 0.0:
                baseline = std_dev or 1.0
        self._baseline_volatility = baseline
        if baseline <= 0.0:
            scale = 1.0
        else:
            scale = std_dev / baseline if baseline else 1.0
        low, high = self.scale_bounds
        self._volatility_scale = min(high, max(low, scale))
