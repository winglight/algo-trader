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

from queue_manager.queue import QueueMessage, TaskQueue
from queue_manager.worker import QueueWorker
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
    from .plan_store import OptimizerPlanStore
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
        summary: dict[str, object] = {
            "score": score,
            "combination_count": combos,
            "objective": task.objective,
        }
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters=best_parameters,
            summary=summary,
            horizons={},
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
        plan_store: "OptimizerPlanStore | None" = None,
    ) -> None:
        self.settings = settings or OptimizerServiceSettings()
        self._queue = queue or TaskQueue(self.settings.queue_settings)
        self._engine = engine or SimpleOptimizerEngine()
        self._publisher = publisher
        self._repository = repository
        self._generator = generator or StrategyGenerator.from_settings(self.settings)
        self._jobs: dict[str, OptimizerJobEntity] = {}
        self._lock = asyncio.Lock()
        self._job_result_handlers: list[
            Callable[[OptimizerJobSnapshot, Mapping[str, object] | None], Awaitable[None]]
        ] = []
        self._plan_store = plan_store

    @property
    def queue(self) -> TaskQueue:
        return self._queue

    def set_publisher(self, publisher: Publisher | None) -> None:
        self._publisher = publisher

    def set_engine(self, engine: OptimizerEngine | None) -> None:
        if engine is not None:
            self._engine = engine

    def set_plan_store(self, plan_store: "OptimizerPlanStore | None") -> None:
        self._plan_store = plan_store

    async def startup(self) -> None:
        if self._repository is None:
            return
        records = await self._repository.list_jobs()
        to_resubmit: list[OptimizerJobEntity] = []
        now = datetime.now(timezone.utc)
        async with self._lock:
            self._jobs = {}
            for record in records:
                if record.status in {OptimizerJobStatus.PENDING, OptimizerJobStatus.RUNNING}:
                    record.status = OptimizerJobStatus.PENDING
                    record.progress = 0.0
                    record.updated_at = now
                    to_resubmit.append(record)
                key = record.id or record.legacy_job_id
                if key:
                    self._jobs[key] = record
        for record in to_resubmit:
            task_payload = record.to_task_definition().to_payload()
            await self._queue.enqueue(
                task_payload,
                message_id=record.id or record.legacy_job_id,
            )
            if self._repository is not None:
                updated = await self._repository.update(record)
            else:
                updated = record
            async with self._lock:
                key = updated.id or updated.legacy_job_id
                if key:
                    self._jobs[key] = updated
            await self._publish_progress(updated)

    async def shutdown(self) -> None:
        await self._queue.requeue_inflight()

    async def submit_job(self, request: OptimizerJobRequest) -> OptimizerJobSnapshot:
        """Persist and enqueue a new optimizer job."""

        legacy_job_id = request.job_id.strip() if request.job_id else None
        canonical_id: str | None = legacy_job_id if self._repository is None else None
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
        if legacy_job_id:
            metadata.setdefault("legacy_job_id", legacy_job_id)
        if self._repository is None and canonical_id is None:
            canonical_id = str(uuid4())
        async with self._lock:
            existing_key = legacy_job_id if legacy_job_id is not None else canonical_id
            if existing_key and existing_key in self._jobs:
                raise ValueError(f"job {existing_key} already exists")
            record = OptimizerJobEntity(
                id=canonical_id,
                plan_id=str(plan_identifier),
                strategy_id=request.strategy_id,
                objective=request.objective,
                parameter_space=parameter_space,
                metadata=metadata,
                status=OptimizerJobStatus.PENDING,
                progress=0.0,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
                legacy_job_id=legacy_job_id,
            )
            if self._repository is not None:
                record = await self._repository.create(record)
                canonical_id = record.id or canonical_id
            if record.id is None and canonical_id is not None:
                record.id = canonical_id
            key = record.id or record.legacy_job_id
            if key is None:
                raise RuntimeError("Optimizer job did not receive an identifier")
            self._jobs[key] = record
            task_payload = record.to_task_definition().to_payload()

        await self._queue.enqueue(task_payload)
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
            record = self._jobs.get(job_id)
            if record is None:
                return None
            return record.snapshot()

    async def list_jobs(self) -> list[OptimizerJobSnapshot]:
        async with self._lock:
            return [record.snapshot() for record in self._jobs.values()]

    async def delete_job(self, job_id: str) -> bool:
        identifier = (job_id or "").strip()
        if not identifier:
            return False

        repository = self._repository
        plan_store = self._plan_store

        async with self._lock:
            record = self._jobs.get(identifier)
            record_key = identifier if record is not None else None
            if record is None:
                for key, candidate in self._jobs.items():
                    if candidate.id == identifier or candidate.legacy_job_id == identifier:
                        record = candidate
                        record_key = key
                        break
            if record is None:
                return False
            if record.status is OptimizerJobStatus.RUNNING:
                raise ValueError(f"job {identifier} is currently running")
            keys_to_remove = {record_key}
            if record.id:
                keys_to_remove.add(record.id)
            if record.legacy_job_id:
                keys_to_remove.add(record.legacy_job_id)
            for key in keys_to_remove:
                if key is not None:
                    self._jobs.pop(str(key), None)

        deleted = True
        if repository is not None:
            if record.id is None:
                deleted = False
            else:
                deleted = await repository.delete(record.id)

        if not deleted:
            async with self._lock:
                key = record.id or record.legacy_job_id
                if key:
                    self._jobs[str(key)] = record
            return False

        if plan_store is not None:
            plan_job_id = record.id or record.legacy_job_id
            if plan_job_id:
                try:
                    await plan_store.complete_task(
                        str(plan_job_id),
                        state="deleted",
                        job_id=str(plan_job_id),
                    )
                except Exception:  # pragma: no cover - logging only
                    LOGGER.exception(
                        "Failed to update plan store for deleted job %s", plan_job_id
                    )

        return True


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
            key = task.id or task.legacy_job_id
            record = self._jobs.get(key) if key is not None else None
            if record is None:
                LOGGER.warning("Received task for unknown job %s", key)
                return
            record.status = OptimizerJobStatus.RUNNING
            record.progress = 0.1
            record.updated_at = datetime.now(timezone.utc)
            if self._repository is not None:
                record = await self._repository.update(record)
                key = record.id or record.legacy_job_id
                if key:
                    self._jobs[key] = record

        await self._publish_progress(record)

        try:
            reporter = _ServiceProgressReporter(self, key)
            result = await self._engine.evaluate(task, reporter)
        except Exception as exc:  # pragma: no cover - exceptions propagated for nack
            await self._mark_failed(key or "", str(exc))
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
            record = self._jobs.get(result.id) or (
                self._jobs.get(result.legacy_job_id) if result.legacy_job_id else None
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
                key = record.id or record.legacy_job_id
                if key:
                    self._jobs[key] = record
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
            record = self._jobs.get(job_id)
            if record is None:
                LOGGER.warning("Failure recorded for unknown job %s", job_id)
                return
            record.status = OptimizerJobStatus.FAILED
            record.progress = 1.0
            record.error = error
            record.updated_at = datetime.now(timezone.utc)
            if self._repository is not None:
                record = await self._repository.update(record)
                key = record.id or record.legacy_job_id
                if key:
                    self._jobs[key] = record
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
            record = self._jobs.get(job_id)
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
            key = updated.id or updated.legacy_job_id or job_id
            self._jobs[key] = updated
        await self._publish_progress(updated)

    async def _publish_progress(self, record: OptimizerJobEntity) -> None:
        if not self.settings.publish_progress or self._publisher is None:
            return
        payload: Mapping[str, object] = {
            "id": record.id,
            "status": record.status.value,
            "progress": record.progress,
            "strategy_id": record.strategy_id,
            "objective": record.objective,
            "updated_at": record.updated_at.isoformat(),
            "plan_id": record.plan_id,
        }
        payload = dict(payload)
        if record.legacy_job_id:
            payload["legacy_job_id"] = record.legacy_job_id
            payload.setdefault("job_id", record.legacy_job_id)
        else:
            payload.setdefault("job_id", record.id)
        try:
            await self._publisher.publish(self.settings.progress_channel, payload)
        except Exception:  # pragma: no cover - logging only
            LOGGER.exception("Failed to publish optimizer progress for %s", record.id)

    async def _publish_result(self, snapshot: OptimizerJobSnapshot) -> None:
        if not self.settings.publish_results or self._publisher is None:
            return
        payload: MutableMapping[str, object] = {
            "id": snapshot.id,
            "status": snapshot.status.value,
            "progress": snapshot.progress,
            "strategy_id": snapshot.strategy_id,
            "objective": snapshot.objective,
            "updated_at": snapshot.updated_at.isoformat(),
            "plan_id": snapshot.plan_id,
        }
        if snapshot.legacy_job_id:
            payload["legacy_job_id"] = snapshot.legacy_job_id
            payload.setdefault("job_id", snapshot.legacy_job_id)
        else:
            payload.setdefault("job_id", snapshot.id)
        if snapshot.result is not None:
            result_payload: MutableMapping[str, object] = {
                "best_parameters": dict(snapshot.result.best_parameters),
                "summary": dict(snapshot.result.summary),
                "samples": snapshot.result.samples,
                "completed_at": snapshot.result.completed_at.isoformat(),
            }
            if snapshot.result.horizons:
                result_payload["horizons"] = {
                    str(horizon): dict(values)
                    for horizon, values in snapshot.result.horizons.items()
                }
            if snapshot.result.combinations:
                result_payload["combinations"] = [
                    dict(entry) for entry in snapshot.result.combinations
                ]
            if snapshot.result.combinations_uri:
                result_payload["combinations_uri"] = snapshot.result.combinations_uri
            payload["result"] = result_payload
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

    def __init__(self, service: "OptimizerService", job_id: str | None) -> None:
        self._service = service
        self._job_id = job_id

    async def report(
        self, progress: float, detail: Mapping[str, object] | None = None
    ) -> None:
        if self._job_id is not None:
            await self._service._update_progress(self._job_id, progress, detail)
