from __future__ import annotations

from datetime import datetime, timedelta, timezone

import anyio
import pytest

pytest.importorskip("pyarrow")

from queue_manager.queue import TaskQueue
from queue_manager.settings import QueueSettings

from server.backfill_worker import MarketDataBackfillWorker
from server.market_data import (
    BackfillManager,
    MarketDataBarPayload,
    MarketDataCatalog,
    MarketDataRangeResponse,
)


class _StubMarketDataClient:
    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> MarketDataRangeResponse:
        bars = [
            MarketDataBarPayload(
                timestamp=start + timedelta(minutes=index),
                open=100.0 + index,
                high=101.0 + index,
                low=99.5 + index,
                close=100.5 + index,
                volume=10.0 + index,
            )
            for index in range(3)
        ]
        return MarketDataRangeResponse(
            symbol=symbol,
            timeframe=timeframe,
            count=len(bars),
            items=bars,
            start=start,
            end=end,
        )


@pytest.mark.anyio()
async def test_backfill_worker_persists_downloaded_bars(tmp_path, anyio_backend) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Backfill worker requires the asyncio backend")
    catalog = MarketDataCatalog(base_path=tmp_path)
    queue = TaskQueue(QueueSettings(name="backfill-test"))
    manager = BackfillManager(queue, catalog=catalog)
    client = _StubMarketDataClient()
    worker = MarketDataBackfillWorker(
        manager,
        queue,
        catalog,
        market_data_client=client,
    )

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = start + timedelta(minutes=2)
    job = await manager.enqueue_backfill(
        symbol="ES",
        data_type="bar_1m",
        start=start,
        end=end,
    )

    await worker.start()
    try:
        with anyio.fail_after(5):
            while True:
                stored_job = await manager.get_job(job.id)
                if stored_job.status == "completed":
                    break
                await anyio.sleep(0.05)
    finally:
        await worker.stop()

    base_dir = tmp_path / "bar_1m"
    preferred_partition = base_dir / "ES" / "2024" / "01" / "01"
    legacy = base_dir / "symbol=ES"
    dataset_dir = preferred_partition if preferred_partition.exists() else legacy
    assert preferred_partition.is_dir(), "Expected partition directory was not created"
    files = list(dataset_dir.rglob("*.parquet"))
    assert files, "backfill worker did not persist parquet output"
    stored_job = await manager.get_job(job.id)
    assert stored_job.metadata["record_count"] == 3
