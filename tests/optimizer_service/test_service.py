import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Mapping

import pytest

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.optimizer_service import (
    OptimizerJobRequest,
    OptimizerJobStatus,
    OptimizerService,
    OptimizerServiceSettings,
)
from src.optimizer_service import combinations_store
from src.queue_manager.settings import QueueSettings, RetryPolicy
from src.optimizer_service.models import (
    OptimizerJobEntity,
    OptimizerJobResult,
    OptimizerJobSnapshot,
    OptimizerParameterSpace,
)
from src.optimizer_service.plan_store import OptimizerPlanStore
from src.optimizer_service.routes.optimize import (
    _SIMULATOR_STRATEGY_ID,
    run_plan,
)
from src.optimizer_service.repository import OPTIMIZER_JOBS_SCHEMA, OptimizerJobRepository
from src.optimizer_service.routes.optimize import run_plan
from src.optimizer_service.service import OptimizerEngine
from starlette.requests import Request


@pytest.fixture
def anyio_backend():
    return "asyncio"


class StubPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def publish(self, channel: str, message):
        self.messages.append((channel, dict(message)))
        return 1


class StubEngine(OptimizerEngine):
    def __init__(self) -> None:
        self.invocations: list[str] = []
        self.reported: list[float] = []

    async def evaluate(self, task, reporter=None, *, backend=None):
        self.invocations.append(task.id)
        combinations = list(task.iter_parameter_combinations())
        combo_count = len(combinations) or 1
        if reporter is not None:
            await reporter.report(
                0.0,
                {
                    "stage": "backtest",
                    "evaluated": combo_count,
                    "total": combo_count,
                },
            )
            self.reported.append(float(combo_count))
        best_parameters: Mapping[str, object]
        if combinations:
            best_parameters = dict(combinations[0].parameters)
        else:
            best_parameters = dict(task.parameter_space.first_parameters())
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters=best_parameters,
            summary={
                "score": 42,
                "objective": task.objective,
                "evaluations": combo_count,
            },
            horizons={},
            samples=combo_count,
            completed_at=datetime.now(timezone.utc),
        )


class RecordingRepository:
    def __init__(self) -> None:
        self.created: list[OptimizerJobSnapshot] = []
        self.updated: list[OptimizerJobSnapshot] = []
        self._counter = 0

    async def create(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        self._counter += 1
        if record.id is None:
            record.id = f"job-{self._counter}"
        self.created.append(record.snapshot())
        return record

    async def update(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        self.updated.append(record.snapshot())
        return record

    async def list_jobs(self) -> list[OptimizerJobEntity]:
        return []

class InMemoryPlanRepository:
    def __init__(self) -> None:
        self.plans: dict[str, object] = {}
        self._counter = 0

    async def list_plans(self):
        return list(self.plans.values())

    async def create(self, plan):
        self._counter += 1
        plan.id = str(self._counter)
        self.plans[plan.id] = plan
        return plan

    async def update(self, plan):
        self.plans[plan.id] = plan
        return plan

    async def delete(self, plan_id: str) -> bool:
        return self.plans.pop(plan_id, None) is not None


@pytest.mark.anyio("asyncio")
async def test_submit_job_without_plan_id_is_rejected() -> None:
    settings = OptimizerServiceSettings()
    service = OptimizerService(settings=settings)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1]},
            features={},
        ),
        metadata={"window": 10},
    )

    with pytest.raises(ValueError, match="plan_id is required"):
        await service.submit_job(request)


@pytest.mark.anyio("asyncio")
async def test_submit_job_enqueues_task() -> None:
    settings = OptimizerServiceSettings()
    service = OptimizerService(settings=settings)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1, 0.2], "beta": [1, 2, 3]},
            features={},
        ),
        metadata={"window": 20},
        plan_id="plan-basic",
    )

    snapshot = await service.submit_job(request)

    assert snapshot.status is OptimizerJobStatus.PENDING
    assert snapshot.plan_id == "plan-basic"
    assert service.queue.size() == 1

    message = await service.queue.dequeue()
    assert message.payload["id"] == snapshot.id
    assert message.payload["job_id"] == snapshot.id
    assert message.payload["plan_id"] == "plan-basic"
    assert message.payload["metadata"]["plan_id"] == "plan-basic"
    await service.queue.ack(message.id)


@pytest.mark.anyio("asyncio")
async def test_submit_job_chunks_large_parameter_space() -> None:
    settings = OptimizerServiceSettings(
        chunk_combination_threshold=1, chunk_max_combinations=2
    )
    service = OptimizerService(settings=settings)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1, 0.2, 0.3]},
            features={},
        ),
        metadata={"window": 25},
        plan_id="plan-chunk",
    )

    snapshot = await service.submit_job(request)

    assert "_chunks" in snapshot.metadata
    chunk_info = snapshot.metadata["_chunks"]
    assert chunk_info["count"] == 2
    assert chunk_info["total_combinations"] == 3

    assert service.queue.size() == 2
    payloads: list[Mapping[str, object]] = []
    for _ in range(2):
        message = await service.queue.dequeue()
        payloads.append(dict(message.payload))
        await service.queue.ack(message.id)

    chunk_indices = {payload.get("chunk_index") for payload in payloads}
    assert chunk_indices == {1, 2}
    for payload in payloads:
        assert payload["chunk_count"] == 2
        assert len(payload.get("combinations", [])) <= 2
        assert payload.get("combination_start") is not None
        assert payload.get("combination_stop") is not None
        assert payload.get("combination_end") == payload.get("combination_stop")
        assert payload.get("chunk_id")
        assert payload.get("metadata", {}).get("_chunks", {}).get("count") == 2
        tasks_meta = (
            payload.get("metadata", {})
            .get("_chunks", {})
            .get("tasks", {})
        )
        chunk_key = str(payload.get("chunk_index"))
        assert chunk_key in tasks_meta
        task_entry = tasks_meta[chunk_key]
        assert task_entry.get("status") == "queued"
        assert task_entry.get("combination_start") == payload.get("combination_start")
        assert task_entry.get("combination_end") == payload.get("combination_end")
        assert task_entry.get("combination_count") == len(payload.get("combinations", []))
        assert "submitted_at" in task_entry
        assert task_entry.get("attempts") == 0
        assert task_entry.get("last_error") is None
        assert "last_error_at" not in task_entry


class ChunkingEngine(OptimizerEngine):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def evaluate(self, task, reporter=None, *, backend=None):
        self.calls.append(task.id)
        combinations = list(task.iter_parameter_combinations())
        chunk_index = task.chunk_index or 1
        if reporter is not None:
            await reporter.report(
                0.0,
                {
                    "evaluated": len(combinations),
                    "chunk_total": len(combinations),
                },
            )
        summary = {
            "score": float(chunk_index),
            "tested_combinations": len(combinations),
            "successful_combinations": len(combinations),
        }
        combination_entries = [
            {
                "index": (task.combination_start or 0) + position,
                "parameters": dict(combo.parameters),
                "chunk": chunk_index,
            }
            for position, combo in enumerate(combinations, start=1)
        ]
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters={"chunk": chunk_index},
            summary=summary,
            combinations=combination_entries,
            samples=len(combinations),
            completed_at=datetime.now(timezone.utc) + timedelta(seconds=chunk_index),
        )


class ProgressiveChunkEngine(OptimizerEngine):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def evaluate(self, task, reporter=None, *, backend=None):
        chunk_index = task.chunk_index or 1
        self.calls.append(f"{task.id}:{chunk_index}")
        combinations = list(task.iter_parameter_combinations())
        total = len(combinations)
        if reporter is not None:
            for count in range(1, total + 1):
                await reporter.report(
                    0.0,
                    {
                        "evaluated": count,
                        "chunk_total": total,
                    },
                )
        summary = {
            "score": float(chunk_index),
            "tested_combinations": total,
            "successful_combinations": total,
        }
        combination_entries = [
            {
                "index": (task.combination_start or 0) + position,
                "parameters": dict(combo.parameters),
                "chunk": chunk_index,
            }
            for position, combo in enumerate(combinations, start=1)
        ]
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters={"chunk": chunk_index},
            summary=summary,
            combinations=combination_entries,
            samples=total,
            completed_at=datetime.now(timezone.utc) + timedelta(milliseconds=chunk_index),
        )


class UriRecordingChunkEngine(OptimizerEngine):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def evaluate(self, task, reporter=None, *, backend=None):
        chunk_index = task.chunk_index or 1
        self.calls.append(f"{task.id}:{chunk_index}")
        combinations = list(task.combinations or [])
        if not combinations:
            combinations = [
                {
                    "index": 1,
                    "parameters": {"alpha": 0.1 * chunk_index},
                }
            ]
        score = 1.0 + 0.1 * chunk_index
        top_entries = [
            {
                "index": entry.get("index", position),
                "parameters": dict(entry.get("parameters", {})),
                "score": score,
            }
            for position, entry in enumerate(combinations, start=1)
        ]
        summary = {
            "score": score,
            "objective": task.objective,
            "top_combinations": top_entries,
        }
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters={"chunk": chunk_index},
            summary=summary,
            combinations=[dict(entry) for entry in top_entries],
            combinations_uri=f"file://chunk-{chunk_index}.parquet",
            samples=len(combinations),
            completed_at=datetime.now(timezone.utc) + timedelta(seconds=chunk_index),
        )


class FailOnceChunkEngine(OptimizerEngine):
    def __init__(self, *, fail_chunk: int = 1) -> None:
        self.fail_chunk = fail_chunk
        self.attempts: dict[tuple[str | None, int], int] = {}

    async def evaluate(self, task, reporter=None, *, backend=None):
        chunk_index = task.chunk_index or 1
        key = (task.id, chunk_index)
        attempt = self.attempts.get(key, 0) + 1
        self.attempts[key] = attempt
        combinations = list(task.iter_parameter_combinations())
        total = len(combinations)
        if reporter is not None:
            await reporter.report(
                0.0,
                {
                    "attempt": attempt,
                    "evaluated": min(max(0, attempt - 1), total),
                    "chunk_total": total,
                    "chunk": chunk_index,
                },
            )
        if chunk_index == self.fail_chunk and attempt == 1:
            raise RuntimeError(f"synthetic failure for chunk {chunk_index}")
        summary = {
            "score": float(chunk_index),
            "attempt": attempt,
        }
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters={"chunk": chunk_index, "attempt": attempt},
            summary=summary,
            combinations=[
                {
                    "index": (task.combination_start or 0) + position,
                    "parameters": dict(combo.parameters),
                    "chunk": chunk_index,
                }
                for position, combo in enumerate(combinations, start=1)
            ],
            samples=len(combinations),
            completed_at=datetime.now(timezone.utc) + timedelta(milliseconds=chunk_index),
        )


class AlwaysFailChunkEngine(OptimizerEngine):
    def __init__(self, *, fail_chunk: int = 1) -> None:
        self.fail_chunk = fail_chunk
        self.attempts: dict[tuple[str | None, int], int] = {}

    async def evaluate(self, task, reporter=None, *, backend=None):
        chunk_index = task.chunk_index or 1
        key = (task.id, chunk_index)
        attempt = self.attempts.get(key, 0) + 1
        self.attempts[key] = attempt
        if reporter is not None:
            await reporter.report(
                0.0,
                {
                    "attempt": attempt,
                    "evaluated": 0,
                    "chunk_total": 0,
                    "chunk": chunk_index,
                },
            )
        if chunk_index == self.fail_chunk:
            raise RuntimeError(f"permanent failure for chunk {chunk_index}")
        raise RuntimeError("unexpected chunk executed")


@pytest.mark.anyio("asyncio")
async def test_chunked_job_requires_all_chunks_before_completion() -> None:
    engine = ChunkingEngine()
    settings = OptimizerServiceSettings(
        chunk_combination_threshold=1, chunk_max_combinations=2
    )
    service = OptimizerService(settings=settings, engine=engine)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1, 0.2, 0.3, 0.4]},
            features={},
        ),
        metadata={"window": 30},
        plan_id="plan-progress",
    )

    snapshot = await service.submit_job(request)

    first = await service.queue.dequeue()
    await service.handle_queue_message(first)
    await service.queue.ack(first.id)

    interim = await service.get_job(snapshot.id)
    assert interim is not None
    assert interim.status is OptimizerJobStatus.RUNNING
    chunk_meta = interim.metadata.get("_chunks", {})
    assert chunk_meta.get("completed") == 1
    progress_detail = interim.metadata.get("_last_progress")
    assert isinstance(progress_detail, Mapping)
    assert progress_detail.get("chunk") == 1
    assert progress_detail.get("chunks") == 2
    assert progress_detail.get("processed") == 2
    assert progress_detail.get("total") == 4
    progress_state = interim.metadata.get("_progress")
    assert isinstance(progress_state, Mapping)
    assert progress_state.get("processed") == 2
    assert progress_state.get("total") == 4
    progress_map = chunk_meta.get("progress", {})
    first_progress = progress_map.get("1", {})
    assert first_progress.get("chunk") == 1
    assert first_progress.get("processed") == 2
    assert first_progress.get("total") == 2
    staging = chunk_meta.get("staging")
    assert isinstance(staging, Mapping)
    assert staging.get("samples") == 2
    assert staging.get("summary", {}).get("tested_combinations") == 2
    results_meta = chunk_meta.get("results", {})
    assert results_meta.get("1", {}).get("samples") == 2

    second = await service.queue.dequeue()
    await service.handle_queue_message(second)
    await service.queue.ack(second.id)

    completed = await service.get_job(snapshot.id)
    assert completed is not None
    assert completed.status is OptimizerJobStatus.COMPLETED
    assert completed.result is not None
    assert completed.result.best_parameters == {"chunk": 2}
    assert completed.result.summary["tested_combinations"] == 4
    assert completed.result.summary["successful_combinations"] == 4
    assert completed.result.summary["score"] == pytest.approx(2.0)
    assert completed.result.samples == 4
    assert len(completed.result.combinations) == 4
    top_summary = completed.result.summary.get("top_combinations", [])
    assert isinstance(top_summary, list)
    assert len(top_summary) == 4
    chunk_meta = completed.metadata.get("_chunks", {})
    assert chunk_meta.get("completed") == 2
    progress_map = chunk_meta.get("progress", {})
    assert progress_map.get("1", {}).get("processed") == 2
    assert progress_map.get("1", {}).get("total") == 2
    assert progress_map.get("2", {}).get("processed") == 2
    assert progress_map.get("2", {}).get("total") == 2
    progress_state = completed.metadata.get("_progress")
    assert isinstance(progress_state, Mapping)
    assert progress_state.get("processed") == 4
    assert progress_state.get("total") == 4
    staging = chunk_meta.get("staging", {})
    assert staging.get("summary", {}).get("tested_combinations") == 4
    assert len(staging.get("top_combinations", [])) == 4
    assert "_last_progress" not in completed.metadata
    assert service.queue.size() == 0


@pytest.mark.anyio("asyncio")
async def test_chunk_metadata_persisted_to_repository() -> None:
    engine = ChunkingEngine()
    repository = RecordingRepository()
    settings = OptimizerServiceSettings(
        chunk_combination_threshold=1, chunk_max_combinations=2
    )
    service = OptimizerService(
        settings=settings, engine=engine, repository=repository
    )
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1, 0.2, 0.3, 0.4]},
            features={},
        ),
        metadata={"window": 30},
        plan_id="plan-progress",
    )

    await service.submit_job(request)

    first = await service.queue.dequeue()
    await service.handle_queue_message(first)
    await service.queue.ack(first.id)

    assert repository.updated, "expected repository to persist chunk metadata"
    stored = repository.updated[-1]
    assert stored.status is OptimizerJobStatus.RUNNING
    chunk_meta = stored.metadata.get("_chunks", {})
    assert chunk_meta.get("completed") == 1
    progress_entry = chunk_meta.get("progress", {}).get("1", {})
    assert progress_entry.get("chunk") == 1
    assert progress_entry.get("processed") == 2
    assert progress_entry.get("total") == 2
    progress_state = stored.metadata.get("_progress")
    assert isinstance(progress_state, Mapping)
    assert progress_state.get("processed") == 2
    assert progress_state.get("total") == 4
    staging = chunk_meta.get("staging", {})
    assert staging.get("summary", {}).get("tested_combinations") == 2
    assert chunk_meta.get("results", {}).get("1", {}).get("samples") == 2


@pytest.mark.anyio("asyncio")
async def test_chunk_progress_reflects_combination_completion() -> None:
    engine = ProgressiveChunkEngine()
    settings = OptimizerServiceSettings(
        chunk_combination_threshold=1,
        chunk_max_combinations=2,
    )
    service = OptimizerService(settings=settings, engine=engine)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]},
            features={},
        ),
        metadata={"window": 30},
        plan_id="plan-progress",
    )

    snapshot = await service.submit_job(request)

    first = await service.queue.dequeue()
    await service.handle_queue_message(first)
    await service.queue.ack(first.id)

    state_one = await service.get_job(snapshot.id)
    assert state_one is not None
    progress_state = state_one.metadata.get("_progress", {})
    assert progress_state.get("processed") == 2
    assert progress_state.get("total") == 6
    assert 0.0 < state_one.progress < 1.0

    second = await service.queue.dequeue()
    await service.handle_queue_message(second)
    await service.queue.ack(second.id)

    state_two = await service.get_job(snapshot.id)
    assert state_two is not None
    progress_two = state_two.metadata.get("_progress", {})
    assert progress_two.get("processed") == 4
    assert progress_two.get("total") == 6
    assert state_two.progress > state_one.progress

    third = await service.queue.dequeue()
    await service.handle_queue_message(third)
    await service.queue.ack(third.id)

    final_state = await service.get_job(snapshot.id)
    assert final_state is not None
    assert final_state.status is OptimizerJobStatus.COMPLETED
    progress_final = final_state.metadata.get("_progress", {})
    assert progress_final.get("processed") == 6
    assert progress_final.get("total") == 6
    assert final_state.progress == 1.0


@pytest.mark.anyio("asyncio")
async def test_worker_processes_job_and_publishes_progress() -> None:
    settings = OptimizerServiceSettings(publish_progress=True, publish_results=True)
    publisher = StubPublisher()
    engine = StubEngine()
    service = OptimizerService(settings=settings, engine=engine, publisher=publisher)
    worker = service.create_worker()

    request = OptimizerJobRequest(
        strategy_id="momentum",
        parameter_space=OptimizerParameterSpace(
            base={"threshold": [1, 2, 3]},
            features={},
        ),
        metadata={"lookback": 50},
        plan_id="plan-progress",
    )

    snapshot = await service.submit_job(request)
    await worker.start()

    async def wait_for_completion(job_id: str, timeout: float = 2.0) -> None:
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            current = await service.get_job(job_id)
            if current and current.status is OptimizerJobStatus.COMPLETED:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("job did not complete in time")

    try:
        await wait_for_completion(snapshot.id)
    finally:
        await worker.stop()

    completed = await service.get_job(snapshot.id)
    assert completed is not None
    assert completed.status is OptimizerJobStatus.COMPLETED
    assert completed.result is not None
    assert engine.invocations == [snapshot.id]

    channels = {channel for channel, _ in publisher.messages}
    assert settings.progress_channel in channels
    assert settings.result_channel in channels
    assert any(
        message[1]["plan_id"] == "plan-progress" for message in publisher.messages
    )
    assert any(
        message[1]["progress"] > 0.5
        for message in publisher.messages
        if message[0] == settings.progress_channel
    )


@pytest.mark.anyio("asyncio")
async def test_chunk_metadata_slimming_includes_combination_uris() -> None:
    engine = UriRecordingChunkEngine()
    settings = OptimizerServiceSettings(
        chunk_combination_threshold=1,
        chunk_max_combinations=1,
        topk_summary_limit=5,
    )
    service = OptimizerService(settings=settings, engine=engine)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1, 0.2]},
            features={},
        ),
        metadata={"window": 15},
        plan_id="plan-slim",
    )

    snapshot = await service.submit_job(request)

    while service.queue.size():
        message = await service.queue.dequeue()
        await service.handle_queue_message(message)
        await service.queue.ack(message.id)

    completed = await service.get_job(snapshot.id)
    assert completed is not None
    assert completed.status is OptimizerJobStatus.COMPLETED
    assert completed.result is not None

    chunk_meta = completed.metadata.get("_chunks", {})
    results_map = chunk_meta.get("results", {})
    assert isinstance(results_map, Mapping)
    assert set(results_map.keys()) == {"1", "2"}
    first_result = results_map.get("1")
    second_result = results_map.get("2")
    assert isinstance(first_result, Mapping)
    assert isinstance(second_result, Mapping)
    assert "combinations" not in first_result
    assert "combinations" not in second_result
    assert first_result.get("combinations_uri") == "file://chunk-1.parquet"
    assert second_result.get("combinations_uri") == "file://chunk-2.parquet"

    staging = chunk_meta.get("staging", {})
    assert isinstance(staging, Mapping)
    assert staging.get("combinations_uri") == [
        "file://chunk-1.parquet",
        "file://chunk-2.parquet",
    ]

    summary_top = completed.result.summary.get("top_combinations")
    assert isinstance(summary_top, list)
    assert len(summary_top) == 2
    assert all("score" in entry for entry in summary_top)
    assert completed.result.combinations_uri == "file://chunk-1.parquet"


class CompletingEngine(OptimizerEngine):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def evaluate(self, task, reporter=None, *, backend=None):
        if reporter is not None:
            await reporter.report(
                0.0,
                {
                    "evaluated": 2,
                    "total": 2,
                },
            )
        self.calls.append(task.id)
        combinations = [
            {
                "index": 1,
                "feature": None,
                "parameters": {"alpha": 0.1},
                "metrics": {
                    "sharpe_ratio": 1.2,
                    "max_drawdown": -0.05,
                    "total_return": 0.3,
                },
                "score": 1.2,
            },
            {
                "index": 2,
                "feature": None,
                "parameters": {"alpha": 0.2},
                "metrics": {
                    "sharpe_ratio": 1.1,
                    "max_drawdown": -0.08,
                    "total_return": 0.25,
                },
                "score": 1.1,
            },
        ]
        summary = {
            "sharpe_ratio": 1.2,
            "max_drawdown": -0.05,
            "best_score": 1.2,
            "combination_count": 2,
        }
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters={"alpha": 0.1},
            summary=summary,
            horizons={},
            combinations=combinations,
            samples=2,
            completed_at=datetime.now(timezone.utc) + timedelta(seconds=1),
        )


@pytest.mark.anyio("asyncio")
async def test_run_plan_enqueues_job_and_updates_report() -> None:
    repository = InMemoryPlanRepository()
    store = OptimizerPlanStore(repository)
    await store.startup()
    plan = await store.create_plan(
        {
            "name": "Test Plan",
            "strategy": "mean-reversion",
            "symbol": "ES",
            "parameters": {
                "base": {"alpha": [0.1, 0.2]},
                "features": {},
                "objective": "sharpe",
            },
        }
    )

    settings = OptimizerServiceSettings(publish_progress=False, publish_results=False)
    engine = CompletingEngine()
    service = OptimizerService(settings=settings, engine=engine)
    service.add_job_result_handler(store.handle_job_result)

    scope = {
        "type": "http",
        "app": SimpleNamespace(
            state=SimpleNamespace(
                optimizer_plan_store=store,
                optimizer_service=service,
            )
        ),
        "headers": [],
    }
    request = Request(scope)

    response = await run_plan(plan.id, request)
    assert response.report.job_id is not None

    message = await service.queue.dequeue()
    assert message.payload["id"] == response.report.job_id
    assert message.payload["plan_id"] == plan.id
    assert message.payload["metadata"]["plan_id"] == plan.id

    await service.handle_queue_message(message)
    await service.queue.ack(message.id)

    reports = await store.list_reports(plan.id)
    assert reports[0].state == "completed"
    assert reports[0].report is not None


@pytest.mark.anyio("asyncio")
async def test_run_plan_without_strategy_uses_default_identifier() -> None:
    repository = InMemoryPlanRepository()
    store = OptimizerPlanStore(repository)
    await store.startup()
    plan = await store.create_plan(
        {
            "name": "Fallback Plan",
            "symbol": "CL",
            "parameters": {
                "base": {"window": [10, 20]},
                "features": {},
            },
        }
    )

    settings = OptimizerServiceSettings(publish_progress=False, publish_results=False)
    engine = CompletingEngine()
    service = OptimizerService(settings=settings, engine=engine)
    service.add_job_result_handler(store.handle_job_result)

    scope = {
        "type": "http",
        "app": SimpleNamespace(
            state=SimpleNamespace(
                optimizer_plan_store=store,
                optimizer_service=service,
            )
        ),
        "headers": [],
    }
    request = Request(scope)

    response = await run_plan(plan.id, request)
    assert response.report.job_id is not None

    message = await service.queue.dequeue()
    assert message.payload["strategy_id"] == _SIMULATOR_STRATEGY_ID
    assert message.payload["metadata"]["strategy"] == _SIMULATOR_STRATEGY_ID
    assert message.payload["plan_id"] == plan.id

    await service.handle_queue_message(message)
    await service.queue.ack(message.id)

    reports = await store.list_reports(plan.id)
    assert reports[0].state == "completed"
    summary = reports[0].report["summary"]
    assert summary["best_sharpe"] == pytest.approx(1.2)
    assert summary["successful_combinations"] == 2
    assert reports[0].runtime["actual_total_combinations"] == 2
    assert reports[0].runtime["tests_per_second"] > 0
    assert len(reports[0].report["top_combinations"]) == 2
    assert reports[0].report["results"] == reports[0].report["top_combinations"]


@pytest.mark.anyio("asyncio")
async def test_service_startup_restores_plan_identifier() -> None:
    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)

    async with engine.begin() as session:
        await session.execute(OPTIMIZER_JOBS_SCHEMA)

    repository = OptimizerJobRepository(engine.session_factory())
    settings = OptimizerServiceSettings()
    service = OptimizerService(settings=settings, repository=repository)

    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(base={"alpha": [0.1]}, features={}),
        metadata={"plan_id": "plan-xyz"},
        plan_id="plan-xyz",
    )

    snapshot = await service.submit_job(request)
    await service.shutdown()

    restored = OptimizerService(settings=settings, repository=repository)
    await restored.startup()

    reloaded = await restored.get_job(snapshot.id)
    assert reloaded is not None
    assert reloaded.plan_id == "plan-xyz"

    await engine.dispose()


@pytest.mark.anyio("asyncio")
async def test_delete_job_removes_snapshot_and_plan_report() -> None:
    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)

    async with engine.begin() as session:
        await session.execute(OPTIMIZER_JOBS_SCHEMA)

    repository = OptimizerJobRepository(engine.session_factory())
    plan_repository = InMemoryPlanRepository()
    plan_store = OptimizerPlanStore(plan_repository)
    await plan_store.startup()

    plan = await plan_store.create_plan({"name": "Plan", "symbol": "ES", "algorithm": "grid"})

    settings = OptimizerServiceSettings()
    service = OptimizerService(
        settings=settings,
        repository=repository,
        plan_store=plan_store,
    )

    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(base={"alpha": [0.1]}, features={}),
        metadata={"plan_id": plan.id},
        plan_id=plan.id,
    )

    snapshot = await service.submit_job(request)
    await plan_store.run_plan(plan.id, job_id=snapshot.id, parameter_space=request.parameter_space)

    deleted = await service.delete_job(snapshot.id)
    assert deleted is True
    assert await service.get_job(snapshot.id) is None
    assert await repository.get(snapshot.id) is None

    reports = await plan_store.list_reports(plan.id)
    assert reports[0].state == "deleted"

    await engine.dispose()


@pytest.mark.anyio("asyncio")
async def test_delete_job_supports_legacy_identifier() -> None:
    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)

    async with engine.begin() as session:
        await session.execute(OPTIMIZER_JOBS_SCHEMA)

    repository = OptimizerJobRepository(engine.session_factory())
    plan_repository = InMemoryPlanRepository()
    plan_store = OptimizerPlanStore(plan_repository)
    await plan_store.startup()

    plan = await plan_store.create_plan({"name": "Plan", "symbol": "ES", "algorithm": "grid"})

    service = OptimizerService(
        settings=OptimizerServiceSettings(),
        repository=repository,
        plan_store=plan_store,
    )

    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(base={"alpha": [0.1]}, features={}),
        metadata={"plan_id": plan.id},
        plan_id=plan.id,
        job_id="legacy-123",
    )

    snapshot = await service.submit_job(request)
    await plan_store.run_plan(plan.id, job_id=snapshot.id, parameter_space=request.parameter_space)

    deleted = await service.delete_job("legacy-123")
    assert deleted is True
    assert await repository.get(snapshot.id) is None

    await engine.dispose()


@pytest.mark.anyio("asyncio")
async def test_delete_job_running_job_is_rejected() -> None:
    service = OptimizerService(settings=OptimizerServiceSettings())

    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(base={"alpha": [0.1]}, features={}),
        metadata={"plan_id": "plan-running"},
        plan_id="plan-running",
    )

    snapshot = await service.submit_job(request)

    async with service._lock:  # type: ignore[attr-defined]
        record = service._jobs[snapshot.id]  # type: ignore[attr-defined]
        record.status = OptimizerJobStatus.RUNNING

    with pytest.raises(ValueError, match="currently running"):
        await service.delete_job(snapshot.id)


@pytest.mark.anyio("asyncio")
async def test_delete_job_missing_identifier_returns_false() -> None:
    service = OptimizerService(settings=OptimizerServiceSettings())
    assert await service.delete_job("unknown") is False


@pytest.mark.anyio("asyncio")
async def test_chunk_failure_updates_state_and_recovers(monkeypatch) -> None:
    settings = OptimizerServiceSettings(
        chunk_combination_threshold=0,
        chunk_max_combinations=1,
    )
    engine = FailOnceChunkEngine()
    service = OptimizerService(settings=settings, engine=engine)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.2]},
            features={},
        ),
        metadata={"window": 21},
        plan_id="plan-failure-retry",
    )

    snapshot = await service.submit_job(request)
    message = await service.queue.dequeue()

    with pytest.raises(RuntimeError):
        await service.handle_queue_message(message)

    await service.queue.nack(message.id, requeue=True)

    interim = await service.get_job(snapshot.id)
    assert interim is not None
    chunk_meta = interim.metadata.get("_chunks", {})
    tasks_meta = chunk_meta.get("tasks", {})
    first_task = tasks_meta.get("1")
    assert first_task is not None
    assert first_task.get("status") == "failed"
    assert first_task.get("attempts") == 1
    assert first_task.get("last_error", "").startswith("synthetic failure")
    failures = chunk_meta.get("failures", {})
    assert failures.get("1", {}).get("attempt") == 1
    assert chunk_meta.get("last_failure", {}).get("chunk") == 1

    retry_message = await service.queue.dequeue()
    await service.handle_queue_message(retry_message)
    await service.queue.ack(retry_message.id)

    completed = await service.get_job(snapshot.id)
    assert completed is not None
    assert completed.status is OptimizerJobStatus.COMPLETED
    chunk_meta = completed.metadata.get("_chunks", {})
    tasks_meta = chunk_meta.get("tasks", {})
    first_task = tasks_meta.get("1")
    assert first_task is not None
    assert first_task.get("status") == "completed"
    assert first_task.get("attempts") == 2
    assert first_task.get("last_error") is None
    assert "failures" not in chunk_meta
    assert "last_failure" not in chunk_meta


@pytest.mark.anyio("asyncio")
async def test_chunk_failure_exhausts_retries_and_cleans_up(monkeypatch) -> None:
    retry_policy = RetryPolicy(
        max_attempts=2,
        base_delay=0.0,
        multiplier=1.0,
        max_delay=0.0,
    )
    queue_settings = QueueSettings(name="optimizer.tasks", retry_policy=retry_policy)
    settings = OptimizerServiceSettings(
        chunk_combination_threshold=0,
        chunk_max_combinations=1,
        queue_settings=queue_settings,
    )
    engine = AlwaysFailChunkEngine()
    service = OptimizerService(settings=settings, engine=engine)

    cleanup_calls: list[tuple[str, str]] = []

    def _record_cleanup(plan_id: str, task_id: str, *, base_path=None):
        cleanup_calls.append((plan_id, task_id))
        return 1

    monkeypatch.setattr(
        combinations_store,
        "cleanup_task_chunk_files",
        _record_cleanup,
    )

    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.3]},
            features={},
        ),
        metadata={"window": 34},
        plan_id="plan-failure-cleanup",
    )

    snapshot = await service.submit_job(request)

    message = await service.queue.dequeue()
    with pytest.raises(RuntimeError):
        await service.handle_queue_message(message)
    await service.queue.nack(message.id, requeue=True)

    retry_message = await service.queue.dequeue()
    with pytest.raises(RuntimeError):
        await service.handle_queue_message(retry_message)
    await service.queue.nack(retry_message.id, requeue=True)

    with pytest.raises(Exception) as excinfo:
        await service.queue.dequeue(timeout=0.1)
    assert excinfo.value.__class__.__name__ == "QueueEmpty"

    failed = await service.get_job(snapshot.id)
    assert failed is not None
    assert failed.status is OptimizerJobStatus.FAILED
    chunk_meta = failed.metadata.get("_chunks", {})
    tasks_meta = chunk_meta.get("tasks", {})
    first_task = tasks_meta.get("1")
    assert first_task is not None
    assert first_task.get("status") == "failed"
    assert first_task.get("attempts") == 2
    assert first_task.get("last_error", "").startswith("permanent failure")
    failures = chunk_meta.get("failures", {})
    assert failures.get("1", {}).get("attempt") == 2
    assert cleanup_calls == [(request.plan_id, snapshot.id)]
    assert service.queue.dead_letters


@pytest.mark.anyio("asyncio")
async def test_eta_monotonic_decrease_on_progress_updates() -> None:
    settings = OptimizerServiceSettings()
    service = OptimizerService(settings=settings)
    parameter_space = OptimizerParameterSpace(base={"alpha": [0.1, 0.2]}, features={})
    record = OptimizerJobEntity(
        plan_id="plan-eta",
        strategy_id="mean-reversion",
        objective="sharpe",
        parameter_space=parameter_space,
        metadata={},
    )
    job_id = "job-eta"
    record.id = job_id
    start_time = datetime.now(timezone.utc) - timedelta(seconds=180)
    async with service._lock:
        service._jobs[job_id] = record
        service._update_chunk_task_state_unlocked(
            job_id,
            record,
            1,
            status="running",
            combination_count=100,
            submitted_at=start_time - timedelta(seconds=5),
            started_at=start_time,
        )

    await service._update_progress(
        job_id,
        {
            "chunk": 1,
            "chunks": 1,
            "evaluated": 20,
            "chunk_total": 100,
        },
    )

    first_record = service._jobs[job_id]
    first_eta = first_record.eta_seconds
    assert first_eta is not None and first_eta > 0

    await service._update_progress(
        job_id,
        {
            "chunk": 1,
            "chunks": 1,
            "evaluated": 60,
            "chunk_total": 100,
        },
    )

    second_record = service._jobs[job_id]
    second_eta = second_record.eta_seconds
    assert second_eta is not None and second_eta <= first_eta

    last_progress = second_record.metadata.get("_last_progress")
    assert isinstance(last_progress, Mapping)
    assert last_progress.get("eta_seconds") == second_eta
    assert last_progress.get("processed_combinations") == second_record.processed_combinations
