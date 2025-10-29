from __future__ import annotations

import logging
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


class _FailingStorage:
    def __init__(self, error: RuntimeError) -> None:
        self._error = error
        self.calls = 0

    async def cache_bars(self, *args, **kwargs):
        self.calls += 1
        raise self._error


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


@pytest.mark.anyio()
async def test_backfill_worker_marks_job_failed_on_runtime_error(tmp_path, anyio_backend) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Backfill worker requires the asyncio backend")

    catalog = MarketDataCatalog(base_path=tmp_path)
    queue = TaskQueue(QueueSettings(name="backfill-failure-test"))
    manager = BackfillManager(queue, catalog=catalog)
    client = _StubMarketDataClient()
    storage_error = RuntimeError("storage misconfigured for test")
    storage = _FailingStorage(storage_error)
    worker = MarketDataBackfillWorker(
        manager,
        queue,
        catalog,
        market_data_client=client,
        storage=storage,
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
                if stored_job.status == "failed":
                    break
                await anyio.sleep(0.05)
    finally:
        await worker.stop()

    stored_job = await manager.get_job(job.id)
    assert stored_job.status == "failed"
    assert stored_job.error == str(storage_error)
    assert any(str(storage_error) in entry for entry in stored_job.logs)
    assert stored_job.logs.count("Backfill worker dequeued job") == 1
    assert stored_job.attempts == 1
    assert storage.calls == 1
    assert queue.size() == 0
    assert queue.inflight() == 0
    assert not queue.dead_letters


@pytest.mark.anyio()
async def test_backfill_worker_emits_info_logs(tmp_path, anyio_backend, caplog) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Backfill worker requires the asyncio backend")

    caplog.set_level(logging.INFO)

    catalog = MarketDataCatalog(base_path=tmp_path)
    queue = TaskQueue(QueueSettings(name="backfill-logging-test"))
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

    def _find_record(text: str) -> logging.LogRecord:
        for record in caplog.records:
            if text in record.getMessage():
                return record
        raise AssertionError(f"Log message containing '{text}' not found")

    record = _find_record("Backfill worker starting job")
    assert record.levelno == logging.INFO
    record = _find_record("Backfill worker finished job")
    assert record.levelno == logging.INFO
    record = _find_record("Starting backfill job")
    assert record.levelno == logging.INFO
    record = _find_record("Issuing historical fetch")
    assert record.levelno == logging.INFO
    record = _find_record("Persisted 3 bars for job")
    assert record.levelno == logging.INFO
