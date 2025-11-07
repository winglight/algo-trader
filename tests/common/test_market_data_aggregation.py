from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.common.market_data import aggregate_bars, normalize_interval_token


def _minute_bar(
    timestamp: datetime,
    *,
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: float,
) -> dict[str, object]:
    return {
        "timestamp": timestamp.isoformat(),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "is_closed": True,
    }


def test_aggregate_bars_promotes_minute_feed() -> None:
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    minute_bars = [
        _minute_bar(
            base + timedelta(minutes=index),
            open_=100.0 + index * 0.1,
            high=100.5 + index * 0.1,
            low=99.5 + index * 0.1,
            close=100.2 + index * 0.1,
            volume=1.0 + index,
        )
        for index in range(7)
    ]

    result = aggregate_bars(minute_bars, "5m", symbol="ES", interval_label="5m")
    assert len(result.closed) == 1
    closed = result.closed[0]
    assert closed["start"] == base
    assert closed["end"] == base + timedelta(minutes=5)
    assert closed["sample_count"] == 5
    assert closed["expected_samples"] == 5
    assert closed["is_partial"] is False
    assert closed["volume"] == sum(1.0 + index for index in range(5))

    partial = result.partial
    assert partial is not None
    assert partial["start"] == base + timedelta(minutes=5)
    assert partial["sample_count"] == 2
    assert partial["expected_samples"] == 5
    assert partial["is_partial"] is True

    flushed = aggregate_bars(
        [],
        "5m",
        symbol="ES",
        interval_label="5m",
        previous_state=partial,
        close_partial=True,
    )
    assert len(flushed.closed) == 1
    forced = flushed.closed[0]
    assert forced["start"] == partial["start"]
    assert forced["is_partial"] is True
    assert flushed.partial is None


def test_normalize_interval_token_accepts_aliases() -> None:
    assert normalize_interval_token("bar_5m") == "5m"
    assert normalize_interval_token("1 Hour") == "1h"
    assert normalize_interval_token("30 minutes") == "30m"
