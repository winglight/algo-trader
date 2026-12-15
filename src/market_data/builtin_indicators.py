"""Server-side calculations for indicators built into the local trader UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import math
import re
from typing import Any, Iterable, Mapping

from ati_shared_sdk.common.strategy_semantics.indicators import atr_series


_TIMEFRAME_PATTERN = re.compile(r"^(?:bar_)?(?P<count>\d+)(?P<unit>s|m|h|d)$", re.I)


def timeframe_seconds(value: str) -> int:
    """Return the fixed-width bucket size used by chart indicator series."""

    token = str(value or "").strip()
    match = _TIMEFRAME_PATTERN.fullmatch(token)
    if not match:
        return 60
    count = max(1, int(match.group("count")))
    unit = match.group("unit").lower()
    return count * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def ema_points(bars: Iterable[Mapping[str, Any]], length: int = 3) -> list[dict[str, Any]]:
    """Calculate an EMA seeded by the first available close."""

    period = max(1, int(length))
    alpha = 2.0 / (period + 1.0)
    previous: float | None = None
    points: list[dict[str, Any]] = []
    for bar in bars:
        timestamp = _timestamp(bar.get("timestamp"))
        close = _number(bar.get("close"))
        if timestamp is None or close is None:
            continue
        previous = close if previous is None else alpha * close + (1.0 - alpha) * previous
        points.append({"time": int(timestamp.timestamp()), "value": previous})
    return points


def rsi_points(bars: Iterable[Mapping[str, Any]], length: int = 14) -> list[dict[str, Any]]:
    """Calculate Wilder's RSI, returning null values during warm-up."""

    period = max(1, int(length))
    closes: list[tuple[datetime, float]] = []
    for bar in bars:
        timestamp = _timestamp(bar.get("timestamp"))
        close = _number(bar.get("close"))
        if timestamp is not None and close is not None:
            closes.append((timestamp, close))
    if not closes:
        return []

    points = [{"time": int(timestamp.timestamp()), "value": None} for timestamp, _ in closes]
    if len(closes) <= period:
        return points

    gains: list[float] = []
    losses: list[float] = []
    for index in range(1, period + 1):
        delta = closes[index][1] - closes[index - 1][1]
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    average_gain = sum(gains) / period
    average_loss = sum(losses) / period

    def value() -> float:
        if average_loss == 0:
            return 100.0 if average_gain > 0 else 50.0
        relative_strength = average_gain / average_loss
        return 100.0 - (100.0 / (1.0 + relative_strength))

    points[period]["value"] = value()
    for index in range(period + 1, len(closes)):
        delta = closes[index][1] - closes[index - 1][1]
        average_gain = ((average_gain * (period - 1)) + max(delta, 0.0)) / period
        average_loss = ((average_loss * (period - 1)) + max(-delta, 0.0)) / period
        points[index]["value"] = value()
    return points


def atr_points(bars: Iterable[Mapping[str, Any]], length: int = 14) -> list[dict[str, Any]]:
    """Calculate Wilder's ATR on chart bars, including gaps from the previous close."""

    times: list[int] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    for bar in bars:
        timestamp = _timestamp(bar.get("timestamp"))
        high = _number(bar.get("high"))
        low = _number(bar.get("low"))
        close = _number(bar.get("close"))
        if timestamp is None or high is None or low is None or close is None or high < low:
            continue
        times.append(int(timestamp.timestamp()))
        highs.append(high)
        lows.append(low)
        closes.append(close)
    values = atr_series(highs, lows, closes, max(1, int(length)))
    return [{"time": time, "value": value} for time, value in zip(times, values, strict=True)]


@dataclass(slots=True)
class _IndicatorState:
    symbol: str
    timeframe: str
    bars: list[dict[str, Any]] = field(default_factory=list)
    cvd_points: dict[int, float] = field(default_factory=dict)
    revision: int = 0
    updated_at: datetime | None = None


class BuiltInIndicatorEngine:
    """Maintain backend-authoritative EMA(3), RSI(14), ATR(14), and DOM CVD series."""

    def __init__(self, *, max_points: int = 10_000) -> None:
        self._max_points = max(100, int(max_points))
        self._states: dict[tuple[str, str], _IndicatorState] = {}

    @staticmethod
    def _key(symbol: str, timeframe: str) -> tuple[str, str]:
        return str(symbol).strip().upper(), str(timeframe).strip().lower()

    def update_bars(
        self,
        symbol: str,
        timeframe: str,
        bars: Iterable[Mapping[str, Any]],
    ) -> dict[str, Any]:
        key = self._key(symbol, timeframe)
        state = self._states.setdefault(key, _IndicatorState(symbol=key[0], timeframe=key[1]))
        by_time: dict[str, dict[str, Any]] = {}
        for bar in bars:
            timestamp = _timestamp(bar.get("timestamp"))
            close = _number(bar.get("close"))
            if timestamp is None or close is None:
                continue
            record = dict(bar)
            record["timestamp"] = timestamp.isoformat()
            by_time[record["timestamp"]] = record
        state.bars = sorted(by_time.values(), key=lambda item: item["timestamp"])[-self._max_points :]
        state.revision += 1
        state.updated_at = datetime.now(UTC)
        return self.snapshot(symbol, timeframe)

    def update_cvd(self, symbol: str, timestamp: Any, cvd: Any) -> list[dict[str, Any]]:
        observed_at = _timestamp(timestamp)
        value = _number(cvd)
        if observed_at is None or value is None:
            return []
        normalized_symbol = str(symbol).strip().upper()
        snapshots: list[dict[str, Any]] = []
        for (state_symbol, _), state in self._states.items():
            if state_symbol != normalized_symbol:
                continue
            interval = timeframe_seconds(state.timeframe)
            bucket = int(observed_at.timestamp()) // interval * interval
            state.cvd_points[bucket] = value
            if len(state.cvd_points) > self._max_points:
                for old_bucket in sorted(state.cvd_points)[: len(state.cvd_points) - self._max_points]:
                    state.cvd_points.pop(old_bucket, None)
            state.revision += 1
            state.updated_at = datetime.now(UTC)
            snapshots.append(self.snapshot(state.symbol, state.timeframe))
        return snapshots

    def snapshot(self, symbol: str, timeframe: str) -> dict[str, Any]:
        key = self._key(symbol, timeframe)
        state = self._states.setdefault(
            key,
            _IndicatorState(symbol=key[0], timeframe=key[1]),
        )
        ema = ema_points(state.bars, 3)
        rsi = rsi_points(state.bars, 14)
        cvd = [
            {"time": timestamp, "value": value}
            for timestamp, value in sorted(state.cvd_points.items())
        ]
        return {
            "schemaVersion": "market_indicator_series.v1",
            "symbol": state.symbol,
            "timeframe": state.timeframe,
            "revision": state.revision,
            "asOf": (state.updated_at or datetime.now(UTC)).isoformat(),
            "series": [
                {
                    "id": "ema3",
                    "title": "EMA 3",
                    "placement": "overlay",
                    "paneKey": "main",
                    "style": "line",
                    "color": "#2563eb",
                    "points": ema,
                },
                {
                    "id": "rsi14",
                    "title": "RSI 14",
                    "placement": "separate",
                    "paneKey": "rsi",
                    "style": "line",
                    "color": "#7c3aed",
                    "points": rsi,
                    "horizontalLines": [
                        {"price": 30, "title": "30", "color": "#94a3b8"},
                        {"price": 50, "title": "50", "color": "#cbd5e1"},
                        {"price": 70, "title": "70", "color": "#94a3b8"},
                    ],
                },
                {
                    "id": "cvd",
                    "title": "CVD (DOM)",
                    "placement": "separate",
                    "paneKey": "cvd",
                    "style": "line",
                    "color": "#0891b2",
                    "method": "dom_ofi_cumulative",
                    "resetPolicy": "cme_trading_session",
                    "points": cvd,
                },
                {
                    "id": "atr14",
                    "title": "ATR 14",
                    "placement": "separate",
                    "paneKey": "atr",
                    "style": "line",
                    "color": "#d97706",
                    "points": atr_points(state.bars),
                },
            ],
        }


BUILTIN_INDICATOR_CATALOG = {
    "schemaVersion": "market_indicator_catalog.v1",
    "items": [
        {"id": "ema3", "title": "EMA 3", "placement": "overlay", "source": "bar"},
        {"id": "rsi14", "title": "RSI 14", "placement": "separate", "source": "bar"},
        {"id": "cvd", "title": "CVD (DOM)", "placement": "separate", "source": "dom"},
        {"id": "atr14", "title": "ATR 14", "placement": "separate", "source": "bar"},
    ],
}


__all__ = [
    "BUILTIN_INDICATOR_CATALOG",
    "BuiltInIndicatorEngine",
    "atr_points",
    "ema_points",
    "rsi_points",
    "timeframe_seconds",
]
