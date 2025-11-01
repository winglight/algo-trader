"""High level orchestration for backtest runs."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import AsyncIterator, Dict, Iterable, Mapping, Sequence

from .exceptions import RunConflictError, RunNotFoundError
from .metrics import MetricsEngine
from .models import (
    BacktestArtifactsResponse,
    BacktestCreateRequest,
    BacktestRun,
    RunRecord,
)
from .persistence import PersistenceManager
from .publisher import RunStatePublisher
from .repository import RunRepository
from .state import RunStateMachine, RunStatus
from .tasks import BacktestTaskRegistry

LOGGER = logging.getLogger(__name__)

__all__ = ["BacktestService"]


class BacktestService:
    """Entry point for the backtest REST and WebSocket APIs."""

    def __init__(
        self,
        repository: RunRepository,
        state_machine: RunStateMachine,
        task_registry: BacktestTaskRegistry,
        state_publisher: RunStatePublisher,
        *,
        metrics_engine: MetricsEngine | None = None,
        persistence_manager: PersistenceManager | None = None,
    ) -> None:
        self._repository = repository
        self._state_machine = state_machine
        self._task_registry = task_registry
        self._publisher = state_publisher
        self._subscriber_lock = asyncio.Lock()
        self._subscribers: Dict[str, set[asyncio.Queue[dict[str, object]]]] = defaultdict(set)
        self._metrics = metrics_engine
        self._persistence = persistence_manager

    async def create_run(self, payload: BacktestCreateRequest) -> BacktestRun:
        run_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        record = RunRecord(
            run_id=run_id,
            status=RunStatus.PENDING,
            strategy_id=payload.strategy_id,
            strategy_version=payload.strategy_version,
            created_at=now,
            updated_at=now,
            config=payload.model_dump(mode="json"),
        )

        stored = await self._repository.create(record)
        response = stored.to_response()
        await self._broadcast(response)
        return response

    async def list_runs(self, *, limit: int = 50) -> list[BacktestRun]:
        records = await self._repository.list(limit=limit)
        return [record.to_response() for record in records]

    async def get_run(self, run_id: str) -> BacktestRun:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        return record.to_response()

    async def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
    ) -> BacktestRun:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        try:
            target = self._state_machine.transition(record.status, status)
        except RunConflictError:
            raise

        if target == record.status:
            return record.to_response()

        updated = await self._repository.update_status(run_id, target)
        if updated is None:  # pragma: no cover - defensive
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        response = updated.to_response()
        await self._broadcast(response)
        return response

    async def cancel_run(self, run_id: str) -> BacktestRun:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        target = self._state_machine.transition(record.status, RunStatus.CANCELLED)

        await self._task_registry.cancel(run_id)

        updated = await self._repository.update_status(run_id, target)
        if updated is None:  # pragma: no cover - defensive
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        response = updated.to_response()
        await self._broadcast(response)
        return response

    async def iter_run_events(self, run_id: str) -> AsyncIterator[dict[str, object]]:
        run = await self.get_run(run_id)
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=10)
        await queue.put(run.model_dump(mode="json"))

        async with self._subscriber_lock:
            self._subscribers[run_id].add(queue)

        try:
            while True:
                payload = await queue.get()
                yield payload
        finally:
            async with self._subscriber_lock:
                subscribers = self._subscribers.get(run_id)
                if subscribers and queue in subscribers:
                    subscribers.remove(queue)
                    if not subscribers:
                        self._subscribers.pop(run_id, None)

    async def _broadcast(self, run: BacktestRun) -> None:
        payload = run.model_dump(mode="json")
        try:
            await self._publisher.publish(run.run_id, payload)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to broadcast run %s to Redis", run.run_id)
        await self._notify_subscribers(run.run_id, payload)

    async def _notify_subscribers(self, run_id: str, payload: dict[str, object]) -> None:
        async with self._subscriber_lock:
            subscribers: Iterable[asyncio.Queue[dict[str, object]]] = list(
                self._subscribers.get(run_id, ())
            )

        for queue in subscribers:
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:  # pragma: no cover - defensive
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    continue
                try:
                    queue.put_nowait(payload)
                except asyncio.QueueFull:
                    LOGGER.debug("Dropping backtest update for %s due to slow subscriber", run_id)

    async def compute_metrics(
        self, run_id: str, *, periods: Sequence[str] | None = None
    ) -> Mapping[str, Mapping[str, object]]:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        if self._metrics is None:
            raise RuntimeError("Metrics engine has not been configured")
        return await self._metrics.compute_periodic(run_id, periods=periods)

    async def metrics_snapshot(
        self, run_id: str, *, period: str | None = None
    ) -> Mapping[str, object]:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        if self._metrics is None:
            raise RuntimeError("Metrics engine has not been configured")
        return await self._metrics.get_snapshot(run_id, period=period)

    async def iter_metrics_updates(
        self, run_id: str
    ) -> AsyncIterator[Mapping[str, object]]:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        if self._metrics is None:
            raise RuntimeError("Metrics engine has not been configured")
        async for payload in self._metrics.stream_updates(run_id):
            yield payload

    async def list_artifacts(self, run_id: str) -> BacktestArtifactsResponse:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        if self._persistence is None:
            raise RuntimeError("Persistence manager has not been configured")
        items = self._persistence.list_artifacts(run_id)
        return BacktestArtifactsResponse(run_id=run_id, artifacts=items)
