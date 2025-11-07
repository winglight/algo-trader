"""Shared candle aggregation helpers for market data pipelines."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Mapping, MutableMapping, Sequence

__all__ = [
    "ensure_utc_datetime",
    "floor_timestamp",
    "start_bucket",
    "merge_partial_bucket",
    "finalise_bucket",
    "accumulate_ohlcv",
    "aggregate_records",
]


def ensure_utc_datetime(value: datetime | None) -> datetime | None:
    """Return *value* normalised to UTC preserving ``None`` values."""

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def floor_timestamp(value: datetime, interval: timedelta | int | float) -> datetime:
    """Floor *value* to the nearest ``interval`` aligned bucket."""

    seconds = _interval_to_seconds(interval)
    if seconds <= 0:
        raise ValueError("interval must be greater than zero seconds")
    moment = ensure_utc_datetime(value)
    assert moment is not None  # help mypy
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    total_seconds = int((moment - epoch).total_seconds())
    bucket = total_seconds - (total_seconds % seconds)
    return epoch + timedelta(seconds=bucket)


def start_bucket(
    *,
    start: datetime,
    interval: timedelta,
    open_price: float,
    high_price: float,
    low_price: float,
    close_price: float,
    volume: float,
    symbol: str | None = None,
    interval_label: str | None = None,
    last_timestamp: datetime | None = None,
    is_closed: bool = False,
) -> MutableMapping[str, Any]:
    """Create a new mutable candle bucket."""

    bucket_start = ensure_utc_datetime(start)
    assert bucket_start is not None
    bucket: MutableMapping[str, Any] = {
        "start": bucket_start,
        "end": bucket_start + interval,
        "open": float(open_price),
        "high": float(high_price),
        "low": float(low_price),
        "close": float(close_price),
        "volume": float(volume),
        "is_closed": bool(is_closed),
        "last_timestamp": ensure_utc_datetime(last_timestamp) or bucket_start,
    }
    if symbol is not None:
        bucket["symbol"] = symbol
    if interval_label is not None:
        bucket["interval"] = interval_label
    return bucket


def merge_partial_bucket(
    bucket: MutableMapping[str, Any],
    *,
    high_price: float,
    low_price: float,
    close_price: float,
    volume: float,
    timestamp: datetime | None = None,
) -> MutableMapping[str, Any]:
    """Merge partial OHLCV data into an in-flight bucket."""

    bucket["high"] = max(float(bucket.get("high", high_price)), float(high_price))
    bucket["low"] = min(float(bucket.get("low", low_price)), float(low_price))
    bucket["close"] = float(close_price)
    bucket["volume"] = float(bucket.get("volume", 0.0)) + float(volume)
    if timestamp is not None:
        bucket["last_timestamp"] = ensure_utc_datetime(timestamp)
    return bucket


def finalise_bucket(
    bucket: Mapping[str, Any],
    *,
    interval: timedelta,
    symbol: str | None = None,
    interval_label: str | None = None,
    start: datetime | None = None,
    mark_closed: bool = True,
) -> MutableMapping[str, Any]:
    """Return a closed candle payload derived from *bucket*."""

    bucket_start = ensure_utc_datetime(start) or ensure_utc_datetime(
        bucket.get("start")
    )
    if bucket_start is None:
        raise ValueError("bucket must define a start timestamp")
    closed: MutableMapping[str, Any] = dict(bucket)
    closed["start"] = bucket_start
    closed["end"] = bucket_start + interval
    if symbol is not None:
        closed["symbol"] = symbol
    if interval_label is not None:
        closed["interval"] = interval_label
    if mark_closed:
        closed["is_closed"] = True
    closed.pop("last_timestamp", None)
    return closed


def accumulate_ohlcv(
    records: Sequence[Mapping[str, Any]],
    *,
    open_key: str = "open",
    high_key: str = "high",
    low_key: str = "low",
    close_key: str = "close",
    volume_key: str = "volume",
) -> tuple[float, float, float, float, float]:
    """Return aggregated OHLCV values for an ordered *records* sequence."""

    if not records:
        raise ValueError("records must not be empty")
    open_price = _coerce_optional_float(records[0].get(open_key))
    close_price = _coerce_optional_float(records[-1].get(close_key))
    if open_price is None:
        open_price = close_price if close_price is not None else 0.0
    if close_price is None:
        close_price = open_price
    highs = [
        _coerce_optional_float(record.get(high_key))
        for record in records
        if record is not None
    ]
    lows = [
        _coerce_optional_float(record.get(low_key))
        for record in records
        if record is not None
    ]
    high_price = max(
        [value for value in highs if value is not None] or [open_price, close_price]
    )
    low_price = min(
        [value for value in lows if value is not None] or [open_price, close_price]
    )
    volume = sum(
        _coerce_float(record.get(volume_key), default=0.0) for record in records
    )
    return (
        float(open_price),
        float(high_price),
        float(low_price),
        float(close_price),
        float(volume),
    )


def aggregate_records(
    records: Sequence[Mapping[str, Any]],
    *,
    symbol: str | None,
    interval: timedelta,
    timestamp_getter: Callable[[Mapping[str, Any]], datetime | None],
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[MutableMapping[str, Any]]:
    """Aggregate *records* into closed buckets ordered by start time."""

    interval_seconds = interval.total_seconds()
    if interval_seconds <= 0:
        raise ValueError("interval must be greater than zero seconds")
    start_utc = ensure_utc_datetime(start)
    end_utc = ensure_utc_datetime(end)
    ordered: list[tuple[datetime, Mapping[str, Any]]] = []
    for record in records:
        timestamp = timestamp_getter(record)
        if timestamp is None:
            continue
        moment = ensure_utc_datetime(timestamp)
        if moment is None:
            continue
        if start_utc and moment < start_utc:
            continue
        if end_utc and moment > end_utc:
            continue
        ordered.append((moment, record))
    ordered.sort(key=lambda item: item[0])

    buckets: dict[datetime, MutableMapping[str, Any]] = {}
    for moment, record in ordered:
        bucket_start = floor_timestamp(moment, interval)
        open_price = _coerce_optional_float(record.get("open"))
        close_price = _coerce_optional_float(record.get("close"))
        if open_price is None:
            open_price = close_price if close_price is not None else 0.0
        if close_price is None:
            close_price = open_price
        high_price = _coerce_optional_float(record.get("high"))
        if high_price is None:
            high_price = max(open_price, close_price)
        low_price = _coerce_optional_float(record.get("low"))
        if low_price is None:
            low_price = min(open_price, close_price)
        volume = _coerce_float(record.get("volume"), default=0.0)
        bucket = buckets.get(bucket_start)
        if bucket is None:
            bucket = start_bucket(
                start=bucket_start,
                interval=interval,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=volume,
                symbol=symbol,
                last_timestamp=moment,
            )
            buckets[bucket_start] = bucket
        else:
            merge_partial_bucket(
                bucket,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=volume,
                timestamp=moment,
            )

    return [
        finalise_bucket(bucket, interval=interval, symbol=symbol, start=start_dt)
        for start_dt, bucket in sorted(buckets.items())
    ]


def _interval_to_seconds(interval: timedelta | int | float) -> int:
    if isinstance(interval, timedelta):
        return int(interval.total_seconds())
    return int(interval)


def _coerce_float(value: Any, *, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _coerce_optional_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None
