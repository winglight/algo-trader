"""Core orchestration logic for the optimizer service."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import (
    Awaitable,
    Callable,
    Mapping,
    MutableMapping,
    Protocol,
    Sequence,
    TYPE_CHECKING,
)
from uuid import uuid4

from ..queue_manager.queue import QueueMessage, TaskQueue
from ..queue_manager.worker import QueueWorker
from .config import OptimizerServiceSettings
from .models import (
    OptimizerJobEntity,
    OptimizerJobRequest,
    OptimizerJobResult,
    OptimizerJobSnapshot,
    OptimizerJobStatus,
    OptimizerTaskDefinition,
)
from .generation import (
    StrategyGenerationError,
    StrategyGenerationRequest,
    StrategyGenerationResult,
    StrategyGenerator,
)
from .repository import OptimizerJobRepository

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .worker import OptimizerWorker

__all__ = ["OptimizerService", "OptimizerEngine"]

LOGGER = logging.getLogger(__name__)


class Publisher(Protocol):  # pragma: no cover - typing protocol
    async def publish(self, channel: str, message: Mapping[str, object]) -> int:
        """Publish a message to the configured backend."""


class ProgressReporter(Protocol):  # pragma: no cover - typing protocol
    async def report(
        self, progress: float, detail: Mapping[str, object] | None = None
    ) -> None:
        """Publish an incremental progress update for a job."""


class OptimizerEngine(Protocol):  # pragma: no cover - typing protocol
    async def evaluate(
        self,
        task: OptimizerTaskDefinition,
        reporter: ProgressReporter | None = None,
    ) -> OptimizerJobResult:
        """Execute an optimization run for ``task`` and return the result."""


class SimpleOptimizerEngine:
    """Fallback optimizer implementation that evaluates a trivial score."""

    async def evaluate(
        self,
        task: OptimizerTaskDefinition,
        reporter: ProgressReporter | None = None,
    ) -> OptimizerJobResult:
        combos = max(1, task.parameter_space.combinations_count())
        best_parameters: dict[str, object] = dict(task.parameter_space.first_parameters())
        if reporter is not None:
            await reporter.report(
                min(0.9, 0.1 + 0.8 * (1 / max(1, combos))),
                {"evaluations": combos, "objective": task.objective},
            )
        score = float(combos)
        metrics: dict[str, object] = {
            "score": score,
            "combinations": combos,
            "objective": task.objective,
        }
        return OptimizerJobResult(
            id=task.id,
            job_id=task.job_id,
            best_parameters=best_parameters,
            metrics=metrics,
            samples=combos,
        )


class OptimizerService:
    """Manage optimizer jobs, queue submissions and process results."""

    def __init__(
        self,
        settings: OptimizerServiceSettings | None = None,
        *,
        queue: TaskQueue | None = None,
        engine: OptimizerEngine | None = None,
        publisher: Publisher | None = None,
        repository: OptimizerJobRepository | None = None,
        generator: StrategyGenerator | None = None,
    ) -> None:
        self.settings = settings or OptimizerServiceSettings()
        self._queue = queue or TaskQueue(self.settings.queue_settings)
        self._engine = engine or SimpleOptimizerEngine()
        self._publisher = publisher
        self._repository = repository
        self._generator = generator or StrategyGenerator.from_settings(self.settings)
        self._jobs: dict[str, OptimizerJobEntity] = {}
        self._legacy_index: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._job_result_handlers: list[
            Callable[[OptimizerJobSnapshot, Mapping[str, object] | None], Awaitable[None]]
        ] = []

    @property
    def queue(self) -> TaskQueue:
        return self._queue

    def set_publisher(self, publisher: Publisher | None) -> None:
        self._publisher = publisher

    def set_engine(self, engine: OptimizerEngine | None) -> None:
        if engine is not None:
            self._engine = engine

    async def startup(self) -> None:
        if self._repository is None:
            return
        if hasattr(self._repository, "backfill_optimizer_plan_ids"):
            await self._repository.backfill_optimizer_plan_ids()
        records = await self._repository.list_jobs()
        to_resubmit: list[OptimizerJobEntity] = []
        now = datetime.now(timezone.utc)
        async with self._lock:
            self._jobs = {}
            self._legacy_index = {}
            for record in records:
                if record.status in {OptimizerJobStatus.PENDING, OptimizerJobStatus.RUNNING}:
                    record.status = OptimizerJobStatus.PENDING
                    record.progress = 0.0
                    record.updated_at = now
                    to_resubmit.append(record)
                self._jobs[record.id] = record
                if record.job_id:
                    self._legacy_index[str(record.job_id)] = record.id
        for record in to_resubmit:
            task_payload = record.to_task_definition().to_payload()
            await self._queue.enqueue(task_payload, message_id=record.id)
            if self._repository is not None:
                updated = await self._repository.update(record)
            else:
                updated = record
            async with self._lock:
                self._jobs[updated.id] = updated
                if updated.job_id:
                    self._legacy_index[str(updated.job_id)] = updated.id
            await self._publish_progress(updated)

    async def shutdown(self) -> None:
        await self._queue.requeue_inflight()

    async def submit_job(self, request: OptimizerJobRequest) -> OptimizerJobSnapshot:
        """Persist and enqueue a new optimizer job."""

        canonical_id = request.id or request.job_id or str(uuid4())
        legacy_job_id = request.job_id or canonical_id
        parameter_space = request.parameter_space.copy()
        metadata = dict(request.metadata)
        strategy_id = request.strategy_id
        metadata.setdefault("strategy", strategy_id)
        metadata.setdefault("strategy_id", strategy_id)
        plan_identifier: str | None = request.plan_id
        if plan_identifier is None:
            plan_metadata = metadata.get("plan_id")
            if isinstance(plan_metadata, str) and plan_metadata.strip():
                plan_identifier = plan_metadata.strip()
        if plan_identifier is None:
            plan_payload = metadata.get("plan")
            if isinstance(plan_payload, Mapping):
                plan_value = plan_payload.get("id")
                if isinstance(plan_value, str) and plan_value.strip():
                    plan_identifier = plan_value.strip()
        if plan_identifier is None:
            raise ValueError("plan_id is required to submit optimizer jobs")
        plan_identifier = str(plan_identifier).strip()
        if not plan_identifier:
            raise ValueError("plan_id is required to submit optimizer jobs")
        metadata.setdefault("plan_id", plan_identifier)
        async with self._lock:
            if self._resolve_record_locked(canonical_id) is not None:
                raise ValueError(f"job {canonical_id} already exists")
            if (
                legacy_job_id is not None
                and str(legacy_job_id) != str(canonical_id)
                and self._resolve_record_locked(str(legacy_job_id)) is not None
            ):
                raise ValueError(f"job {legacy_job_id} already exists")
            record = OptimizerJobEntity(
                id=str(canonical_id),
                job_id=str(legacy_job_id) if legacy_job_id is not None else None,
                plan_id=str(plan_identifier),
                strategy_id=request.strategy_id,
                objective=request.objective,
                parameter_space=parameter_space,
                metadata=metadata,
                status=OptimizerJobStatus.PENDING,
                progress=0.0,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            if self._repository is not None:
                record = await self._repository.create(record)
                canonical_id = record.id
            self._jobs[record.id] = record
            if record.job_id:
                self._legacy_index[str(record.job_id)] = record.id
            task_payload = record.to_task_definition().to_payload()

        await self._queue.enqueue(task_payload, message_id=canonical_id)
        await self._publish_progress(record)
        return record.snapshot()

    def add_job_result_handler(
        self,
        handler: Callable[[OptimizerJobSnapshot, Mapping[str, object] | None], Awaitable[None]],
    ) -> None:
        """Register a callback invoked when a job completes or fails."""

        self._job_result_handlers.append(handler)

    async def get_job(self, job_id: str) -> OptimizerJobSnapshot | None:
        async with self._lock:
            record = self._resolve_record_locked(job_id)
            if record is None:
                return None
            return record.snapshot()

    async def list_jobs(self) -> list[OptimizerJobSnapshot]:
        async with self._lock:
            return [record.snapshot() for record in self._jobs.values()]


    async def generate_strategy(
        self, request: StrategyGenerationRequest
    ) -> StrategyGenerationResult:
        if self._generator is None:
            raise StrategyGenerationError("Strategy generator is not configured")
        return await asyncio.to_thread(self._generator.generate, request)

    async def handle_queue_message(self, message: QueueMessage) -> None:
        """Process a queued optimizer task."""

        task = OptimizerTaskDefinition.from_payload(message.payload)
        async with self._lock:
            record = self._resolve_record_locked(task.id)
            if record is None:
                LOGGER.warning("Received task for unknown job %s", task.id)
                return
            record.status = OptimizerJobStatus.RUNNING
            record.progress = 0.1
            record.updated_at = datetime.now(timezone.utc)
            if self._repository is not None:
                record = await self._repository.update(record)
                self._jobs[record.id] = record
                if record.job_id:
                    self._legacy_index[str(record.job_id)] = record.id

        await self._publish_progress(record)

        try:
            reporter = _ServiceProgressReporter(self, task.id)
            result = await self._engine.evaluate(task, reporter)
        except Exception as exc:  # pragma: no cover - exceptions propagated for nack
            await self._mark_failed(task.id, str(exc))
            raise

        await self._mark_completed(result)

    def create_worker(self) -> "OptimizerWorker":
        """Create an :class:`OptimizerWorker` bound to this service."""

        from .worker import OptimizerWorker

        return OptimizerWorker(
            self,
            concurrency=self.settings.worker_concurrency,
            poll_interval=self.settings.worker_poll_interval,
        )

    async def _mark_completed(self, result: OptimizerJobResult) -> None:
        async with self._lock:
            record = self._resolve_record_locked(result.id) or (
                self._resolve_record_locked(result.job_id) if result.job_id else None
            )
            if record is None:
                LOGGER.warning("Result received for unknown job %s", result.id)
                return
            record.status = OptimizerJobStatus.COMPLETED
            record.progress = 1.0
            record.result = result
            record.updated_at = datetime.now(timezone.utc)
            record.error = None
            metadata = dict(record.metadata)
            last_progress_detail = metadata.pop("_last_progress", None)
            record.metadata = metadata
            if self._repository is not None:
                record = await self._repository.update(record)
                self._jobs[record.id] = record
            if record.job_id:
                self._legacy_index[str(record.job_id)] = record.id
            snapshot = record.snapshot()

        await self._publish_progress(record)
        await self._publish_result(snapshot)
        await self._notify_job_result(
            snapshot,
            dict(last_progress_detail)
            if isinstance(last_progress_detail, Mapping)
            else None,
        )

    async def _mark_failed(self, job_id: str, error: str) -> None:
        async with self._lock:
            record = self._resolve_record_locked(job_id)
            if record is None:
                LOGGER.warning("Failure recorded for unknown job %s", job_id)
                return
            record.status = OptimizerJobStatus.FAILED
            record.progress = 1.0
            record.error = error
            record.updated_at = datetime.now(timezone.utc)
            if self._repository is not None:
                record = await self._repository.update(record)
                self._jobs[record.id] = record
            if record.job_id:
                self._legacy_index[str(record.job_id)] = record.id
            snapshot = record.snapshot()

        await self._publish_progress(record)
        last_progress_detail = None
        if isinstance(record.metadata, Mapping):
            candidate = record.metadata.get("_last_progress")
            if isinstance(candidate, Mapping):
                last_progress_detail = dict(candidate)
        await self._publish_result(snapshot)
        await self._notify_job_result(snapshot, last_progress_detail)

    async def _update_progress(
        self,
        job_id: str,
        progress: float,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        progress_value = max(0.0, min(float(progress), 1.0))
        repository = self._repository
        async with self._lock:
            record = self._resolve_record_locked(job_id)
            if record is None:
                LOGGER.warning("Progress update for unknown job %s", job_id)
                return
            if progress_value <= record.progress and detail is None:
                return
            record.progress = max(record.progress, progress_value)
            record.updated_at = datetime.now(timezone.utc)
            if detail is not None:
                metadata = dict(record.metadata)
                metadata["_last_progress"] = dict(detail)
                record.metadata = metadata
            record_ref = record
        if repository is not None:
            updated = await repository.update(record_ref)
        else:
            updated = record_ref
        async with self._lock:
            self._jobs[updated.id] = updated
            if updated.job_id:
                self._legacy_index[str(updated.job_id)] = updated.id
        await self._publish_progress(updated)

    def _resolve_record_locked(self, identifier: str | None) -> OptimizerJobEntity | None:
        if identifier is None:
            return None
        record = self._jobs.get(identifier)
        if record is not None:
            return record
        canonical = self._legacy_index.get(identifier)
        if canonical is not None:
            record = self._jobs.get(canonical)
            if record is not None:
                return record
        for candidate in self._jobs.values():
            if candidate.job_id == identifier:
                self._legacy_index[str(identifier)] = candidate.id
                return candidate
        return None

    async def _publish_progress(self, record: OptimizerJobEntity) -> None:
        if not self.settings.publish_progress or self._publisher is None:
            return
        payload: Mapping[str, object] = {
            "id": record.id,
            "job_id": record.job_id,
            "status": record.status.value,
            "progress": record.progress,
            "strategy_id": record.strategy_id,
            "objective": record.objective,
            "updated_at": record.updated_at.isoformat(),
            "plan_id": record.plan_id,
        }
        payload = dict(payload)
        try:
            await self._publisher.publish(self.settings.progress_channel, payload)
        except Exception:  # pragma: no cover - logging only
            LOGGER.exception("Failed to publish optimizer progress for %s", record.id)

    async def _publish_result(self, snapshot: OptimizerJobSnapshot) -> None:
        if not self.settings.publish_results or self._publisher is None:
            return
        payload: MutableMapping[str, object] = {
            "id": snapshot.id,
            "job_id": snapshot.job_id,
            "status": snapshot.status.value,
            "progress": snapshot.progress,
            "strategy_id": snapshot.strategy_id,
            "objective": snapshot.objective,
            "updated_at": snapshot.updated_at.isoformat(),
            "plan_id": snapshot.plan_id,
        }
        if snapshot.result is not None:
            payload["result"] = {
                "best_parameters": dict(snapshot.result.best_parameters),
                "metrics": dict(snapshot.result.metrics),
                "samples": snapshot.result.samples,
                "completed_at": snapshot.result.completed_at.isoformat(),
            }
        if snapshot.error:
            payload["error"] = snapshot.error
        try:
            await self._publisher.publish(self.settings.result_channel, payload)
        except Exception:  # pragma: no cover - logging only
            LOGGER.exception("Failed to publish optimizer result for %s", snapshot.id)

    async def _notify_job_result(
        self,
        snapshot: OptimizerJobSnapshot,
        last_progress: Mapping[str, object] | None,
    ) -> None:
        if not self._job_result_handlers:
            return
        for handler in list(self._job_result_handlers):
            try:
                await handler(snapshot, last_progress)
            except Exception:  # pragma: no cover - logging only
                LOGGER.exception("Job result handler failed for %s", snapshot.id)


class OptimizerWorkerHandle:
    """Thin wrapper above :class:`QueueWorker` to control background processing."""

    def __init__(self, worker: QueueWorker) -> None:
        self._worker = worker

    async def start(self) -> None:
        await self._worker.start()

    async def stop(self) -> None:
        await self._worker.stop()


class _ServiceProgressReporter:
    """Bridge optimizer engine progress callbacks to the service state."""

    def __init__(self, service: "OptimizerService", job_id: str) -> None:
        self._service = service
        self._job_id = job_id

    async def report(
        self, progress: float, detail: Mapping[str, object] | None = None
    ) -> None:
        await self._service._update_progress(self._job_id, progress, detail)
