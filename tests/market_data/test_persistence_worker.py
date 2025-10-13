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
        bars_subdirectory="bars",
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
        timeframe="1 min",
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

    await asyncio.sleep(0)
    await worker.shutdown()

    bars_dir = tmp_path / "bars" / "symbol=ES" / "timeframe=1_min" / "date=2024-05-21"
    dom_dir = tmp_path / "dom" / "symbol=ES" / "date=2024-05-21"

    bar_files = list(bars_dir.glob("*.parquet"))
    dom_files = list(dom_dir.glob("*.parquet"))

    assert bar_files, "Bar parquet file was not created"
    assert dom_files, "DOM parquet file was not created"

    bar_table = parquet.read_table(bar_files[0])
    dom_table = parquet.read_table(dom_files[0])

    assert bar_table.num_rows == 1
    bar_row = bar_table.to_pylist()[0]
    assert bar_row["open"] == pytest.approx(4200.0)
    assert bar_row["timeframe"] == "1 min"

    assert dom_table.num_rows == 1
    dom_row = dom_table.to_pylist()[0]
    assert dom_row["depth"] == 1
    assert dom_row["mid_price"] == pytest.approx(4200.25)
    assert "MM1" in dom_row["bids"]
