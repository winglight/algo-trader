"""Background worker that executes queued market data backfill jobs."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, TYPE_CHECKING

from ati_shared_sdk.queue_manager.queue import QueueMessage, TaskQueue
from ati_shared_sdk.queue_manager.worker import QueueWorker

from .market_data import (
    BackfillJobNotFound,
    BackfillManager,
    MarketDataCatalog,
    MarketDataServiceClient,
    MarketDataServiceError,
    MarketDataServiceUnavailable,
)

LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - used for type hints only
    from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider as HistoricalDataProviderType
else:  # pragma: no cover - avoid importing heavy dependency eagerly
    HistoricalDataProviderType = Any

try:  # pragma: no cover - optional dependency at runtime
    from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider as _RuntimeHistoricalDataProvider
except Exception:  # pragma: no cover - fallback or missing dependency
    try:
        from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider as _RuntimeHistoricalDataProvider  # type: ignore
    except Exception:  # pragma: no cover - pyarrow missing or incompatible
        _RuntimeHistoricalDataProvider = None  # type: ignore[assignment]


class MarketDataBackfillWorker:
    """Consume backfill tasks from a queue and persist downloaded bars."""

    def __init__(
        self,
        manager: BackfillManager,
        queue: TaskQueue,
        catalog: MarketDataCatalog,
        *,
        market_data_client: MarketDataServiceClient,
        storage: "HistoricalDataProviderType | None" = None,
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

    async def _ensure_storage(self) -> "HistoricalDataProviderType":
        if self._storage is None:
            async with self._storage_lock:
                if self._storage is None:
                    if _RuntimeHistoricalDataProvider is None:
                        raise RuntimeError(
                            "pyarrow is required to persist backfill data; install it before enabling backfill"
                        )
                    try:
                        self._storage = _RuntimeHistoricalDataProvider(self._catalog.base_path)
                    except Exception as exc:  # pragma: no cover - requires pyarrow
                        raise RuntimeError(
                            "pyarrow is required to persist backfill data; install it before enabling backfill"
                        ) from exc
        return self._storage

    async def _handle_message(self, message: QueueMessage) -> None:
        payload = message.payload
        job_id = str(payload.get("job_id") or message.id)

        try:
            LOGGER.info(
                "Backfill worker starting job %s for %s %s from %s to %s",
                job_id,
                payload.get("symbol"),
                payload.get("data_type"),
                payload.get("start"),
                payload.get("end"),
            )
            await self._manager.append_log(job_id, "Backfill worker dequeued job")
        except BackfillJobNotFound:
            LOGGER.warning("Backfill job %s no longer exists; acknowledging message", job_id)
            return

        try:
            storage = await self._ensure_storage()
            job = await self._manager.run_backfill_job_with_service(
                job_id,
                client=self._client,
                storage=storage,
            )
        except RuntimeError as exc:
            LOGGER.exception(
                "Backfill worker encountered a runtime error while executing job %s",
                job_id,
            )
            try:
                await self._manager.fail_job(job_id, str(exc))
            except BackfillJobNotFound:
                LOGGER.warning("Backfill job %s disappeared before failure handling", job_id)
            return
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
            LOGGER.info(
                "Backfill worker finished job %s for %s %s from %s to %s with status %s",
                job.id,
                job.symbol,
                job.data_type,
                job.start.isoformat(),
                job.end.isoformat(),
                job.status,
            )

__all__ = ["MarketDataBackfillWorker"]
