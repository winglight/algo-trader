from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scripts.run.simulate_strategies import _calculate_atr


def test_simulate_runner_atr_ignores_cross_session_market_gap() -> None:
    start = datetime(2026, 6, 12, 14, 0, tzinfo=UTC)
    candles: list[dict[str, object]] = []
    for index in range(13):
        timestamp = start + timedelta(minutes=5 * index)
        candles.append(
            {
                "start": timestamp,
                "high": 105.0,
                "low": 95.0,
                "close": 100.0,
            }
        )
    gap_timestamp = start + timedelta(days=3)
    candles.append(
        {
            "start": gap_timestamp,
            "high": 205.0,
            "low": 195.0,
            "close": 200.0,
        }
    )

    atrs = _calculate_atr(candles, period=14)

    assert atrs[gap_timestamp] == pytest.approx(10.0)
