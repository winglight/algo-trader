from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.backtest_service.data import DataLoader, MissingDataStrategy
from src.market_data.query import MarketDataQueryError


class DummyMarketDataService:
    def __init__(
        self,
        *,
        bars: dict[str, list[dict[str, object]]] | None = None,
        dom: dict[str, list[dict[str, object]]] | None = None,
        bar_error: Exception | None = None,
        dom_error: Exception | None = None,
        default_timeframe: str = "bar_1m",
    ) -> None:
        self.default_timeframe = default_timeframe
        self._bars = bars or {}
        self._dom = dom or {}
        self._bar_error = bar_error
        self._dom_error = dom_error
        self.calls: list[tuple[str, str | None]] = []

    async def fetch_range(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, object]]:
        self.calls.append((symbol, timeframe))
        if timeframe is None:
            if self._dom_error is not None:
                raise self._dom_error
            return list(self._dom.get(symbol, []))
        if self._bar_error is not None:
            raise self._bar_error
        return list(self._bars.get(symbol, []))


@pytest.mark.anyio
async def test_forward_fill_missing_bars() -> None:
    service = DummyMarketDataService(
        bars={
            "AAPL": [
                {
                    "timestamp": "2024-01-01T09:30:00+00:00",
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100.5,
                    "volume": 10,
                },
                {
                    "timestamp": "2024-01-01T09:32:00+00:00",
                    "open": 101,
                    "high": 102,
                    "low": 100,
                    "close": 101.5,
                    "volume": 12,
                },
            ]
        }
    )
    loader = DataLoader(
        service,
        data_source="service",
        missing_data=MissingDataStrategy.FORWARD_FILL,
    )
    start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
    end = datetime(2024, 1, 1, 9, 32, tzinfo=timezone.utc)

    bars = await loader.load_klines("AAPL", start=start, end=end, timeframe="bar_1m")

    assert len(bars) == 3
    assert bars[1]["timestamp"] == start + timedelta(minutes=1)
    assert bars[1]["close"] == pytest.approx(100.5)
    assert bars[2]["timestamp"] == end


@pytest.mark.anyio
async def test_drop_missing_bars() -> None:
    service = DummyMarketDataService(
        bars={
            "AAPL": [
                {
                    "timestamp": "2024-01-01T09:30:00+00:00",
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100,
                    "volume": 10,
                },
                {
                    "timestamp": "2024-01-01T09:32:00+00:00",
                    "open": 101,
                    "high": 102,
                    "low": 100,
                    "close": 101,
                    "volume": 12,
                },
            ]
        }
    )
    loader = DataLoader(service, data_source="service", missing_data="drop")

    start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
    end = datetime(2024, 1, 1, 9, 32, tzinfo=timezone.utc)

    bars = await loader.load_klines("AAPL", start=start, end=end, timeframe="bar_1m")

    assert len(bars) == 2
    assert bars[0]["timestamp"] == start
    assert bars[1]["timestamp"] == end


@pytest.mark.anyio
async def test_synthetic_missing_bars() -> None:
    service = DummyMarketDataService(
        bars={
            "AAPL": [
                {
                    "timestamp": "2024-01-01T09:30:00+00:00",
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100,
                    "volume": 10,
                },
                {
                    "timestamp": "2024-01-01T09:32:00+00:00",
                    "open": 102,
                    "high": 103,
                    "low": 101,
                    "close": 102,
                    "volume": 8,
                },
            ]
        }
    )
    loader = DataLoader(service, data_source="service", missing_data="synthetic")
    start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
    end = datetime(2024, 1, 1, 9, 32, tzinfo=timezone.utc)

    bars = await loader.load_klines("AAPL", start=start, end=end, timeframe="bar_1m")

    assert len(bars) == 3
    synthetic = bars[1]
    assert synthetic["timestamp"] == start + timedelta(minutes=1)
    assert synthetic["synthetic"] is True
    assert synthetic["open"] == pytest.approx(100)
    assert synthetic["close"] == pytest.approx(102)


@pytest.mark.anyio
async def test_fallback_to_parquet(tmp_path: Path) -> None:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
    end = datetime(2024, 1, 1, 9, 31, tzinfo=timezone.utc)

    table = pa.Table.from_pylist(
        [
            {
                "timestamp": start.isoformat(),
                "open": 100,
                "high": 101,
                "low": 99,
                "close": 100,
                "volume": 10,
            },
            {
                "timestamp": end.isoformat(),
                "open": 100.5,
                "high": 101.5,
                "low": 99.5,
                "close": 100.5,
                "volume": 12,
            },
        ]
    )
    dataset_dir = tmp_path / "bar_1m"
    dataset_dir.mkdir(parents=True)
    pq.write_table(table, dataset_dir / "AAPL.parquet")

    service = DummyMarketDataService(
        bars={},
        bar_error=MarketDataQueryError("service unavailable"),
    )

    loader = DataLoader(
        service,
        data_root=tmp_path,
        data_source="auto",
        missing_data="drop",
    )

    bars = await loader.load_klines("AAPL", start=start, end=end, timeframe="bar_1m")

    assert len(bars) == 2
    assert bars[0]["timestamp"] == start
    assert bars[1]["timestamp"] == end
    assert service.calls[0] == ("AAPL", "bar_1m")


@pytest.mark.anyio
async def test_load_dom_snapshots_sorted() -> None:
    service = DummyMarketDataService(
        dom={
            "AAPL": [
                {"timestamp": "2024-01-01T09:31:00+00:00", "bids": [], "asks": []},
                {"timestamp": "2024-01-01T09:30:00+00:00", "bids": [], "asks": []},
            ]
        }
    )
    loader = DataLoader(service, data_source="service")
    start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
    end = datetime(2024, 1, 1, 9, 31, tzinfo=timezone.utc)

    snapshots = await loader.load_dom_snapshots("AAPL", start=start, end=end)

    assert [item["timestamp"] for item in snapshots] == [start, end]
