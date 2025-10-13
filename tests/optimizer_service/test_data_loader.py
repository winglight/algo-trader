from __future__ import annotations

from datetime import datetime

import pytest

from src.optimizer_service.backtest import BacktestDataset
from src.optimizer_service.data_loader import DOMDatasetLoader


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
            "exchange": "GLOBEX",
            "currency": "USD",
            "timestamp": ts,
            "mid_price": 4200.0 + idx,
            "best_bid_price": 4199.5 + idx,
            "best_ask_price": 4200.5 + idx,
            "date": ts.date().isoformat(),
        }
        for idx, ts in enumerate(timestamps)
    ]

    partition = tmp_path / "dom" / "symbol=ES" / "date=2024-05-20"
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
            "exchange": "GLOBEX",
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
            "exchange": "GLOBEX",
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
            "exchange": "GLOBEX",
            "currency": "USD",
            "timestamp": timestamps[2],
            "mid_price": None,
            "best_bid_price": None,
            "best_ask_price": 4202.0,
            "date": "2024-05-20",
        },
    ]

    partition = tmp_path / "dom" / "symbol=ES" / "date=2024-05-20"
    partition.mkdir(parents=True)
    _write_parquet_snapshot(partition / "dom-001.parquet", rows)

    loader = DOMDatasetLoader(base_path=tmp_path, dom_subdirectory="dom", minimum_points=3)
    dataset = loader.load("ES", frequency="dom")

    assert len(dataset.prices) == 3
    assert dataset.prices[0] == pytest.approx((4199.0 + 4201.0) / 2.0)
    assert dataset.prices[1] == pytest.approx(4200.0)
    assert dataset.prices[2] == pytest.approx(4202.0)


def test_dom_dataset_loader_errors_when_insufficient_data(tmp_path) -> None:
    timestamps = [datetime(2024, 5, 20, 9, 0, 0), datetime(2024, 5, 20, 9, 0, 1)]
    rows = [
        {
            "subscription_id": "ES-TEST",
            "symbol": "ES",
            "exchange": "GLOBEX",
            "currency": "USD",
            "timestamp": ts,
            "mid_price": 4200.0,
            "best_bid_price": 4199.5,
            "best_ask_price": 4200.5,
            "date": ts.date().isoformat(),
        }
        for ts in timestamps
    ]

    partition = tmp_path / "dom" / "symbol=ES" / "date=2024-05-20"
    partition.mkdir(parents=True)
    _write_parquet_snapshot(partition / "dom-002.parquet", rows)

    loader = DOMDatasetLoader(base_path=tmp_path, dom_subdirectory="dom", minimum_points=3)

    with pytest.raises(RuntimeError):
        loader.load("ES")
