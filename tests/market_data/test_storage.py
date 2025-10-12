from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pyarrow")


@pytest.fixture
def anyio_backend() -> str:
    """Force AnyIO tests in this module to run with asyncio."""

    return "asyncio"

from src.market_data import (
    BackfillScheduler,
    HistoricalBar,
    HistoricalDataProvider,
    LocalDataIndexer,
)


class DummyQueue:
    def __init__(self) -> None:
        self.messages: list[tuple[dict[str, object], str | None]] = []

    async def enqueue(self, payload: dict[str, object], *, message_id: str | None = None) -> None:
        self.messages.append((payload, message_id))


def _generate_bars(start: datetime, count: int) -> list[HistoricalBar]:
    bars: list[HistoricalBar] = []
    for index in range(count):
        timestamp = start + timedelta(seconds=index)
        price = 100 + index
        bars.append(
            HistoricalBar(
                timestamp=timestamp,
                open=price,
                high=price + 0.5,
                low=price - 0.5,
                close=price + 0.2,
                volume=10 + index,
            )
        )
    return bars


@pytest.mark.anyio
async def test_historical_data_provider_cache_and_fetch(tmp_path) -> None:
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)

    start = datetime(2024, 1, 1, tzinfo=UTC)
    bars = _generate_bars(start, 5)

    await provider.cache_bars("ES", bars)

    fetched = await provider.fetch_bars(
        "ES",
        "bar_1s",
        start=start + timedelta(seconds=1),
        end=start + timedelta(seconds=3),
    )

    assert len(fetched) == 3
    assert fetched[0]["open"] == pytest.approx(bars[1].open)
    assert fetched[-1]["close"] == pytest.approx(bars[3].close)


@pytest.mark.anyio
async def test_historical_data_provider_aggregate(tmp_path) -> None:
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)

    start = datetime(2024, 2, 1, tzinfo=UTC)
    bars = _generate_bars(start, 5)
    await provider.cache_bars("ES", bars)

    aggregated = await provider.aggregate_bars(
        "ES",
        timedelta(seconds=2),
        timedelta(seconds=4),
        end=start + timedelta(seconds=4),
    )

    assert len(aggregated) == 3
    assert aggregated[0]["timestamp"] == start
    assert aggregated[0]["open"] == pytest.approx(bars[0].open)
    assert aggregated[1]["high"] == pytest.approx(bars[3].high)
    assert aggregated[-1]["timestamp"] == start + timedelta(seconds=4)


@pytest.mark.anyio
async def test_local_data_indexer_availability(tmp_path) -> None:
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)

    start = datetime(2024, 3, 1, tzinfo=UTC)
    bars = _generate_bars(start, 3)
    await provider.cache_bars("NQ", bars)

    ranges = await indexer.get_ranges("NQ", "bar_1s", refresh=True)
    assert len(ranges) == 1
    assert ranges[0].start == start
    assert ranges[0].end == start + timedelta(seconds=2)

    availability = await indexer.query_availability("NQ", "bar_1s")
    assert availability is not None
    assert availability["file_count"] == 1
    assert availability["symbol"] == "NQ"
    assert availability["start"].startswith("2024-03-01T00:00:00")
    assert availability["status"] == "ready"
    assert availability["data_type"] == "bar_1s"

    missing = await indexer.query_availability("UNKNOWN", "5m")
    assert missing["file_count"] == 0
    assert missing["status"] == "missing"
    assert missing["data_type"] == "bar_5m"
    assert missing["suggested_start"] is not None
    assert missing["suggested_end"] is not None


@pytest.mark.anyio
async def test_backfill_scheduler_detect_and_submit(tmp_path) -> None:
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)

    start = datetime(2024, 4, 1, tzinfo=UTC)
    bars = _generate_bars(start, 3)
    await provider.cache_bars("CL", bars)

    scheduler = BackfillScheduler(indexer)
    missing = await scheduler.detect_missing(
        "CL",
        start,
        start + timedelta(seconds=5),
        "bar_1s",
    )

    assert missing == [(start + timedelta(seconds=2), start + timedelta(seconds=5))]

    queue = DummyQueue()
    scheduler_with_queue = BackfillScheduler(indexer, queue=queue)
    requests = await scheduler_with_queue.submit_backfill(
        "CL",
        "bar_1s",
        missing,
        metadata={"source": "test"},
    )

    assert len(requests) == len(missing)
    assert len(queue.messages) == len(missing)
    payload, message_id = queue.messages[0]
    assert payload["metadata"]["source"] == "test"
    assert payload["job_id"] == message_id


@pytest.mark.anyio
async def test_cache_bars_preserves_schema(tmp_path) -> None:
    provider = HistoricalDataProvider(tmp_path)

    start = datetime(2024, 5, 1, tzinfo=UTC)
    bars = _generate_bars(start, 2)

    await provider.cache_bars("GC", bars)
    # Writing the same payload twice previously triggered a schema mismatch
    # because ``symbol`` became dictionary-encoded.
    await provider.cache_bars("GC", bars)

    fetched = await provider.fetch_bars("GC", "bar_1s")
    assert len(fetched) == len(bars)
    assert fetched[0]["symbol"] == "GC"
