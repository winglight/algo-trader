from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from src.market_data import (
    MarketDataPersistenceSettings,
    MarketDataSubscription,
    ParquetPersistenceWorker,
)
from src.optimizer_service.backtest import BacktestDataset
from src.optimizer_service.data_loader import DOMDatasetLoader


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _write_parquet_snapshot(path, rows: list[dict[str, object]]) -> None:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    columns = {key: [row.get(key) for row in rows] for key in rows[0]}
    table = pa.table(columns)
    pq.write_table(table, path)


def test_dom_dataset_loader_reads_mid_prices(tmp_path) -> None:
    timestamps = [
        datetime(2024, 5, 20, 9, 0, 0),
        datetime(2024, 5, 20, 9, 0, 1),
        datetime(2024, 5, 20, 9, 0, 2),
        datetime(2024, 5, 20, 9, 0, 3),
    ]
    rows = [
        {
            "subscription_id": "ES-TEST",
            "symbol": "ES",
            "exchange": "CME",
            "currency": "USD",
            "timestamp": ts,
            "mid_price": 4200.0 + idx,
            "best_bid_price": 4199.5 + idx,
            "best_ask_price": 4200.5 + idx,
            "date": ts.date().isoformat(),
        }
        for idx, ts in enumerate(timestamps)
    ]

    partition = tmp_path / "dom" / "ES" / timestamps[0].strftime("%Y/%m/%d")
    partition.mkdir(parents=True)
    _write_parquet_snapshot(partition / "dom-000.parquet", rows)

    loader = DOMDatasetLoader(base_path=tmp_path, dom_subdirectory="dom", minimum_points=3)
    dataset = loader.load(
        "ES",
        start=timestamps[0],
        end=timestamps[-1],
        frequency="dom-ticks",
    )

    assert isinstance(dataset, BacktestDataset)
    assert dataset.symbol == "ES"
    assert dataset.frequency == "dom-ticks"
    assert len(dataset.prices) == len(timestamps)
    assert dataset.prices[0] == pytest.approx(4200.0)
    assert dataset.timestamps is not None
    assert list(dataset.timestamps) == timestamps
    assert dataset.granularity_minutes == pytest.approx(1.0 / 60.0)


def test_dom_dataset_loader_uses_best_prices_when_mid_missing(tmp_path) -> None:
    timestamps = [
        datetime(2024, 5, 20, 9, 0, 0),
        datetime(2024, 5, 20, 9, 0, 1),
        datetime(2024, 5, 20, 9, 0, 2),
    ]
    rows = [
        {
            "subscription_id": "ES-TEST",
            "symbol": "ES",
            "exchange": "CME",
            "currency": "USD",
            "timestamp": timestamps[0],
            "mid_price": None,
            "best_bid_price": 4199.0,
            "best_ask_price": 4201.0,
            "date": "2024-05-20",
        },
        {
            "subscription_id": "ES-TEST",
            "symbol": "ES",
            "exchange": "CME",
            "currency": "USD",
            "timestamp": timestamps[1],
            "mid_price": None,
            "best_bid_price": 4200.0,
            "best_ask_price": None,
            "date": "2024-05-20",
        },
        {
            "subscription_id": "ES-TEST",
            "symbol": "ES",
            "exchange": "CME",
            "currency": "USD",
            "timestamp": timestamps[2],
            "mid_price": None,
            "best_bid_price": None,
            "best_ask_price": 4202.0,
            "date": "2024-05-20",
        },
    ]

    partition = tmp_path / "dom" / "ES" / timestamps[0].strftime("%Y/%m/%d")
    partition.mkdir(parents=True)
    _write_parquet_snapshot(partition / "dom-001.parquet", rows)

    loader = DOMDatasetLoader(base_path=tmp_path, dom_subdirectory="dom", minimum_points=3)
    dataset = loader.load("ES", frequency="dom")

    assert len(dataset.prices) == 3
    assert dataset.prices[0] == pytest.approx((4199.0 + 4201.0) / 2.0)
    assert dataset.prices[1] == pytest.approx(4200.0)
    assert dataset.prices[2] == pytest.approx(4202.0)
    assert dataset.timestamps is not None
    assert dataset.granularity_minutes == pytest.approx(1.0 / 60.0)


def test_dom_dataset_loader_errors_when_insufficient_data(tmp_path) -> None:
    timestamps = [datetime(2024, 5, 20, 9, 0, 0), datetime(2024, 5, 20, 9, 0, 1)]
    rows = [
        {
            "subscription_id": "ES-TEST",
            "symbol": "ES",
            "exchange": "CME",
            "currency": "USD",
            "timestamp": ts,
            "mid_price": 4200.0,
            "best_bid_price": 4199.5,
            "best_ask_price": 4200.5,
            "date": ts.date().isoformat(),
        }
        for ts in timestamps
    ]

    partition = tmp_path / "dom" / "ES" / timestamps[0].strftime("%Y/%m/%d")
    partition.mkdir(parents=True)
    _write_parquet_snapshot(partition / "dom-002.parquet", rows)

    loader = DOMDatasetLoader(base_path=tmp_path, dom_subdirectory="dom", minimum_points=3)

    with pytest.raises(RuntimeError):
        loader.load("ES")


def test_dom_dataset_loader_ignores_corrupted_files(tmp_path) -> None:
    timestamps = [
        datetime(2024, 5, 20, 9, 0, 0),
        datetime(2024, 5, 20, 9, 0, 1),
        datetime(2024, 5, 20, 9, 0, 2),
    ]
    rows = [
        {
            "subscription_id": "ES-TEST",
            "symbol": "ES",
            "exchange": "CME",
            "currency": "USD",
            "timestamp": ts,
            "mid_price": 4200.0 + idx,
            "best_bid_price": 4199.5 + idx,
            "best_ask_price": 4200.5 + idx,
            "date": ts.date().isoformat(),
        }
        for idx, ts in enumerate(timestamps)
    ]

    partition = tmp_path / "dom" / "ES" / timestamps[0].strftime("%Y/%m/%d")
    partition.mkdir(parents=True)
    _write_parquet_snapshot(partition / "dom-003.parquet", rows)
    (partition / "dom-003.parquet.corrupted").write_bytes(b"not-a-parquet-file")

    loader = DOMDatasetLoader(base_path=tmp_path, dom_subdirectory="dom", minimum_points=3)
    dataset = loader.load("ES")

    assert isinstance(dataset, BacktestDataset)
    assert len(dataset.prices) == len(timestamps)
    assert dataset.timestamps is not None
    assert dataset.granularity_minutes is not None


@pytest.mark.anyio
async def test_dom_loader_reads_persisted_snapshots(tmp_path) -> None:
    pytest.importorskip("pyarrow")
    pytest.importorskip("pyarrow.dataset")

    settings = MarketDataPersistenceSettings(
        enabled=True,
        base_path=str(tmp_path),
        dom_subdirectory="dom",
        flush_interval_seconds=0.01,
        max_batch_size=5,
        max_queue_size=10,
    )

    worker = ParquetPersistenceWorker(settings)
    await worker.start()

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=True,
        enable_bars=False,
    )

    start = datetime(2024, 5, 20, 9, 0, 0)
    for index in range(4):
        snapshot_time = (start + timedelta(seconds=index)).isoformat()
        await worker.enqueue_dom(
            subscription,
            {
                "subscription_id": subscription.subscription_id,
                "symbol": subscription.symbol,
                "exchange": subscription.exchange,
                "currency": subscription.currency,
                "timestamp": snapshot_time,
                "depth": 1,
                "mid_price": 4200.0 + index,
                "spread": 0.25,
                "total_bid_size": 5.0,
                "total_ask_size": 4.0,
                "best_bid": {"price": 4199.75, "size": 2.5},
                "best_ask": {"price": 4200.25, "size": 2.0},
                "bids": [{"price": 4199.75, "size": 2.5}],
                "asks": [{"price": 4200.25, "size": 2.0}],
                "metadata": {"source": "test"},
                "exchanges": [{"exchange": "CME"}],
            },
        )

    await worker.shutdown()

    loader = DOMDatasetLoader(
        base_path=tmp_path, dom_subdirectory="dom", minimum_points=3
    )
    dataset = loader.load(subscription.symbol, frequency="dom")

    assert dataset.symbol == subscription.symbol
    assert dataset.frequency == "dom"
    assert len(dataset.prices) >= 3
    assert dataset.prices[0] == pytest.approx(4200.0)
    assert dataset.timestamps is not None
    assert dataset.granularity_minutes is not None
