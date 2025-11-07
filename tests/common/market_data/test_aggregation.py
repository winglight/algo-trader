from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.common.market_data import aggregate_records, floor_timestamp


@pytest.fixture
def base_time() -> datetime:
    return datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc)


def _record(
    timestamp: datetime | None,
    *,
    open_: float | None,
    high: float | None,
    low: float | None,
    close: float | None,
    volume: float | str | None,
) -> dict[str, object | None]:
    return {
        "timestamp": timestamp,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def test_aggregate_records_produces_expected_bucket(base_time: datetime) -> None:
    interval = timedelta(minutes=5)
    records = [
        _record(
            base_time + timedelta(minutes=index),
            open_=100.0 + index,
            high=101.0 + index,
            low=99.0 + index,
            close=100.5 + index,
            volume=1.0 + index,
        )
        for index in range(3)
    ]

    buckets = aggregate_records(
        records,
        symbol="ES",
        interval=interval,
        timestamp_getter=lambda record: record["timestamp"],
    )

    assert len(buckets) == 1
    bucket = buckets[0]
    assert bucket["symbol"] == "ES"
    assert bucket["start"] == base_time
    assert bucket["end"] == base_time + interval
    assert bucket["open"] == pytest.approx(100.0)
    assert bucket["close"] == pytest.approx(102.5)
    assert bucket["high"] == pytest.approx(103.0)
    assert bucket["low"] == pytest.approx(99.0)
    assert bucket["volume"] == pytest.approx(sum(1.0 + index for index in range(3)))


def test_aggregate_records_handles_partial_bucket_and_ordering(base_time: datetime) -> None:
    interval = timedelta(minutes=5)
    unordered_records = [
        _record(
            base_time + timedelta(minutes=4),
            open_=103.0,
            high=104.0,
            low=102.5,
            close=103.5,
            volume="2.5",
        ),
        _record(
            base_time,
            open_=100.0,
            high=100.5,
            low=99.5,
            close=100.1,
            volume="1.0",
        ),
        _record(
            base_time + timedelta(minutes=2),
            open_=101.0,
            high=102.0,
            low=100.5,
            close=101.5,
            volume="1.8",
        ),
    ]

    buckets = aggregate_records(
        unordered_records,
        symbol="ES",
        interval=interval,
        timestamp_getter=lambda record: record["timestamp"],
    )

    assert len(buckets) == 1
    bucket = buckets[0]
    # Unordered input should still produce a consistent bucket aligned to 10:00.
    assert bucket["start"] == base_time
    assert bucket["end"] == base_time + interval
    # Partial final bucket still aggregates OHLC values using sorted samples.
    assert bucket["open"] == pytest.approx(100.0)
    assert bucket["close"] == pytest.approx(103.5)
    assert bucket["high"] == pytest.approx(104.0)
    assert bucket["low"] == pytest.approx(99.5)
    assert bucket["volume"] == pytest.approx(1.0 + 1.8 + 2.5)


def test_aggregate_records_normalises_missing_fields(base_time: datetime) -> None:
    interval = timedelta(minutes=5)
    records = [
        _record(
            base_time,
            open_=None,
            high=None,
            low=None,
            close=100.0,
            volume=None,
        ),
        _record(
            base_time + timedelta(minutes=1),
            open_=100.0,
            high=None,
            low=None,
            close=None,
            volume="0.5",
        ),
        _record(
            None,
            open_=105.0,
            high=106.0,
            low=104.0,
            close=105.5,
            volume=10.0,
        ),
    ]

    buckets = aggregate_records(
        records,
        symbol="ES",
        interval=interval,
        timestamp_getter=lambda record: record["timestamp"],
    )

    assert len(buckets) == 1
    bucket = buckets[0]
    assert bucket["open"] == pytest.approx(100.0)
    assert bucket["close"] == pytest.approx(100.0)
    assert bucket["high"] == pytest.approx(100.0)
    assert bucket["low"] == pytest.approx(100.0)
    assert bucket["volume"] == pytest.approx(0.5)


@pytest.mark.parametrize(
    "timestamp, interval, expected",
    [
        (
            datetime(2024, 1, 1, 10, 5, tzinfo=timezone.utc),
            timedelta(minutes=5),
            datetime(2024, 1, 1, 10, 5, tzinfo=timezone.utc),
        ),
        (
            datetime(2024, 1, 1, 10, 5, 30, tzinfo=timezone.utc),
            timedelta(minutes=5),
            datetime(2024, 1, 1, 10, 5, tzinfo=timezone.utc),
        ),
        (
            datetime(2024, 1, 1, 10, 5, 59, tzinfo=timezone.utc),
            60,
            datetime(2024, 1, 1, 10, 5, tzinfo=timezone.utc),
        ),
    ],
)
def test_floor_timestamp_edge_cases(
    timestamp: datetime, interval: timedelta | int, expected: datetime
) -> None:
    assert floor_timestamp(timestamp, interval) == expected

