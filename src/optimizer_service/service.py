"""Core orchestration logic for the optimizer service."""

from __future__ import annotations

import asyncio
import logging
import math
from numbers import Integral, Real
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Any,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    MutableMapping,
    Protocol,
    Sequence,
    TYPE_CHECKING,
)
from uuid import uuid4

from queue_manager.queue import QueueMessage, TaskQueue
from queue_manager.worker import QueueWorker
from . import combinations_store
from .config import OptimizerServiceSettings
from .execution import BacktestExecutionBackend
from .models import (
    OptimizerJobEntity,
    OptimizerJobRequest,
    OptimizerJobResult,
    OptimizerJobSnapshot,
    OptimizerJobStatus,
    OptimizerParameterSpace,
    ParameterCombination,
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


def _is_accumulated_key(key: str) -> bool:
    lowered = key.lower()
    return (
        lowered.endswith("_count")
        or lowered.endswith("_counts")
        or lowered.endswith("_total")
        or "combination" in lowered
        or lowered in {
            "samples",
            "evaluations",
            "success_count",
            "failure_count",
            "tested",
            "tested_combinations",
            "successful_combinations",
        }
    )


def _objective_prefers_lower(objective: str | None) -> bool:
    if not objective:
        return False
    key = objective.lower()
    return key in {"max_drawdown", "drawdown", "volatility", "risk"}


def _ensure_plain_mapping(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _ensure_plain_mapping(val) for key, val in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_ensure_plain_mapping(entry) for entry in value]
    return value


def _extract_top_combinations(
    result: OptimizerJobResult, limit: int
) -> list[Mapping[str, Any]]:
    if limit <= 0:
        return []
    top_entries: Sequence[Any] | None = getattr(result, "top_combinations", None)
    if not top_entries and isinstance(result.summary, Mapping):
        candidate = result.summary.get("top_combinations")
        if isinstance(candidate, Sequence):
            top_entries = candidate
    if not top_entries and isinstance(result.combinations, Sequence):
        top_entries = result.combinations
    if not top_entries:
        return []
    normalised: list[Mapping[str, Any]] = []
    for entry in top_entries:
        if not isinstance(entry, Mapping):
            continue
        payload = {str(key): _ensure_plain_mapping(value) for key, value in entry.items()}
        parameters = payload.get("parameters")
        if isinstance(parameters, Mapping):
            payload["parameters"] = {
                str(key): _ensure_plain_mapping(value) for key, value in parameters.items()
            }
        metrics = payload.get("metrics")
        if isinstance(metrics, Mapping):
            payload["metrics"] = {
                str(key): _ensure_plain_mapping(value) for key, value in metrics.items()
            }
        normalised.append(payload)
        if len(normalised) >= limit:
            break
    return normalised[:limit]


def _extract_best_combination(result: OptimizerJobResult) -> Mapping[str, Any] | None:
    summary = result.summary if isinstance(result.summary, Mapping) else None
    if not summary:
        return None
    best_entry = summary.get("best_combination")
    if not isinstance(best_entry, Mapping):
        return None
    payload = {str(key): _ensure_plain_mapping(value) for key, value in best_entry.items()}
    parameters = payload.get("parameters")
    if isinstance(parameters, Mapping):
        payload["parameters"] = {
            str(key): _ensure_plain_mapping(value) for key, value in parameters.items()
        }
    metrics = payload.get("metrics")
    if isinstance(metrics, Mapping):
        payload["metrics"] = {
            str(key): _ensure_plain_mapping(value) for key, value in metrics.items()
        }
    return payload


def _build_summary_statistics(
    summary: Mapping[str, Any], samples: int
) -> Mapping[str, Any]:
    statistics: dict[str, Any] = {"samples": int(samples)}
    for key in (
        "combination_count",
        "evaluations",
        "success_count",
        "failure_count",
        "tested",
        "tested_combinations",
        "successful_combinations",
    ):
        value = summary.get(key)
        if isinstance(value, (int, float)):
            statistics[key] = int(value) if float(value).is_integer() else float(value)
    best_score = summary.get("best_score")
    if isinstance(best_score, (int, float)):
        statistics["best_score"] = float(best_score)
    score_stats = summary.get("score_statistics")
    if isinstance(score_stats, Mapping):
        statistics["score_statistics"] = {
            str(key): _ensure_plain_mapping(value) for key, value in score_stats.items()
        }
        return statistics


def _coerce_int(value: Any) -> int | None:
    """Best-effort conversion of ``value`` into an integer."""

    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Real):
        if math.isnan(float(value)) or math.isinf(float(value)):
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if any(separator in text for separator in (".", "e", "E")):
                return int(float(text))
            return int(text, 10)
        except ValueError:
            return None
    try:
        return int(value)  # type: ignore[arg-type]
    except Exception:  # pragma: no cover - defensive
        return None


@dataclass(slots=True)
class _ChunkAccumulator:
    """Track partial chunk results before final job completion."""

    count: int = 0
    results: dict[int, OptimizerJobResult] = field(default_factory=dict)
    combination_uris: dict[int, str] = field(default_factory=dict)
    plan_id: str | None = None
    task_id: str | None = None

    def record(self, index: int, result: OptimizerJobResult) -> None:
        self.results[index] = result
        if result.combinations_uri:
            self.combination_uris[index] = result.combinations_uri
        else:
            self.combination_uris.pop(index, None)

    def ordered_results(self) -> list[OptimizerJobResult]:
        return [self.results[index] for index in sorted(self.results)]

    def ordered_combination_uris(self) -> list[str]:
        return [
            uri
            for _, uri in sorted(self.combination_uris.items())
            if isinstance(uri, str) and uri
        ]


@dataclass(slots=True)
class _ChunkTaskState:
    """Represent the lifecycle metadata for a single chunk task."""

    chunk_id: str
    chunk_index: int
    status: str = "queued"
    enqueued_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: datetime | None = None
    combination_start: int = 0
    combination_end: int = 0
    combination_count: int = 0
    market_segment: str | None = None
    completed_at: datetime | None = None
    duration_seconds: float | None = None
    attempts: int = 0
    last_error: str | None = None
    last_error_at: datetime | None = None

    def to_metadata(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "chunk_id": self.chunk_id,
            "chunk_index": int(self.chunk_index),
            "status": self.status,
            "combination_start": int(self.combination_start),
            "combination_end": int(self.combination_end),
            "combination_count": int(self.combination_count),
            "submitted_at": self.enqueued_at.isoformat(),
        }
        if self.started_at is not None:
            payload["started_at"] = self.started_at.isoformat()
        if self.completed_at is not None:
            payload["completed_at"] = self.completed_at.isoformat()
        if self.duration_seconds is not None:
            payload["duration_seconds"] = float(self.duration_seconds)
        if self.market_segment:
            payload["market_segment_id"] = self.market_segment
        payload["attempts"] = int(self.attempts)
        if self.last_error is not None:
            payload["last_error"] = self.last_error
        if self.last_error_at is not None:
            payload["last_error_at"] = self.last_error_at.isoformat()
        return payload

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
        *,
        backend: BacktestExecutionBackend | None = None,
    ) -> OptimizerJobResult:
        """Execute an optimization run for ``task`` and return the result."""

    def create_execution_backend(self) -> BacktestExecutionBackend | None:
        """Return an execution backend instance when supported."""


class SimpleOptimizerEngine:
    """Fallback optimizer implementation that evaluates a trivial score."""

    async def evaluate(
        self,
        task: OptimizerTaskDefinition,
        reporter: ProgressReporter | None = None,
        *,
        backend: BacktestExecutionBackend | None = None,
    ) -> OptimizerJobResult:
        combinations = list(task.iter_parameter_combinations())
        combos = len(combinations)
        if combos == 0:
            combos = max(1, task.parameter_space.combinations_count())
        if combinations:
            best_parameters = dict(combinations[0].parameters)
        else:
            best_parameters = dict(task.parameter_space.first_parameters())
        if reporter is not None:
            await reporter.report(
                0.0,
                {
                    "evaluated": combos,
                    "total": combos,
                    "objective": task.objective,
                },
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

    def create_execution_backend(self) -> BacktestExecutionBackend | None:
        return None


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
        self._chunk_results: dict[str, _ChunkAccumulator] = {}
        self._chunk_tasks: dict[str, dict[int, _ChunkTaskState]] = {}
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
        total_combinations = parameter_space.combinations_count()
        chunk_threshold = max(0, self.settings.chunk_combination_threshold)
        chunk_max = max(1, self.settings.chunk_max_combinations)
        chunk_mode = total_combinations > chunk_threshold
        chunk_count = 0
        job_metadata: Mapping[str, Any] = metadata
        if chunk_mode:
            chunk_count = max(1, math.ceil(total_combinations / chunk_max))
            chunk_state: dict[str, Any] = {
                "count": chunk_count,
                "size": chunk_max,
                "threshold": chunk_threshold,
                "completed": 0,
                "total_combinations": int(total_combinations),
            }
            chunk_state.setdefault("progress", {})
            job_metadata = dict(metadata)
            job_metadata["_chunks"] = chunk_state

        task_payload: dict[str, object] | None = None
        job_key: str | None = None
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
                metadata=job_metadata,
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
            if chunk_mode:
                self._chunk_results[key] = _ChunkAccumulator(count=chunk_count)
            else:
                task_payload = record.to_task_definition().to_payload()
            job_key = key

        if chunk_mode:
            if job_key is None:
                raise RuntimeError("chunked optimizer job missing job identifier")
            await self._enqueue_chunk_tasks(
                record,
                job_key=job_key,
                chunk_count=chunk_count,
                chunk_size=chunk_max,
            )
        elif task_payload is not None:
            await self._queue.enqueue(task_payload, message_id=None)
        else:
            raise RuntimeError("optimizer job task payload not generated")

        await self._publish_progress(record)
        return record.snapshot()

    @staticmethod
    def _normalise_market_segment_entry(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            return text or None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(int(value)) if isinstance(value, int) else str(value)
        if isinstance(value, Mapping):
            for key in ("segment_id", "market_segment_id", "id", "value", "name"):
                candidate = value.get(key)
                if isinstance(candidate, str):
                    candidate = candidate.strip()
                    if candidate:
                        return candidate
                elif isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                    return str(int(candidate)) if isinstance(candidate, int) else str(candidate)
        return str(value)

    @classmethod
    def _extract_market_segments(cls, metadata: Mapping[str, Any]) -> list[str | None]:
        if not isinstance(metadata, Mapping):
            return []
        candidates: list[Any] = []
        for key in ("market_segments", "market_data_segments"):
            if key in metadata:
                candidates.append(metadata.get(key))
        market_data = metadata.get("market_data")
        if isinstance(market_data, Mapping):
            for key in ("segments", "segment_ids"):
                if key in market_data:
                    candidates.append(market_data.get(key))
        chunk_info = metadata.get("_chunks")
        if isinstance(chunk_info, Mapping):
            for key in ("segments", "segment_ids"):
                if key in chunk_info:
                    candidates.append(chunk_info.get(key))
        for candidate in candidates:
            normalised = cls._normalise_segment_collection(candidate)
            if normalised:
                return normalised
        return []

    @classmethod
    def _normalise_segment_collection(cls, value: Any) -> list[str | None]:
        if isinstance(value, Mapping):
            items: list[str | None] = []
            for key in sorted(value, key=lambda item: str(item)):
                items.append(cls._normalise_market_segment_entry(value[key]))
            return items
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return [cls._normalise_market_segment_entry(entry) for entry in value]
        entry = cls._normalise_market_segment_entry(value)
        return [entry] if entry is not None else []

    @staticmethod
    def _write_chunk_task_metadata(
        metadata: Mapping[str, Any], state: _ChunkTaskState
    ) -> dict[str, Any]:
        mapping = dict(metadata)
        chunk_state: dict[str, Any] = dict(mapping.get("_chunks") or {})
        tasks: dict[str, Any] = dict(chunk_state.get("tasks") or {})
        tasks[str(state.chunk_index)] = state.to_metadata()
        chunk_state["tasks"] = tasks
        mapping["_chunks"] = chunk_state
        return mapping

    def _calculate_job_progress(
        self,
        job_id: str,
        record: OptimizerJobEntity | None,
        detail: Mapping[str, object] | None = None,
        *,
        chunk_states: Mapping[int, _ChunkTaskState] | None = None,
    ) -> tuple[int | None, int | None, dict[int, dict[str, int]], int | None]:
        """Aggregate job level progress counters.

        Returns a tuple ``(processed, total, chunk_progress_map, chunk_count)``.
        ``chunk_progress_map`` maps chunk indices to processed and total counts.
        """

        tracker = chunk_states
        if tracker is None:
            tracker = self._chunk_tasks.get(job_id)
        tracker = dict(tracker or {})

        metadata = record.metadata if isinstance(getattr(record, "metadata", None), Mapping) else {}
        chunk_meta = metadata.get("_chunks") if isinstance(metadata, Mapping) else None
        existing_progress: dict[int, dict[str, int]] = {}
        if isinstance(chunk_meta, Mapping):
            progress_block = chunk_meta.get("progress")
            if isinstance(progress_block, Mapping):
                for key, value in progress_block.items():
                    index = _coerce_int(key)
                    if index is None or not isinstance(value, Mapping):
                        continue
                    processed_hint = _coerce_int(value.get("processed"))
                    total_hint = _coerce_int(
                        value.get("total")
                        if "total" in value
                        else value.get("chunk_total")
                    )
                    if processed_hint is None and total_hint is None:
                        continue
                    existing_progress[int(index)] = {
                        "processed": processed_hint or 0,
                        "total": total_hint or 0,
                    }

        detail_chunk_index = _coerce_int(detail.get("chunk")) if isinstance(detail, Mapping) else None
        detail_chunk_count = _coerce_int(detail.get("chunks")) if isinstance(detail, Mapping) else None
        detail_processed_hint = None
        detail_total_hint = None
        if isinstance(detail, Mapping):
            for key in ("evaluated", "evaluations", "processed", "index", "count"):
                if key in detail:
                    detail_processed_hint = _coerce_int(detail.get(key))
                    if detail_processed_hint is not None:
                        break
            for key in ("chunk_total", "total", "combinations", "combination_count"):
                if key in detail:
                    detail_total_hint = _coerce_int(detail.get(key))
                    if detail_total_hint is not None:
                        break

        processed_total = 0
        total_combinations = 0
        chunk_progress: dict[int, dict[str, int]] = {}
        chunk_count_total = detail_chunk_count or 0
        max_combination_end = 0

        for index, state in sorted(tracker.items()):
            chunk_count_total = max(chunk_count_total, int(state.chunk_index))
            chunk_total = int(state.combination_count) if state.combination_count else 0
            if chunk_total <= 0 and state.combination_end > state.combination_start:
                chunk_total = int(state.combination_end - state.combination_start)
            if chunk_total <= 0:
                previous = existing_progress.get(int(index))
                if previous:
                    chunk_total = max(chunk_total, previous.get("total", 0))
            if chunk_total <= 0 and detail_chunk_index is not None and int(index) == detail_chunk_index:
                if detail_total_hint is not None:
                    chunk_total = detail_total_hint
            max_combination_end = max(max_combination_end, int(state.combination_end))
            if chunk_total <= 0:
                continue

            chunk_processed = 0
            previous = existing_progress.get(int(index))
            if previous is not None:
                chunk_processed = max(chunk_processed, min(chunk_total, previous.get("processed", 0)))
            if state.status == "completed":
                chunk_processed = chunk_total
            if detail_chunk_index is not None and int(index) == detail_chunk_index:
                if detail_processed_hint is not None:
                    chunk_processed = max(
                        chunk_processed,
                        min(chunk_total, detail_processed_hint),
                    )
            chunk_processed = min(chunk_processed, chunk_total)

            chunk_progress[int(index)] = {
                "chunk": int(index),
                "processed": int(chunk_processed),
                "total": int(chunk_total),
                "status": state.status,
            }
            processed_total += int(chunk_processed)
            total_combinations += int(chunk_total)

        if tracker:
            if chunk_meta and isinstance(chunk_meta, Mapping):
                count_hint = _coerce_int(chunk_meta.get("count"))
                if count_hint is not None:
                    chunk_count_total = max(chunk_count_total, count_hint)
            total_combinations = max(total_combinations, max_combination_end)
            if chunk_meta and isinstance(chunk_meta, Mapping):
                total_hint = _coerce_int(chunk_meta.get("total_combinations"))
                if total_hint is not None:
                    total_combinations = max(total_combinations, total_hint)
        else:
            progress_meta = metadata.get("_progress") if isinstance(metadata, Mapping) else None
            previous_processed = None
            previous_total = None
            if isinstance(progress_meta, Mapping):
                previous_processed = _coerce_int(progress_meta.get("processed"))
                previous_total = _coerce_int(progress_meta.get("total"))
            if detail_processed_hint is not None:
                processed_total = detail_processed_hint
            elif previous_processed is not None:
                processed_total = previous_processed
            if detail_total_hint is not None:
                total_combinations = detail_total_hint
            elif previous_total is not None:
                total_combinations = previous_total
            elif isinstance(record, OptimizerJobEntity):
                try:
                    total_combinations = record.parameter_space.combinations_count()
                except Exception:  # pragma: no cover - defensive
                    total_combinations = max(total_combinations, 0)

        if total_combinations and processed_total > total_combinations:
            processed_total = total_combinations

        return (
            int(processed_total) if processed_total else int(processed_total or 0),
            int(total_combinations) if total_combinations else int(total_combinations or 0),
            chunk_progress,
            chunk_count_total or (len(tracker) if tracker else None),
        )

    @staticmethod
    def _estimate_eta_seconds(
        processed: int | None,
        total: int | None,
        chunk_states: Mapping[int, _ChunkTaskState] | None,
        chunk_progress: Mapping[int, Mapping[str, int]] | None,
    ) -> float | None:
        if processed is None or total is None or total <= 0:
            return None
        remaining = max(int(total) - int(processed), 0)
        if remaining <= 0:
            return 0.0
        states = chunk_states or {}
        progress_map = chunk_progress or {}
        if not states:
            return None
        total_processed = 0.0
        total_seconds = 0.0
        now = datetime.now(timezone.utc)
        for index, state in states.items():
            progress_entry = progress_map.get(int(index))
            chunk_processed: float | None = None
            chunk_total: int | None = None
            if progress_entry:
                processed_value = progress_entry.get("processed")
                if processed_value is not None:
                    chunk_processed = float(processed_value)
                chunk_total = progress_entry.get("total")
            if chunk_processed is None:
                if state.status == "completed":
                    chunk_processed = float(
                        chunk_total
                        if chunk_total is not None
                        else state.combination_count
                        if state.combination_count
                        else max(0, state.combination_end - state.combination_start)
                    )
                else:
                    chunk_processed = float(progress_entry.get("processed", 0)) if progress_entry else 0.0
            if chunk_processed is None or chunk_processed <= 0:
                continue
            if state.status == "completed":
                duration = state.duration_seconds
                if duration is None and state.completed_at is not None:
                    start_reference = state.started_at or state.enqueued_at
                    if start_reference is not None:
                        duration = (state.completed_at - start_reference).total_seconds()
                if duration is None or duration <= 0:
                    continue
                total_seconds += float(duration)
                total_processed += float(chunk_processed)
            elif state.status == "running":
                start_reference = state.started_at or state.enqueued_at
                if start_reference is None:
                    continue
                elapsed = (now - start_reference).total_seconds()
                if elapsed <= 0:
                    continue
                total_seconds += float(elapsed)
                total_processed += float(chunk_processed)
        if total_processed <= 0 or total_seconds <= 0:
            return None
        throughput = total_processed / total_seconds
        if throughput <= 0:
            return None
        eta = remaining / throughput
        if not math.isfinite(eta):
            return None
        return max(0.0, float(eta))

    def _store_progress_metadata_unlocked(
        self,
        record: OptimizerJobEntity,
        *,
        processed: int | None,
        total: int | None,
        chunk_progress: Mapping[int, Mapping[str, Any]] | None,
        chunk_count: int | None,
        detail: Mapping[str, object] | None,
        progress_fraction: float,
        eta_seconds: float | None,
    ) -> None:
        metadata = dict(record.metadata)
        if detail is not None:
            detail_payload = dict(detail)
            if processed is not None:
                detail_payload.setdefault("processed", int(processed))
                detail_payload.setdefault("processed_combinations", int(processed))
            if total is not None:
                detail_payload.setdefault("total", int(total))
                detail_payload.setdefault("total_combinations", int(total))
            detail_payload.setdefault("progress", progress_fraction)
            if eta_seconds is not None:
                detail_payload.setdefault("eta_seconds", float(eta_seconds))
            metadata["_last_progress"] = detail_payload
        elif isinstance(metadata.get("_last_progress"), Mapping) and (
            processed is not None or total is not None
        ):
            previous = dict(metadata.get("_last_progress") or {})
            if processed is not None:
                previous["processed"] = int(processed)
                previous["processed_combinations"] = int(processed)
            if total is not None:
                previous["total"] = int(total)
                previous["total_combinations"] = int(total)
            previous["progress"] = progress_fraction
            if eta_seconds is not None:
                previous["eta_seconds"] = float(eta_seconds)
            metadata["_last_progress"] = previous

        if processed is not None or total is not None:
            progress_block: dict[str, Any] = dict(metadata.get("_progress") or {})
            if processed is not None:
                progress_block["processed"] = int(processed)
                progress_block["processed_combinations"] = int(processed)
            if total is not None:
                progress_block["total"] = int(total)
                progress_block["total_combinations"] = int(total)
            progress_block["fraction"] = progress_fraction
            if eta_seconds is not None:
                progress_block["eta_seconds"] = float(eta_seconds)
            metadata["_progress"] = progress_block

        chunk_state: dict[str, Any] = dict(metadata.get("_chunks") or {})
        if chunk_count is not None:
            existing_count = _coerce_int(chunk_state.get("count"))
            candidate = int(chunk_count)
            if existing_count is None or candidate > existing_count:
                chunk_state["count"] = candidate
        if detail is not None and isinstance(detail, Mapping):
            active_chunk = _coerce_int(detail.get("chunk"))
            if active_chunk is not None:
                chunk_state["active"] = int(active_chunk)
            chunk_total_hint = _coerce_int(detail.get("chunks"))
            if chunk_total_hint is not None:
                chunk_state.setdefault("count", int(chunk_total_hint))

        if chunk_progress:
            progress_map: dict[str, Any] = dict(chunk_state.get("progress") or {})
            for index, payload in chunk_progress.items():
                entry = dict(payload)
                entry.setdefault("chunk", int(index))
                if chunk_count is not None:
                    entry.setdefault("chunks", int(chunk_count))
                progress_map[str(int(index))] = entry
            chunk_state["progress"] = progress_map

        if chunk_state:
            metadata["_chunks"] = chunk_state

        record.metadata = metadata
        record.processed_combinations = (
            int(processed) if processed is not None else None
        )
        record.total_combinations = int(total) if total is not None else None
        record.eta_seconds = float(eta_seconds) if eta_seconds is not None else None

    def _resolve_chunk_task_tracker(
        self, job_key: str | None, record: OptimizerJobEntity | None
    ) -> tuple[str | None, dict[int, _ChunkTaskState] | None]:
        if job_key and job_key in self._chunk_tasks:
            return job_key, self._chunk_tasks[job_key]
        if record is not None:
            for candidate in (record.id, record.legacy_job_id):
                if candidate and candidate in self._chunk_tasks:
                    return str(candidate), self._chunk_tasks[str(candidate)]
        return job_key, None

    def _update_chunk_task_state_unlocked(
        self,
        job_key: str | None,
        record: OptimizerJobEntity | None,
        chunk_index: int,
        *,
        status: str | None = None,
        combination_start: int | None = None,
        combination_end: int | None = None,
        combination_count: int | None = None,
        submitted_at: datetime | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        market_segment: str | None = None,
        chunk_id: str | None = None,
        attempts: int | None = None,
        error: str | None = None,
        clear_error: bool = False,
        error_timestamp: datetime | None = None,
    ) -> _ChunkTaskState | None:
        tracker_key, tracker = self._resolve_chunk_task_tracker(job_key, record)
        if tracker is None:
            if tracker_key:
                tracker = self._chunk_tasks.setdefault(str(tracker_key), {})
            else:
                return None
        state = tracker.get(int(chunk_index))
        if state is None:
            identifier = chunk_id or f"{tracker_key}-chunk-{chunk_index}"
            state = _ChunkTaskState(
                chunk_id=str(identifier),
                chunk_index=int(chunk_index),
            )
            tracker[int(chunk_index)] = state
        if status is not None:
            state.status = status
            if status == "queued":
                state.started_at = None
                state.completed_at = None
                state.duration_seconds = None
            elif status != "completed":
                state.completed_at = None
                state.duration_seconds = None
        if combination_start is not None:
            state.combination_start = int(combination_start)
        if combination_end is not None:
            state.combination_end = int(combination_end)
        if combination_count is not None:
            state.combination_count = int(combination_count)
        if submitted_at is not None:
            state.enqueued_at = submitted_at
        if started_at is not None:
            state.started_at = started_at
        elif status == "running" and state.started_at is None:
            state.started_at = datetime.now(timezone.utc)
        if completed_at is not None:
            state.completed_at = completed_at
            start_reference = state.started_at or submitted_at or state.enqueued_at
            if start_reference is not None:
                duration = (completed_at - start_reference).total_seconds()
                state.duration_seconds = max(duration, 0.0)
        if market_segment is not None:
            state.market_segment = market_segment
        if chunk_id is not None:
            state.chunk_id = str(chunk_id)
        if attempts is not None:
            state.attempts = max(0, int(attempts))
        if clear_error:
            state.last_error = None
            state.last_error_at = None
        if error is not None:
            state.last_error = str(error)
            state.last_error_at = error_timestamp or datetime.now(timezone.utc)
        if record is not None and isinstance(record.metadata, Mapping):
            record.metadata = self._write_chunk_task_metadata(record.metadata, state)
        return state

    async def _enqueue_chunk_tasks(
        self,
        record: OptimizerJobEntity,
        *,
        job_key: str,
        chunk_count: int,
        chunk_size: int,
    ) -> None:
        """Stream parameter combinations into chunked queue payloads."""

        combinations = self._iter_parameter_combinations(record.parameter_space)
        combination_index = 0
        segment_sequence = self._extract_market_segments(record.metadata)
        chunk_entries: list[
            tuple[int, list[Mapping[str, Any]], int, int, str | None]
        ] = []

        for chunk_index in range(1, chunk_count + 1):
            chunk_start = combination_index
            combinations_payload: list[Mapping[str, Any]] = []

            for _ in range(chunk_size):
                try:
                    combo = next(combinations)
                except StopIteration:
                    break
                combination_index += 1
                combination_payload: dict[str, Any] = {
                    "index": combination_index,
                    "parameters": dict(combo.parameters),
                }
                if combo.feature is not None:
                    combination_payload["feature"] = combo.feature
                combinations_payload.append(combination_payload)

            if not combinations_payload:
                break

            chunk_end = combination_index
            segment_id: str | None = None
            if 0 <= (chunk_index - 1) < len(segment_sequence):
                resolved = segment_sequence[chunk_index - 1]
                segment_id = resolved if resolved is None else str(resolved)
            chunk_entries.append(
                (chunk_index, combinations_payload, chunk_start, chunk_end, segment_id)
            )

        if not chunk_entries:
            return

        enqueue_time = datetime.now(timezone.utc)
        async with self._lock:
            for (
                chunk_index,
                combinations_payload,
                chunk_start,
                chunk_end,
                segment_id,
            ) in chunk_entries:
                chunk_identifier = f"{job_key}-chunk-{chunk_index}"
                self._update_chunk_task_state_unlocked(
                    job_key,
                    record,
                    chunk_index,
                    status="queued",
                    combination_start=chunk_start,
                    combination_end=chunk_end,
                    combination_count=len(combinations_payload),
                    submitted_at=enqueue_time,
                    market_segment=segment_id,
                    chunk_id=chunk_identifier,
                )
            self._jobs[job_key] = record
            metadata_snapshot = dict(record.metadata)

        tasks_to_enqueue: list[tuple[OptimizerTaskDefinition, str | None]] = []
        for (
            chunk_index,
            combinations_payload,
            chunk_start,
            chunk_end,
            segment_id,
        ) in chunk_entries:
            chunk_identifier = f"{job_key}-chunk-{chunk_index}"
            chunk_task = OptimizerTaskDefinition(
                id=job_key,
                strategy_id=record.strategy_id,
                objective=record.objective,
                metadata=dict(metadata_snapshot),
                parameter_space=record.parameter_space.copy(),
                plan_id=record.plan_id,
                legacy_job_id=record.legacy_job_id,
                chunk_id=chunk_identifier,
                chunk_index=chunk_index,
                chunk_count=chunk_count,
                combinations=combinations_payload,
                combination_start=chunk_start,
                combination_stop=chunk_end,
                combination_end=chunk_end,
                market_segment_id=segment_id,
            )
            message_id = f"{job_key}:chunk:{chunk_index}" if chunk_count > 1 else None
            tasks_to_enqueue.append((chunk_task, message_id))

        for chunk_task, message_id in tasks_to_enqueue:
            await self._queue.enqueue(chunk_task.to_payload(), message_id=message_id)

    @staticmethod
    def _iter_parameter_combinations(
        parameter_space: OptimizerParameterSpace,
    ) -> Iterator[ParameterCombination]:
        """Yield parameter combinations, ensuring at least one payload exists."""

        yielded = False
        for combination in parameter_space.iter_combinations():
            yielded = True
            yield combination
        if not yielded:
            yield ParameterCombination(feature=None, parameters={})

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
                    self._chunk_results.pop(str(key), None)
                    self._chunk_tasks.pop(str(key), None)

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
        job_key = task.id or task.legacy_job_id or task.job_id or ""
        async with self._lock:
            key = job_key or None
            record = self._jobs.get(key) if key is not None else None
            if record is None:
                LOGGER.warning("Received task for unknown job %s", key)
                return
            record.status = OptimizerJobStatus.RUNNING
            record.progress = 0.1
            record.updated_at = datetime.now(timezone.utc)
            if task.chunk_index is not None:
                chunk_idx = int(task.chunk_index)
                _tracker_key, tracker = self._resolve_chunk_task_tracker(
                    job_key, record
                )
                existing_state = tracker.get(chunk_idx) if tracker is not None else None
                combination_start = (
                    int(task.combination_start)
                    if task.combination_start is not None
                    else None
                )
                if combination_start is None:
                    combination_start = (
                        existing_state.combination_start
                        if existing_state is not None
                        else 0
                    )
                combination_end = None
                if task.combination_end is not None:
                    combination_end = int(task.combination_end)
                elif task.combination_stop is not None:
                    combination_end = int(task.combination_stop)
                elif combination_start is not None:
                    combination_end = combination_start + (
                        len(task.combinations) if task.combinations else 0
                    )
                attempts = (existing_state.attempts + 1) if existing_state else 1
                self._update_chunk_task_state_unlocked(
                    job_key,
                    record,
                    chunk_idx,
                    status="running",
                    combination_start=combination_start,
                    combination_end=combination_end,
                    combination_count=len(task.combinations) if task.combinations else None,
                    market_segment=(
                        str(task.market_segment_id)
                        if task.market_segment_id is not None
                        else None
                    ),
                    chunk_id=(
                        task.chunk_id
                        if task.chunk_id is not None
                        else f"{job_key}-chunk-{chunk_idx}"
                    ),
                    started_at=datetime.now(timezone.utc),
                    attempts=attempts,
                    clear_error=True,
                )
            if self._repository is not None:
                record = await self._repository.update(record)
                key = record.id or record.legacy_job_id
                if key:
                    self._jobs[key] = record
                    job_key = key

        await self._publish_progress(record)

        backend: BacktestExecutionBackend | None = None
        try:
            create_backend = getattr(self._engine, "create_execution_backend", None)
            if callable(create_backend):
                backend = create_backend()
        except Exception:  # pragma: no cover - defensive log
            LOGGER.exception("Failed to create execution backend; continuing with defaults.")
            backend = None

        try:
            reporter = _ServiceProgressReporter(
                self,
                job_key if job_key else None,
                chunk_index=task.chunk_index,
                chunk_count=task.chunk_count,
            )
            result = await self._engine.evaluate(task, reporter, backend=backend)
        except Exception as exc:  # pragma: no cover - exceptions propagated for nack
            if task.chunk_count or task.chunk_index is not None:
                await self._record_chunk_failure(
                    job_key if job_key else None,
                    record,
                    task,
                    message,
                    exc,
                )
                max_attempts = self.queue.settings.retry_policy.max_attempts
                if max_attempts > 0 and message.attempts >= max_attempts:
                    LOGGER.error(
                        "Chunk %s for job %s exhausted retries (%s attempts).",  # noqa: TRY400
                        task.chunk_index,
                        job_key,
                        message.attempts,
                    )
                    await self._mark_failed(job_key or "", str(exc))
            else:
                await self._mark_failed(job_key or "", str(exc))
            raise
        finally:
            if backend is not None:
                try:
                    backend.close()
                except Exception:  # pragma: no cover - defensive
                    LOGGER.exception("Failed to close execution backend.")

        if (task.chunk_count and task.chunk_count > 0) or task.combinations is not None:
            await self._record_chunk_result(job_key or "", task, result)
        else:
            await self._mark_completed(result)

    def create_worker(self) -> "OptimizerWorker":
        """Create an :class:`OptimizerWorker` bound to this service."""

        from .worker import OptimizerWorker

        return OptimizerWorker(
            self,
            concurrency=self.settings.worker_concurrency,
            poll_interval=self.settings.worker_poll_interval,
        )

    async def _record_chunk_result(
        self,
        job_id: str,
        task: OptimizerTaskDefinition,
        result: OptimizerJobResult,
    ) -> None:
        repository = self._repository
        chunk_index = task.chunk_index or 1
        chunk_count = task.chunk_count or 1
        if not job_id:
            job_id = result.id or result.legacy_job_id or ""
        if not job_id:
            LOGGER.warning("Chunk result received without a job identifier")
            return

        async with self._lock:
            record = self._jobs.get(job_id)
            if record is None and result.id:
                record = self._jobs.get(result.id)
                if record is not None:
                    job_id = result.id
            if record is None and result.legacy_job_id:
                record = self._jobs.get(result.legacy_job_id)
                if record is not None:
                    job_id = result.legacy_job_id
            if record is None:
                LOGGER.warning("Chunk result received for unknown job %s", job_id)
                return

            (
                job_id,
                metadata,
                progress_fraction,
                completed,
            ) = self._accumulate_chunk_result(
                job_id, record, chunk_index, chunk_count, result, task=task
            )
            record.metadata = metadata
            record.progress = max(record.progress, min(progress_fraction, 0.99))
            record.updated_at = datetime.now(timezone.utc)
            record_ref = record

        if repository is not None:
            updated = await repository.update(record_ref)
        else:
            updated = record_ref

        async with self._lock:
            key = updated.id or updated.legacy_job_id or job_id
            if key != job_id:
                accumulator = self._chunk_results.pop(job_id, None)
                if accumulator is not None:
                    self._chunk_results[key] = accumulator
                task_states = self._chunk_tasks.pop(job_id, None)
                if task_states is not None:
                    self._chunk_tasks[key] = task_states
            self._jobs[key] = updated
            job_id = key

        await self._publish_progress(updated)

        if completed:
            final_result = self._finalize_chunk_results(job_id)
            await self._mark_completed(final_result)

    async def _record_chunk_failure(
        self,
        job_key: str | None,
        record: OptimizerJobEntity | None,
        task: OptimizerTaskDefinition,
        message: QueueMessage,
        exc: Exception,
    ) -> None:
        chunk_index = task.chunk_index
        if chunk_index is None:
            return
        attempts = max(1, int(message.attempts))
        failure_time = datetime.now(timezone.utc)
        error_text = str(exc)
        max_attempts = self.queue.settings.retry_policy.max_attempts
        identifier = job_key or ""

        async with self._lock:
            key = identifier or None
            stored = self._jobs.get(key) if key is not None else None
            if stored is None and record is not None:
                key = record.id or record.legacy_job_id
                if key:
                    identifier = str(key)
                stored = record
            if stored is None:
                LOGGER.warning(
                    "Chunk failure recorded for unknown job %s chunk %s", identifier, chunk_index
                )
                return
            state = self._update_chunk_task_state_unlocked(
                identifier,
                stored,
                int(chunk_index),
                status="failed",
                completed_at=failure_time,
                attempts=attempts,
                error=error_text,
                error_timestamp=failure_time,
            )
            metadata = dict(stored.metadata)
            chunk_state = dict(metadata.get("_chunks") or {})
            failure_map: dict[str, Any] = dict(chunk_state.get("failures") or {})
            hint = "Chunk will be retried automatically until retry limit is reached."
            if max_attempts > 0 and attempts >= max_attempts:
                hint = (
                    "Retries exhausted for chunk; inspect optimizer worker logs and input parameters."
                )
            failure_entry: dict[str, Any] = {
                "message": error_text,
                "attempt": attempts,
                "timestamp": failure_time.isoformat(),
                "hint": hint,
            }
            if state is not None:
                failure_entry["attempts"] = state.attempts
            failure_map[str(int(chunk_index))] = failure_entry
            chunk_state["failures"] = failure_map
            chunk_state["last_failure"] = {
                "chunk": int(chunk_index),
                **failure_entry,
            }
            metadata["_chunks"] = chunk_state
            stored.metadata = metadata
            stored.updated_at = failure_time
            if identifier:
                self._jobs[identifier] = stored
            record_ref = stored

        LOGGER.warning(
            "Chunk %s for job %s failed on attempt %s: %s",  # noqa: TRY400
            chunk_index,
            identifier,
            attempts,
            error_text,
        )
        await self._publish_progress(record_ref)

    def _finalize_chunk_results(self, job_id: str) -> OptimizerJobResult:
        accumulator = self._chunk_results.pop(job_id, None)
        if accumulator is None or not accumulator.results:
            raise RuntimeError(f"No chunk results recorded for job {job_id}")
        (
            ordered,
            best,
            summary,
            horizons,
            top_combinations,
            _best_combination,
            combination_uris,
            samples,
            statistics,
        ) = self._summarize_chunk_results(accumulator)
        plan_id = accumulator.plan_id
        task_identifier = accumulator.task_id or best.id or best.legacy_job_id
        merged_uri: str | None = None
        if plan_id and task_identifier:
            try:
                merged_uri = combinations_store.merge_task_combination_chunks(
                    plan_id,
                    task_identifier,
                )
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to merge combination chunks for plan %s task %s",
                    plan_id,
                    task_identifier,
                )
        combinations_uri = merged_uri or next((uri for uri in combination_uris if uri), None)
        if merged_uri:
            combination_uris = [merged_uri]
        completed_at = max(result.completed_at for result in ordered)
        if statistics and "statistics" not in summary:
            summary["statistics"] = dict(statistics)
        return OptimizerJobResult(
            id=best.id,
            legacy_job_id=best.legacy_job_id,
            best_parameters=dict(best.best_parameters),
            summary=summary,
            horizons=horizons,
            combinations=top_combinations,
            combinations_uri=combinations_uri,
            samples=samples,
            completed_at=completed_at,
        )

    def _ensure_chunk_accumulator(
        self, job_id: str, record: OptimizerJobEntity
    ) -> tuple[str, _ChunkAccumulator]:
        accumulator = self._chunk_results.get(job_id)
        if accumulator is None and record.id and record.id in self._chunk_results:
            job_id = record.id
            accumulator = self._chunk_results[job_id]
        if (
            accumulator is None
            and record.legacy_job_id
            and record.legacy_job_id in self._chunk_results
        ):
            job_id = str(record.legacy_job_id)
            accumulator = self._chunk_results[job_id]
        if accumulator is None:
            accumulator = _ChunkAccumulator()
            self._chunk_results[job_id] = accumulator
        return job_id, accumulator

    def _summarize_chunk_results(
        self, accumulator: _ChunkAccumulator
    ) -> tuple[
        list[OptimizerJobResult],
        OptimizerJobResult,
        Mapping[str, Any],
        Mapping[str, Mapping[str, Any]],
        list[Mapping[str, Any]],
        Mapping[str, Any] | None,
        list[str],
        int,
        Mapping[str, Any],
    ]:
        ordered = accumulator.ordered_results()
        if not ordered:
            raise RuntimeError("chunk accumulator contains no results")
        best = self._select_best_chunk_result(ordered)
        summary = dict(self._merge_chunk_summaries(ordered, best))
        horizons = self._merge_chunk_horizons(ordered)
        combination_uris = accumulator.ordered_combination_uris()
        samples = sum(result.samples for result in ordered)
        objective: str | None = None
        for candidate in ordered:
            candidate_summary = candidate.summary if isinstance(candidate.summary, Mapping) else None
            if candidate_summary is not None:
                objective_value = candidate_summary.get("objective")
                if isinstance(objective_value, str):
                    objective = objective_value
                    break
        if isinstance(summary.get("objective"), str):
            objective = str(summary["objective"])
        limit = max(1, int(self.settings.topk_summary_limit))
        top_combinations = self._merge_chunk_top_combinations(
            ordered,
            limit=limit,
            objective=objective,
        )
        best_combination = _extract_best_combination(best)
        if top_combinations:
            summary["top_combinations"] = [dict(entry) for entry in top_combinations]
        if best_combination:
            summary["best_combination"] = dict(best_combination)
        statistics = _build_summary_statistics(summary, samples)
        return (
            ordered,
            best,
            summary,
            horizons,
            top_combinations,
            best_combination,
            combination_uris,
            samples,
            statistics,
        )

    def _accumulate_chunk_result(
        self,
        job_id: str,
        record: OptimizerJobEntity,
        chunk_index: int,
        chunk_count: int,
        result: OptimizerJobResult,
        *,
        task: OptimizerTaskDefinition | None = None,
    ) -> tuple[str, Mapping[str, Any], float, bool]:
        job_key, accumulator = self._ensure_chunk_accumulator(job_id, record)
        if record.plan_id:
            accumulator.plan_id = record.plan_id
        if job_key:
            accumulator.task_id = str(job_key)
        chunk_total = chunk_count or 0
        if chunk_total <= 0:
            metadata_chunks = record.metadata.get("_chunks") if isinstance(
                record.metadata, Mapping
            ) else None
            if isinstance(metadata_chunks, Mapping):
                existing_count = metadata_chunks.get("count")
                if isinstance(existing_count, (int, float)):
                    chunk_total = int(existing_count)
        accumulator.count = max(accumulator.count, chunk_total or accumulator.count, 1)
        accumulator.record(int(chunk_index), result)

        (
            ordered,
            best,
            summary,
            horizons,
            top_combinations,
            best_combination,
            combination_uris,
            samples,
            statistics,
        ) = self._summarize_chunk_results(accumulator)

        count = accumulator.count or chunk_total or len(ordered)
        count = max(1, int(count))
        completed_chunks = sorted(accumulator.results)

        completed_at = result.completed_at or datetime.now(timezone.utc)
        combination_start_value = (
            int(task.combination_start)
            if task and task.combination_start is not None
            else None
        )
        combination_end_value = None
        if task and task.combination_end is not None:
            combination_end_value = int(task.combination_end)
        elif task and task.combination_stop is not None:
            combination_end_value = int(task.combination_stop)
        market_segment_value = (
            str(task.market_segment_id)
            if task and task.market_segment_id is not None
            else None
        )
        chunk_identifier = task.chunk_id if task and task.chunk_id is not None else None
        state = self._update_chunk_task_state_unlocked(
            job_key,
            record,
            int(chunk_index),
            status="completed",
            combination_start=combination_start_value,
            combination_end=combination_end_value,
            combination_count=result.samples,
            completed_at=completed_at,
            market_segment=market_segment_value,
            chunk_id=chunk_identifier,
            clear_error=True,
        )
        if state is not None and state.combination_end < state.combination_start:
            state.combination_end = state.combination_start + result.samples
            record.metadata = self._write_chunk_task_metadata(record.metadata, state)
        metadata = dict(record.metadata)
        chunk_state = dict(metadata.get("_chunks") or {})
        chunk_state["count"] = count
        chunk_state["completed_chunks"] = completed_chunks
        chunk_state["completed"] = len(completed_chunks)
        chunk_state.setdefault("size", self.settings.chunk_max_combinations)
        failure_map = dict(chunk_state.get("failures") or {})
        failure_map.pop(str(int(chunk_index)), None)
        if failure_map:
            chunk_state["failures"] = failure_map
        elif "failures" in chunk_state:
            chunk_state.pop("failures", None)
        last_failure = chunk_state.get("last_failure")
        if isinstance(last_failure, Mapping) and last_failure.get("chunk") == int(chunk_index):
            chunk_state.pop("last_failure", None)

        results_payload = chunk_state.setdefault("results", {})
        chunk_payload: dict[str, Any] = {
            "best_parameters": dict(result.best_parameters),
            "summary": dict(result.summary or {}),
            "samples": result.samples,
            "completed_at": result.completed_at.isoformat(),
        }
        if result.horizons:
            chunk_payload["horizons"] = {
                str(horizon): dict(values)
                for horizon, values in result.horizons.items()
            }
        if result.combinations_uri:
            chunk_payload["combinations_uri"] = result.combinations_uri
        top_limit = max(1, int(self.settings.topk_summary_limit))
        chunk_top = _extract_top_combinations(result, top_limit)
        if chunk_top:
            chunk_payload["top_combinations"] = chunk_top
        if isinstance(result.summary, Mapping):
            chunk_statistics = _build_summary_statistics(result.summary, result.samples)
            if chunk_statistics:
                chunk_payload["statistics"] = dict(chunk_statistics)
        results_payload[str(chunk_index)] = chunk_payload

        staging: dict[str, Any] = {
            "best_parameters": dict(best.best_parameters),
            "summary": dict(summary),
            "samples": samples,
        }
        if horizons:
            staging["horizons"] = {
                str(horizon): dict(values)
                for horizon, values in horizons.items()
            }
        if top_combinations:
            staging["top_combinations"] = top_combinations
        if best_combination:
            staging["best_combination"] = dict(best_combination)
        if combination_uris:
            staging["combinations_uri"] = combination_uris
        if statistics:
            staging["statistics"] = dict(statistics)
        chunk_state["staging"] = staging

        metadata["_chunks"] = chunk_state
        record.metadata = metadata

        chunk_states = self._chunk_tasks.get(job_key, {})
        processed, total, chunk_progress_map, chunk_count_total = self._calculate_job_progress(
            job_key,
            record,
            None,
            chunk_states=chunk_states,
        )

        eta_seconds = self._estimate_eta_seconds(
            processed,
            total,
            chunk_states,
            chunk_progress_map,
        )

        fraction = record.progress
        if total:
            fraction = 0.0 if total <= 0 else float(processed) / float(total)
        fraction = max(0.0, min(float(fraction), 1.0))

        self._store_progress_metadata_unlocked(
            record,
            processed=processed,
            total=total,
            chunk_progress=chunk_progress_map,
            chunk_count=chunk_count_total,
            detail=None,
            progress_fraction=fraction,
            eta_seconds=eta_seconds,
        )
        metadata = dict(record.metadata)

        completed = len(accumulator.results) >= count
        return job_key, metadata, fraction, completed

    @staticmethod
    def _select_best_chunk_result(
        results: Sequence[OptimizerJobResult],
    ) -> OptimizerJobResult:
        def _score(result: OptimizerJobResult) -> float:
            summary = result.summary or {}
            for key in ("score", "best_score", "objective_score"):
                value = summary.get(key)
                if isinstance(value, (int, float)):
                    return float(value)
            return float(result.samples)

        return max(results, key=_score)

    @staticmethod
    def _merge_chunk_summaries(
        results: Sequence[OptimizerJobResult], best: OptimizerJobResult
    ) -> Mapping[str, Any]:
        summary: dict[str, Any] = {}
        accumulated: dict[str, float] = {}
        int_like: set[str] = set()

        for result in results:
            for key, value in (result.summary or {}).items():
                if key in {"top_combinations", "best_combination"}:
                    continue
                if _is_accumulated_key(key) and isinstance(value, (int, float)):
                    accumulated[key] = accumulated.get(key, 0.0) + float(value)
                    if isinstance(value, int):
                        int_like.add(key)
                elif key not in summary:
                    summary[key] = value

        for key, value in accumulated.items():
            if key in int_like and float(value).is_integer():
                summary[key] = int(value)
            else:
                summary[key] = value

        for key, value in (best.summary or {}).items():
            if key in {"top_combinations", "best_combination"}:
                continue
            if key in accumulated:
                continue
            summary[key] = value

        return summary

    @staticmethod
    def _merge_chunk_horizons(
        results: Sequence[OptimizerJobResult],
    ) -> Mapping[str, Mapping[str, Any]]:
        horizons: dict[str, dict[str, Any]] = {}
        for result in results:
            for horizon, values in (result.horizons or {}).items():
                store = horizons.setdefault(str(horizon), {})
                store.update(dict(values))
        return horizons

    def _merge_chunk_top_combinations(
        self,
        results: Sequence[OptimizerJobResult],
        *,
        limit: int,
        objective: str | None,
    ) -> list[Mapping[str, Any]]:
        if limit <= 0:
            return []
        ranked: list[tuple[float, int, Mapping[str, Any]]] = []
        prefers_lower = _objective_prefers_lower(objective)
        for chunk_index, result in enumerate(results):
            entries = _extract_top_combinations(result, limit)
            if not entries:
                continue
            for entry in entries:
                score_value = entry.get("score")
                numeric_score: float | None = None
                if isinstance(score_value, (int, float)):
                    numeric_score = float(score_value)
                sort_score = numeric_score
                if sort_score is None:
                    sort_score = math.inf if prefers_lower else -math.inf
                ranked.append((sort_score, chunk_index, entry))
        if not ranked:
            return []
        if prefers_lower:
            ranked.sort(key=lambda item: (item[0], item[1]))
        else:
            ranked.sort(key=lambda item: (-item[0], item[1]))
        merged: list[Mapping[str, Any]] = []
        for _, _, entry in ranked:
            merged.append(dict(entry))
            if len(merged) >= limit:
                break
        return merged

    async def _mark_completed(self, result: OptimizerJobResult) -> None:
        async with self._lock:
            record = self._jobs.get(result.id) or (
                self._jobs.get(result.legacy_job_id) if result.legacy_job_id else None
            )
            if record is None:
                LOGGER.warning("Result received for unknown job %s", result.id)
                return
            if record.id:
                self._chunk_results.pop(record.id, None)
                self._chunk_tasks.pop(record.id, None)
            if record.legacy_job_id:
                self._chunk_results.pop(record.legacy_job_id, None)
                self._chunk_tasks.pop(record.legacy_job_id, None)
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
        cleanup_plan_id: str | None = None
        cleanup_job_id: str | None = None
        removed_chunks = 0
        async with self._lock:
            self._chunk_tasks.pop(job_id, None)
            record = self._jobs.get(job_id)
            if record is None:
                LOGGER.warning("Failure recorded for unknown job %s", job_id)
                return
            self._chunk_results.pop(job_id, None)
            if record.id:
                self._chunk_results.pop(record.id, None)
                self._chunk_tasks.pop(record.id, None)
            if record.legacy_job_id:
                self._chunk_results.pop(record.legacy_job_id, None)
                self._chunk_tasks.pop(record.legacy_job_id, None)
            record.status = OptimizerJobStatus.FAILED
            record.progress = 1.0
            record.error = error
            record.updated_at = datetime.now(timezone.utc)
            cleanup_plan_id = record.plan_id
            cleanup_job_id = record.id or record.legacy_job_id or job_id
            if self._repository is not None:
                record = await self._repository.update(record)
                key = record.id or record.legacy_job_id
                if key:
                    self._jobs[key] = record
            snapshot = record.snapshot()

        if cleanup_plan_id and cleanup_job_id:
            try:
                removed_chunks = combinations_store.cleanup_task_chunk_files(
                    cleanup_plan_id,
                    cleanup_job_id,
                )
                if removed_chunks:
                    LOGGER.info(
                        "Removed %s temporary chunk files for failed job %s.",
                        removed_chunks,
                        cleanup_job_id,
                    )
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to cleanup temporary chunk files for failed job %s.",
                    cleanup_job_id,
                )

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
        detail: Mapping[str, object] | None = None,
        *,
        raw_progress: float | None = None,
    ) -> None:
        repository = self._repository
        async with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                LOGGER.warning("Progress update for unknown job %s", job_id)
                return

            _, tracker = self._resolve_chunk_task_tracker(job_id, record)
            chunk_states = dict(tracker or {})
            processed, total, chunk_progress_map, chunk_count_total = self._calculate_job_progress(
                job_id,
                record,
                detail,
            )

            progress_fraction = record.progress
            if total:
                progress_fraction = 0.0 if total <= 0 else float(processed) / float(total)
            elif raw_progress is not None:
                progress_fraction = max(0.0, min(float(raw_progress), 1.0))

            progress_fraction = max(0.0, min(float(progress_fraction), 1.0))
            if record.status not in {
                OptimizerJobStatus.COMPLETED,
                OptimizerJobStatus.FAILED,
            } and progress_fraction >= 1.0:
                progress_fraction = 0.99
            if progress_fraction < record.progress:
                progress_fraction = record.progress

            eta_seconds = self._estimate_eta_seconds(
                processed,
                total,
                chunk_states,
                chunk_progress_map,
            )

            record.progress = progress_fraction
            record.updated_at = datetime.now(timezone.utc)
            self._store_progress_metadata_unlocked(
                record,
                processed=processed,
                total=total,
                chunk_progress=chunk_progress_map,
                chunk_count=chunk_count_total,
                detail=detail,
                progress_fraction=progress_fraction,
                eta_seconds=eta_seconds,
            )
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
        if record.processed_combinations is not None:
            payload["processed_combinations"] = int(record.processed_combinations)
        if record.total_combinations is not None:
            payload["total_combinations"] = int(record.total_combinations)
        if record.eta_seconds is not None:
            payload["eta_seconds"] = float(record.eta_seconds)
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
        if snapshot.processed_combinations is not None:
            payload["processed_combinations"] = int(snapshot.processed_combinations)
        if snapshot.total_combinations is not None:
            payload["total_combinations"] = int(snapshot.total_combinations)
        if snapshot.eta_seconds is not None:
            payload["eta_seconds"] = float(snapshot.eta_seconds)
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

    def __init__(
        self,
        service: "OptimizerService",
        job_id: str | None,
        *,
        chunk_index: int | None = None,
        chunk_count: int | None = None,
    ) -> None:
        self._service = service
        self._job_id = job_id
        self._chunk_index = chunk_index
        self._chunk_count = chunk_count

    async def report(
        self, progress: float, detail: Mapping[str, object] | None = None
    ) -> None:
        if self._job_id is None:
            return
        detail_payload: Mapping[str, object] | None = detail
        merged: dict[str, object] | None = None
        if self._chunk_index is not None or self._chunk_count is not None:
            merged = dict(detail or {})
            if self._chunk_index is not None:
                merged.setdefault("chunk", int(self._chunk_index))
            if self._chunk_count is not None:
                merged.setdefault("chunks", int(self._chunk_count))
            detail_payload = merged
        await self._service._update_progress(
            self._job_id,
            detail_payload,
            raw_progress=progress,
        )
