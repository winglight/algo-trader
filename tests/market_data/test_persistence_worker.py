import asyncio
from datetime import datetime, timezone

import pytest

pyarrow = pytest.importorskip("pyarrow")  # noqa: F401  - ensure dependency is available
parquet = pytest.importorskip("pyarrow.parquet")  # noqa: F401

from src.market_data import (
    MarketDataPersistenceSettings,
    MarketDataSubscription,
    ParquetPersistenceWorker,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_parquet_persistence_worker_writes_batches(tmp_path) -> None:
    settings = MarketDataPersistenceSettings(
        enabled=True,
        base_path=str(tmp_path),
        dom_subdirectory="dom",
        flush_interval_seconds=0.1,
        max_batch_size=10,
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
        enable_bars=True,
    )

    bar_timestamp = datetime(2024, 5, 21, 12, 0, tzinfo=timezone.utc)
    await worker.enqueue_bars(
        subscription,
        [
            {
                "timestamp": bar_timestamp.isoformat(),
                "open": 4200.0,
                "high": 4201.0,
                "low": 4199.5,
                "close": 4200.5,
                "volume": 1000,
                "wap": 4200.2,
                "count": 15,
            }
        ],
        timeframe="bar_1s",
    )

    dom_timestamp = datetime(2024, 5, 21, 12, 0, 5, tzinfo=timezone.utc)
    await worker.enqueue_dom(
        subscription,
        {
            "subscription_id": subscription.subscription_id,
            "symbol": subscription.symbol,
            "exchange": subscription.exchange,
            "currency": subscription.currency,
            "timestamp": dom_timestamp.isoformat(),
            "depth": 1,
            "bids": [{"price": 4200.0, "size": 2.0, "market_maker": "MM1", "position": 0}],
            "asks": [{"price": 4200.5, "size": 1.5, "market_maker": "MM2", "position": 0}],
            "best_bid": {"price": 4200.0, "size": 2.0},
            "best_ask": {"price": 4200.5, "size": 1.5},
            "mid_price": 4200.25,
            "spread": 0.5,
            "total_bid_size": 2.0,
            "total_ask_size": 1.5,
            "metadata": {"source": "test"},
            "exchanges": [{"exchange": "CME"}],
        },
    )

    metrics_timestamp = datetime(2024, 5, 21, 12, 0, 6, tzinfo=timezone.utc)
    await worker.enqueue_dom_metrics(
        subscription,
        {
            "timestamp": metrics_timestamp.isoformat(),
            "mid_price": 4200.35,
            "spread": 0.5,
            "total_bid_size": 3.5,
            "total_ask_size": 1.5,
            "obi": 0.7,
            "ofi": 1.2,
            "cvd": 1.2,
            "imbalance_ratio": 0.4,
            "stacking_intensity_buy": 1.0,
            "stacking_intensity_sell": 0.0,
            "pulling_intensity_buy": 0.0,
            "pulling_intensity_sell": 0.2,
            "wall_strength_buy": 2.5,
            "wall_strength_sell": 1.5,
            "fake_breakout_prob": 0.3,
            "delta_mid_price": 0.1,
            "delta_spread": 0.0,
        },
    )

    await asyncio.sleep(0)
    await worker.shutdown()

    bars_root = tmp_path / "bar_1s"
    dom_root = tmp_path / "dom"
    dom_metrics_root = tmp_path / "dom_metrics"

    expected_bar_partition = bars_root / subscription.symbol / bar_timestamp.strftime(
        "%Y/%m/%d"
    )
    expected_dom_partition = dom_root / subscription.symbol / dom_timestamp.strftime(
        "%Y/%m/%d"
    )
    expected_metrics_partition = (
        dom_metrics_root / subscription.symbol / metrics_timestamp.strftime("%Y/%m/%d")
    )

    assert expected_bar_partition.is_dir(), "Bar partition directory was not created"
    assert expected_dom_partition.is_dir(), "DOM partition directory was not created"
    assert expected_metrics_partition.is_dir(), "DOM metrics partition directory was not created"

    bar_files = list(expected_bar_partition.rglob("*.parquet"))
    dom_files = list(expected_dom_partition.rglob("*.parquet"))
    dom_metrics_files = list(expected_metrics_partition.rglob("*.parquet"))

    assert bar_files, "Bar parquet file was not created"
    assert dom_files, "DOM parquet file was not created"
    assert dom_metrics_files, "DOM metrics parquet file was not created"

    bar_table = parquet.read_table(bar_files[0])
    dom_table = parquet.read_table(dom_files[0])
    dom_metrics_table = parquet.read_table(dom_metrics_files[0])

    assert bar_table.num_rows == 1
    bar_row = bar_table.to_pylist()[0]
    assert bar_row["open"] == pytest.approx(4200.0)
    assert bar_row["timeframe"] == "bar_1s"

    assert dom_table.num_rows == 1
    dom_row = dom_table.to_pylist()[0]
    assert dom_row["depth"] == 1
    assert dom_row["mid_price"] == pytest.approx(4200.25)
    assert "MM1" in dom_row["bids"]

    assert dom_metrics_table.num_rows == 1
    metrics_row = dom_metrics_table.to_pylist()[0]
    assert metrics_row["obi"] == pytest.approx(0.7)
    assert metrics_row["ofi"] == pytest.approx(1.2)
    assert metrics_row["fake_breakout_prob"] == pytest.approx(0.3)
