"""Utilities for building backtest datasets from persisted market data."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Sequence

from .backtest import BacktestDataset

try:  # pragma: no cover - optional dependency guard
    import pyarrow as pa  # type: ignore[import-not-found]
    import pyarrow.compute as pc  # type: ignore[import-not-found]
    import pyarrow.dataset as ds  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional dependency
    pa = None  # type: ignore[assignment]
    pc = None  # type: ignore[assignment]
    ds = None  # type: ignore[assignment]

__all__ = ["DOMDatasetLoader"]


def _normalise_base_path(path: Path | str) -> Path:
    base = Path(path)
    if not base.is_absolute():
        base = Path.cwd() / base
    return base


def _ensure_pyarrow_available() -> None:
    if pa is None or pc is None or ds is None:  # pragma: no cover - dependency guard
        raise RuntimeError(
            "pyarrow is required to load DOM datasets but is not installed",
        )


def _coerce_datetime(value: object, *, is_start: bool) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min if is_start else time.max)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid datetime string: {value!r}") from exc
    else:
        raise TypeError(f"unsupported datetime value: {value!r}")

    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=None)


def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, float):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class DOMDatasetLoader:
    """Load aggregated DOM snapshots as :class:`BacktestDataset` instances."""

    base_path: Path = Path("data/market-data")
    dom_subdirectory: str = "dom"
    minimum_points: int = 10

    def __post_init__(self) -> None:
        self.base_path = _normalise_base_path(self.base_path)

    def dataset_root(self) -> Path:
        return self.base_path / self.dom_subdirectory

    def load(
        self,
        symbol: str,
        *,
        start: datetime | date | str | None = None,
        end: datetime | date | str | None = None,
        frequency: str | None = None,
        limit: int | None = None,
    ) -> BacktestDataset:
        """Load DOM snapshots for ``symbol`` into a :class:`BacktestDataset`."""

        _ensure_pyarrow_available()

        if not symbol:
            raise ValueError("symbol must not be empty")

        root = self.dataset_root()
        if not root.exists():
            raise FileNotFoundError(f"DOM dataset root not found: {root}")

        start_dt = _coerce_datetime(start, is_start=True)
        end_dt = _coerce_datetime(end, is_start=False)

        dataset_paths = _collect_parquet_files(root)
        if not dataset_paths:
            raise RuntimeError(f"no DOM snapshots found for symbol {symbol}")

        dataset = ds.dataset(
            dataset_paths,
            format="parquet",
            exclude_invalid_files=True,
        )

        expr = ds.field("symbol") == symbol
        schema_names = set(dataset.schema.names)
        if start_dt is not None:
            expr = expr & (ds.field("timestamp") >= pa.scalar(start_dt, type=pa.timestamp("us")))
            if "date" in schema_names:
                expr = expr & (ds.field("date") >= pa.scalar(start_dt.date().isoformat()))
        if end_dt is not None:
            expr = expr & (ds.field("timestamp") <= pa.scalar(end_dt, type=pa.timestamp("us")))
            if "date" in schema_names:
                expr = expr & (ds.field("date") <= pa.scalar(end_dt.date().isoformat()))

        table = dataset.to_table(filter=expr)
        if table.num_rows == 0:
            raise RuntimeError(f"no DOM snapshots found for symbol {symbol}")

        table = table.combine_chunks()
        sort_indices = pc.sort_indices(table, sort_keys=[("timestamp", "ascending")])
        table = pc.take(table, sort_indices)

        if limit is not None and limit > 0:
            limit = min(limit, table.num_rows)
            table = table.slice(length=limit)

        data = table.to_pydict()
        raw_timestamps = data.get("timestamp") or []
        mid_prices = data.get("mid_price") or []
        best_bid_prices = data.get("best_bid_price") or []
        best_ask_prices = data.get("best_ask_price") or []

        row_count = max(
            len(raw_timestamps), len(mid_prices), len(best_bid_prices), len(best_ask_prices)
        )
        prices: list[float] = []
        aligned_timestamps: list[datetime] = []
        use_timestamps = bool(raw_timestamps)

        for idx in range(row_count):
            price = _coerce_float(mid_prices[idx] if idx < len(mid_prices) else None)
            if price is None or price <= 0:
                bid = _coerce_float(best_bid_prices[idx] if idx < len(best_bid_prices) else None)
                ask = _coerce_float(best_ask_prices[idx] if idx < len(best_ask_prices) else None)
                if bid and ask:
                    price = (bid + ask) / 2.0
                elif bid:
                    price = bid
                elif ask:
                    price = ask
            if price is None or price <= 0:
                continue
            if use_timestamps:
                raw_ts = raw_timestamps[idx] if idx < len(raw_timestamps) else None
                parsed_ts: datetime | None
                if isinstance(raw_ts, datetime):
                    parsed_ts = raw_ts
                elif raw_ts is not None:
                    try:
                        parsed_ts = _coerce_datetime(raw_ts, is_start=True)
                    except (TypeError, ValueError):
                        parsed_ts = None
                else:
                    parsed_ts = None
                if parsed_ts is not None:
                    aligned_timestamps.append(parsed_ts)
                else:
                    use_timestamps = False
                    aligned_timestamps.clear()
            prices.append(float(price))

        timestamps: Sequence[datetime] | None
        granularity_minutes: float | None = None
        if use_timestamps and aligned_timestamps:
            timestamps = tuple(aligned_timestamps)
            if len(aligned_timestamps) > 1:
                deltas = [
                    (current - previous).total_seconds() / 60.0
                    for previous, current in zip(aligned_timestamps, aligned_timestamps[1:])
                    if current > previous
                ]
                if deltas:
                    granularity_minutes = statistics.fmean(deltas)
        else:
            timestamps = None

        if len(prices) < self.minimum_points:
            raise RuntimeError(
                f"insufficient DOM data for {symbol}; expected at least {self.minimum_points} "
                f"points but found {len(prices)}",
            )

        dataset_frequency = frequency or "dom"
        backtest_dataset = BacktestDataset(
            symbol=symbol,
            prices=prices,
            frequency=dataset_frequency,
            timestamps=timestamps,
            granularity_minutes=granularity_minutes,
        )
        backtest_dataset.validate()
        return backtest_dataset


def _collect_parquet_files(root: Path) -> list[str]:
    return sorted(
        str(path)
        for path in root.rglob("*.parquet")
        if path.is_file() and path.suffix.lower() == ".parquet"
    )

