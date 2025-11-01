"""Historical data loading helpers used by the backtest service."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from src.market_data.query import MarketDataQueryError, MarketDataQueryService

__all__ = ["DataLoader", "DataLoaderError", "MissingDataStrategy"]


class DataLoaderError(RuntimeError):
    """Raised when historical data cannot be loaded."""


class MissingDataStrategy(str, Enum):
    """Strategies used when filling missing bars."""

    FORWARD_FILL = "forward_fill"
    DROP = "drop"
    SYNTHETIC = "synthetic"


class DataSource(str, Enum):
    """Supported historical data sources."""

    SERVICE = "service"
    PARQUET = "parquet"
    AUTO = "auto"


@dataclass(slots=True)
class _Bar:
    """Internal representation of a bar record."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    data: dict[str, object]


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        return _ensure_utc(value)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        token = value.strip()
        if token.endswith("Z"):
            token = token[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(token)
        except ValueError as exc:  # pragma: no cover - defensive
            raise DataLoaderError(f"Invalid timestamp value: {value!r}") from exc
        return _ensure_utc(parsed)
    raise DataLoaderError(f"Unsupported timestamp value: {value!r}")


class DataLoader:
    """Load historical bars and DOM snapshots for backtests."""

    def __init__(
        self,
        query_service: MarketDataQueryService,
        *,
        data_root: str | Path | None = None,
        data_source: str | DataSource = DataSource.SERVICE,
        missing_data: str | MissingDataStrategy = MissingDataStrategy.FORWARD_FILL,
        default_timeframe: str | None = None,
    ) -> None:
        self._query_service = query_service
        self._data_root = Path(data_root or "data/market-data").expanduser().resolve()
        self._data_root.mkdir(parents=True, exist_ok=True)
        self._data_source = DataSource(data_source)
        self._missing_strategy = MissingDataStrategy(missing_data)
        self._default_timeframe = default_timeframe or query_service.default_timeframe

    async def load_klines(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
        timeframe: str | None = None,
    ) -> list[dict[str, object]]:
        """Return OHLCV bars for ``symbol`` within ``start``/``end``."""

        if end <= start:
            raise DataLoaderError("end must be later than start")

        timeframe_value = timeframe or self._default_timeframe
        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)

        raw_records = await self._load_records(
            symbol,
            start=start_utc,
            end=end_utc,
            timeframe=timeframe_value,
            data_kind="bars",
        )
        bars = self._normalise_bars(raw_records)
        delta = self._timeframe_to_delta(timeframe_value)
        filled = self._fill_missing(bars, start_utc, end_utc, delta)
        return [self._serialise_bar(bar) for bar in filled]

    async def load_dom_snapshots(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, object]]:
        """Return DOM snapshots for ``symbol`` within ``start``/``end``."""

        if end <= start:
            raise DataLoaderError("end must be later than start")

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)

        raw_records = await self._load_records(
            symbol,
            start=start_utc,
            end=end_utc,
            timeframe=None,
            data_kind="dom",
        )
        normalised = []
        for record in raw_records:
            payload = dict(record)
            timestamp = payload.get("timestamp")
            if timestamp is None:
                raise DataLoaderError("DOM snapshot is missing a timestamp")
            payload["timestamp"] = _parse_timestamp(timestamp)
            normalised.append(payload)
        normalised.sort(key=lambda item: item["timestamp"])
        return normalised

    async def _load_records(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
        timeframe: str | None,
        data_kind: str,
    ) -> list[dict[str, object]]:
        errors: list[Exception] = []
        sources = self._resolve_sources()
        for source in sources:
            try:
                if source is DataSource.SERVICE:
                    return await self._load_from_service(
                        symbol,
                        start=start,
                        end=end,
                        timeframe=timeframe,
                        data_kind=data_kind,
                    )
                if source is DataSource.PARQUET:
                    return await self._load_from_parquet(
                        symbol,
                        start=start,
                        end=end,
                        timeframe=timeframe,
                        data_kind=data_kind,
                    )
            except Exception as exc:  # noqa: BLE001 - capture for retry
                errors.append(exc)
                continue
        if errors:
            raise DataLoaderError(
                f"Failed to load {data_kind} for {symbol} from any data source",
            ) from errors[-1]
        raise DataLoaderError(f"No data sources configured for {symbol}")

    def _resolve_sources(self) -> Sequence[DataSource]:
        if self._data_source is DataSource.AUTO:
            return (DataSource.SERVICE, DataSource.PARQUET)
        return (self._data_source,)

    async def _load_from_service(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
        timeframe: str | None,
        data_kind: str,
    ) -> list[dict[str, object]]:
        if data_kind == "bars":
            try:
                return await self._query_service.fetch_range(
                    symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                )
            except MarketDataQueryError as exc:
                raise DataLoaderError(str(exc)) from exc
        if data_kind == "dom":
            try:
                return await self._query_service.fetch_range(
                    symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                )
            except MarketDataQueryError as exc:
                raise DataLoaderError(str(exc)) from exc
        raise DataLoaderError(f"Unsupported data kind: {data_kind}")

    async def _load_from_parquet(
        self,
        symbol: str,
        *,
        start: datetime,
        end: datetime,
        timeframe: str | None,
        data_kind: str,
    ) -> list[dict[str, object]]:
        if data_kind not in {"bars", "dom"}:
            raise DataLoaderError(f"Unsupported data kind: {data_kind}")

        candidates = self._parquet_candidates(symbol, timeframe or data_kind)
        if not candidates:
            raise DataLoaderError(
                f"No parquet files available for {symbol} ({data_kind}) under {self._data_root}",
            )

        tasks = [
            asyncio.to_thread(self._read_parquet_file, path, start, end)
            for path in candidates
        ]
        batches = await asyncio.gather(*tasks)
        records: list[dict[str, object]] = []
        for batch in batches:
            records.extend(batch)
        records.sort(key=lambda item: _parse_timestamp(item["timestamp"]))
        return records

    def _parquet_candidates(self, symbol: str, timeframe: str) -> list[Path]:
        timeframe_dir = self._data_root / timeframe
        candidates: list[Path] = []
        direct_file = timeframe_dir / f"{symbol}.parquet"
        if direct_file.exists():
            candidates.append(direct_file)
        symbol_dir = timeframe_dir / symbol
        if symbol_dir.exists():
            candidates.extend(sorted(symbol_dir.glob("*.parquet")))
        return candidates

    def _read_parquet_file(
        self,
        path: Path,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, object]]:
        try:
            import pyarrow.parquet as pq  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise DataLoaderError(
                "pyarrow is required to read parquet files for backtest data",
            ) from exc

        table = pq.read_table(path)
        rows = table.to_pylist()
        records: list[dict[str, object]] = []
        for row in rows:
            payload = dict(row)
            timestamp = payload.get("timestamp")
            if timestamp is None:
                continue
            parsed = _parse_timestamp(timestamp)
            if parsed < start or parsed > end:
                continue
            payload["timestamp"] = parsed
            records.append(payload)
        return records

    def _normalise_bars(self, records: Iterable[Mapping[str, object]]) -> list[_Bar]:
        bars: list[_Bar] = []
        for record in records:
            payload = dict(record)
            timestamp_raw = payload.get("timestamp")
            if timestamp_raw is None:
                raise DataLoaderError("Bar is missing a timestamp")
            timestamp = _parse_timestamp(timestamp_raw)
            try:
                open_price = float(payload.get("open", payload.get("close")))
                high_price = float(payload.get("high", open_price))
                low_price = float(payload.get("low", open_price))
                close_price = float(payload.get("close", open_price))
                volume = float(payload.get("volume", 0.0))
            except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
                raise DataLoaderError(f"Invalid bar payload: {payload!r}") from exc
            bars.append(
                _Bar(
                    timestamp=timestamp,
                    open=open_price,
                    high=high_price,
                    low=low_price,
                    close=close_price,
                    volume=volume,
                    data=payload,
                )
            )
        bars.sort(key=lambda bar: bar.timestamp)
        return bars

    def _timeframe_to_delta(self, timeframe: str) -> timedelta:
        token = timeframe.lower().strip()
        if token.startswith("bar_"):
            suffix = token[4:]
        else:
            suffix = token
        if suffix.endswith("ms"):
            milliseconds = float(suffix[:-2])
            return timedelta(milliseconds=milliseconds)
        if suffix.endswith("s"):
            seconds = float(suffix[:-1])
            return timedelta(seconds=seconds)
        if suffix.endswith("m"):
            minutes = float(suffix[:-1])
            return timedelta(minutes=minutes)
        if suffix.endswith("h"):
            hours = float(suffix[:-1])
            return timedelta(hours=hours)
        raise DataLoaderError(f"Unsupported timeframe: {timeframe}")

    def _fill_missing(
        self,
        bars: Sequence[_Bar],
        start: datetime,
        end: datetime,
        delta: timedelta,
    ) -> list[_Bar]:
        if not bars:
            return []

        expected: list[datetime] = []
        current = start
        while current <= end:
            expected.append(current)
            current += delta

        actual_by_ts = {bar.timestamp: bar for bar in bars}
        actual_timestamps = sorted(actual_by_ts)
        result: list[_Bar] = []
        previous: _Bar | None = None

        for ts in expected:
            bar = actual_by_ts.get(ts)
            if bar is not None:
                result.append(bar)
                previous = bar
                continue
            if self._missing_strategy is MissingDataStrategy.DROP:
                continue
            if self._missing_strategy is MissingDataStrategy.FORWARD_FILL:
                if previous is None:
                    continue
                cloned = _Bar(
                    timestamp=ts,
                    open=previous.open,
                    high=previous.high,
                    low=previous.low,
                    close=previous.close,
                    volume=previous.volume,
                    data=dict(previous.data),
                )
                cloned.data["timestamp"] = ts
                result.append(cloned)
                previous = cloned
                continue
            if self._missing_strategy is MissingDataStrategy.SYNTHETIC:
                synthetic = self._build_synthetic_bar(ts, previous, actual_timestamps, actual_by_ts)
                if synthetic is not None:
                    result.append(synthetic)
                    previous = synthetic
        return result

    def _build_synthetic_bar(
        self,
        timestamp: datetime,
        previous: _Bar | None,
        actual_timestamps: Sequence[datetime],
        actual_by_ts: Mapping[datetime, _Bar],
    ) -> _Bar | None:
        from bisect import bisect_right

        next_bar: _Bar | None = None
        index = bisect_right(actual_timestamps, timestamp)
        if index < len(actual_timestamps):
            next_bar = actual_by_ts[actual_timestamps[index]]

        if previous is None and next_bar is None:
            return None

        base = previous or next_bar
        open_price = previous.close if previous else next_bar.open
        close_price = next_bar.open if next_bar else previous.close
        high_price = max(open_price, close_price)
        low_price = min(open_price, close_price)
        volume = 0.0

        synthetic_data = dict(base.data)
        synthetic_data.update(
            {
                "timestamp": timestamp,
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": volume,
                "synthetic": True,
            }
        )
        return _Bar(
            timestamp=timestamp,
            open=open_price,
            high=high_price,
            low=low_price,
            close=close_price,
            volume=volume,
            data=synthetic_data,
        )

    def _serialise_bar(self, bar: _Bar) -> dict[str, object]:
        payload = dict(bar.data)
        payload.update(
            {
                "timestamp": bar.timestamp,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
            }
        )
        return payload
