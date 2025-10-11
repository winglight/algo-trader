"""Worker helpers for consuming optimizer tasks."""

from __future__ import annotations

from ..queue_manager.worker import QueueWorker
from .service import OptimizerService

__all__ = ["OptimizerWorker"]


class OptimizerWorker:
    """Thin wrapper over :class:`QueueWorker` bound to an optimizer service."""

    def __init__(
        self,
        service: OptimizerService,
        *,
        concurrency: int | None = None,
        poll_interval: float | None = None,
    ) -> None:
        self._service = service
        self._worker = QueueWorker(
            service.queue,
            service.handle_queue_message,
            concurrency=service.settings.worker_concurrency if concurrency is None else concurrency,
            poll_interval=service.settings.worker_poll_interval if poll_interval is None else poll_interval,
        )

    async def start(self) -> None:
        await self._worker.start()

    async def stop(self) -> None:
        await self._worker.stop()
