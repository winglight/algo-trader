from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.strategies.brr_strategy import BRRStrategy


def _candle_payload(interval: str) -> dict[str, object]:
    start = datetime(2026, 3, 6, 10, 0, tzinfo=timezone.utc)
    end = start + timedelta(minutes=15)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "open": 100.0,
        "high": 101.0,
        "low": 99.5,
        "close": 100.8,
        "volume": 10.0,
        "interval": interval,
    }


def test_brr_initializes_history_for_entry_and_trend_intervals() -> None:
    strategy = BRRStrategy(name="Brr", symbol="M2K", entry_timeframe="1m")
    assert "1m" in strategy._history
    assert "15m" in strategy._history


@pytest.mark.asyncio
async def test_brr_accepts_trend_interval_candle_without_keyerror() -> None:
    strategy = BRRStrategy(name="Brr", symbol="M2K", entry_timeframe="1m")
    await strategy.on_candle(_candle_payload("15m"))
    assert len(strategy._history["15m"]) >= 1
