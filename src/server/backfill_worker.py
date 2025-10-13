"""Background worker that executes queued market data backfill jobs."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Mapping

from src.queue_manager.queue import QueueMessage, TaskQueue
from src.queue_manager.worker import QueueWorker

from .market_data import (
    BackfillJob,
    BackfillJobNotFound,
    BackfillManager,
    MarketDataCatalog,
    MarketDataServiceClient,
    MarketDataServiceError,
    MarketDataServiceUnavailable,
)

LOGGER = logging.getLogger(__name__)

try:  # pragma: no cover - optional dependency at runtime
    from market_data.storage import HistoricalDataProvider
except (ModuleNotFoundError, ImportError):  # pragma: no cover - fallback to local package
    from src.market_data.storage import HistoricalDataProvider  # type: ignore


@dataclass(slots=True)
class BackfillExecutionResult:
    """Metadata returned after a backfill job is processed."""

    file_path: str | None
    record_count: int
    timeframe: str
    source_start: str | None
    source_end: str | None


class MarketDataBackfillWorker:
    """Consume backfill tasks from a queue and persist downloaded bars."""

    def __init__(
        self,
        manager: BackfillManager,
        queue: TaskQueue,
        catalog: MarketDataCatalog,
        *,
        market_data_client: MarketDataServiceClient,
        storage: HistoricalDataProvider | None = None,
        concurrency: int = 1,
    ) -> None:
        self._manager = manager
        self._queue = queue
        self._catalog = catalog
        self._client = market_data_client
        self._storage = storage
        self._worker = QueueWorker(queue, self._handle_message, concurrency=concurrency)
        self._storage_lock = asyncio.Lock()

    async def start(self) -> None:
        """Start consuming backfill jobs."""

        await self._worker.start()

    async def stop(self) -> None:
        """Stop consuming backfill jobs and release in-flight messages."""

        await self._worker.stop()

    async def _ensure_storage(self) -> HistoricalDataProvider:
        if self._storage is None:
            async with self._storage_lock:
                if self._storage is None:
                    try:
                        self._storage = HistoricalDataProvider(self._catalog.base_path)
                    except ImportError as exc:  # pragma: no cover - requires pyarrow
                        raise RuntimeError(
                            "pyarrow is required to persist backfill data; install it before enabling backfill"
                        ) from exc
        return self._storage

    async def _handle_message(self, message: QueueMessage) -> None:
        payload = message.payload
        job_id = str(payload.get("job_id") or message.id)

        try:
            await self._manager.append_log(job_id, "Backfill worker dequeued job")
        except BackfillJobNotFound:
            LOGGER.warning("Backfill job %s no longer exists; acknowledging message", job_id)
            return

        try:
            job = await self._manager.run_backfill_job(job_id, runner=self._execute_job)
        except BackfillJobNotFound:
            LOGGER.warning("Backfill job %s disappeared before execution", job_id)
        except (MarketDataServiceUnavailable, MarketDataServiceError):
            LOGGER.exception("Market data service unavailable while executing job %s", job_id)
            raise
        except Exception:  # pragma: no cover - defensive catch for unexpected errors
            LOGGER.exception("Unhandled error while executing backfill job %s", job_id)
            raise
        else:
            await self._manager.append_log(
                job.id,
                "Backfill worker completed job with status %s" % job.status,
            )

    async def _execute_job(self, job: BackfillJob) -> Mapping[str, Any]:
        await self._manager.append_log(job.id, "Requesting historical bars from market data service")

        response = await self._client.fetch_historical(
            symbol=job.symbol,
            timeframe=job.data_type,
            start=job.start,
            end=job.end,
        )

        bars = response.items
        record_count = len(bars)
        if not bars:
            await self._manager.append_log(job.id, "Downstream service returned no bars")
            return BackfillExecutionResult(
                file_path=None,
                record_count=0,
                timeframe=response.timeframe or job.data_type,
                source_start=response.start.isoformat() if response.start else None,
                source_end=response.end.isoformat() if response.end else None,
            ).__dict__

        storage = await self._ensure_storage()
        payload = [
            {
                "symbol": job.symbol,
                "timestamp": bar.timestamp,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
            }
            for bar in bars
        ]
        file_path = await storage.cache_bars(job.symbol, payload, timeframe=job.data_type)

        await self._manager.append_log(
            job.id,
            f"Persisted {record_count} bars to {file_path}",
        )

        return BackfillExecutionResult(
            file_path=str(file_path),
            record_count=record_count,
            timeframe=job.data_type,
            source_start=response.start.isoformat() if response.start else payload[0]["timestamp"].isoformat(),
            source_end=response.end.isoformat() if response.end else payload[-1]["timestamp"].isoformat(),
        ).__dict__


__all__ = ["MarketDataBackfillWorker", "BackfillExecutionResult"]
