from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from src.strategy_studio_service.simulation_repository import StudioSimulationRepository
from src.strategy_studio_service.simulation_runner import StudioSimulationRunner
from src.strategy_studio_service.simulation_schemas import StudioSimulationRunSummary


class _FakeSession:
    def __init__(self, calls: list[tuple[str, tuple[Any, ...]]]) -> None:
        self.calls = calls
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> "_FakeSession":
        self.entered += 1
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.exited += 1

    async def execute(self, sql: str, parameters: tuple[Any, ...]) -> None:
        self.calls.append((sql, parameters))


@pytest.mark.asyncio
async def test_append_signal_events_batches_in_one_session() -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []
    sessions: list[_FakeSession] = []

    def session_factory() -> _FakeSession:
        session = _FakeSession(calls)
        sessions.append(session)
        return session

    repository = StudioSimulationRepository(session_factory)  # type: ignore[arg-type]

    await repository.append_signal_events(
        [
            {
                "signal_id": "sig_1",
                "run_id": "ssim_1",
                "stage_id": "signal_replay",
                "event_time": None,
                "symbol": "MNQ",
                "side": "BUY",
                "payload": {"sequence": 1},
            },
            {
                "signal_id": "sig_2",
                "run_id": "ssim_1",
                "stage_id": "signal_replay",
                "event_time": None,
                "symbol": "MNQ",
                "side": "SELL",
                "payload": {"sequence": 2},
            },
        ]
    )

    assert len(sessions) == 1
    assert sessions[0].entered == 1
    assert sessions[0].exited == 1
    assert len(calls) == 2
    assert "studio_simulation_signal_events" in calls[0][0]
    assert calls[0][1][0] == "sig_1"
    assert calls[1][1][0] == "sig_2"
    assert calls[0][1][6] == '{"sequence":1}'


@pytest.mark.asyncio
async def test_append_signal_events_commits_large_payloads_in_batches_with_progress() -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []
    sessions: list[_FakeSession] = []
    progress: list[tuple[int, int]] = []

    def session_factory() -> _FakeSession:
        session = _FakeSession(calls)
        sessions.append(session)
        return session

    async def record_progress(processed: int, total: int) -> None:
        progress.append((processed, total))

    repository = StudioSimulationRepository(session_factory)  # type: ignore[arg-type]
    await repository.append_signal_events(
        [
            {
                "signal_id": f"sig_{index}",
                "run_id": "ssim_1",
                "stage_id": "signal_replay",
                "event_time": None,
                "symbol": "MNQ",
                "side": "BUY",
                "payload": {"sequence": index},
            }
            for index in range(1001)
        ],
        progress_callback=record_progress,
    )

    assert len(sessions) == 3
    assert len(calls) == 1001
    assert progress == [(0, 1001), (500, 1001), (1000, 1001), (1001, 1001)]


class _RecoverRepository(StudioSimulationRepository):
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.logs: list[dict[str, Any]] = []

    async def fetch_all(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:  # type: ignore[override]
        self.executed.append((sql, parameters))
        return [{"run_id": "ssim_interrupted"}]

    async def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> None:  # type: ignore[override]
        self.executed.append((sql, parameters))

    async def append_log(self, **kwargs: Any) -> None:  # type: ignore[override]
        self.logs.append(dict(kwargs))


class _InterruptedRepository:
    def __init__(self) -> None:
        now = datetime(2026, 7, 17, tzinfo=timezone.utc)
        self.run = StudioSimulationRunSummary(
            runId="ssim_interrupted",
            workflowId="wf-test",
            strategyName="Test",
            templateId="deployment_readiness",
            symbols=["MNQ"],
            timeframe="5m",
            timeframes=["5m"],
            startTime=now,
            endTime=now,
            status="running",
            progress=0.5,
            createdAt=now,
            startedAt=now,
            updatedAt=now,
        )
        self.failed: list[dict[str, str]] = []
        self.logs: list[dict[str, object]] = []

    async def list_runs(self) -> list[StudioSimulationRunSummary]:
        return [self.run]

    async def mark_run_failed(self, run_id: str, *, status_message: str, error_message: str) -> None:
        self.failed.append(
            {"runId": run_id, "statusMessage": status_message, "errorMessage": error_message}
        )

    async def append_log(self, **kwargs: object) -> None:
        self.logs.append(dict(kwargs))


class _MarkInterruptedRepository(StudioSimulationRepository):
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> None:  # type: ignore[override]
        self.executed.append((sql, parameters))

    async def fetch_one(self, sql: str, parameters: tuple[Any, ...] = ()) -> dict[str, Any] | None:  # type: ignore[override]
        return {"count": 1}


class _DeleteRepository(StudioSimulationRepository):
    def __init__(self, existing_run_ids: list[str]) -> None:
        self.existing_run_ids = existing_run_ids
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_all(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:  # type: ignore[override]
        self.queries.append((sql, parameters))
        return [{"run_id": run_id} for run_id in self.existing_run_ids if run_id in parameters]

    async def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> None:  # type: ignore[override]
        self.executed.append((sql, parameters))


@pytest.mark.asyncio
async def test_recover_interrupted_runs_resets_artifacts_and_requeues() -> None:
    repository = _RecoverRepository()

    recovered = await repository.recover_interrupted_runs()

    assert recovered == ["ssim_interrupted"]
    delete_tables = [
        "studio_simulation_signal_events",
        "studio_simulation_risk_events",
        "studio_simulation_exit_events",
        "studio_simulation_order_events",
        "studio_simulation_stages",
        "studio_simulation_reports",
    ]
    executed_sql = [sql for sql, _ in repository.executed]
    for table in delete_tables:
        assert any(f"DELETE FROM {table}" in sql for sql in executed_sql)
    update_call = next((call for call in repository.executed if "UPDATE studio_simulation_runs" in call[0]), None)
    assert update_call is not None
    assert update_call[1][0] == "queued"
    assert update_call[1][1] == 0.0
    assert update_call[1][2] == "Simulation queued after Strategy Studio service restart."
    assert repository.logs[0]["run_id"] == "ssim_interrupted"
    assert repository.logs[0]["level"] == "warning"


@pytest.mark.asyncio
async def test_runner_recover_interrupted_running_run_without_owner_marks_failed() -> None:
    repository = _InterruptedRepository()

    class StudioService:
        async def is_worker_pool_job_active(self, *_args: object) -> bool:
            return False

    runner = object.__new__(StudioSimulationRunner)
    runner._repository = repository
    runner._studio_service = StudioService()
    runner._tasks = {}
    runner._execution_mode = "in_process"

    recovered = await StudioSimulationRunner.recover_interrupted_runs(runner)

    assert recovered == ["failed:ssim_interrupted"]
    assert repository.failed[0]["runId"] == "ssim_interrupted"
    assert repository.logs[0]["level"] == "error"
    assert runner._tasks == {}


@pytest.mark.asyncio
async def test_runner_recover_interrupted_running_run_with_active_owner_does_not_duplicate() -> None:
    repository = _InterruptedRepository()

    class StudioService:
        async def is_worker_pool_job_active(self, *_args: object) -> bool:
            return True

    runner = object.__new__(StudioSimulationRunner)
    runner._repository = repository
    runner._studio_service = StudioService()
    runner._tasks = {}

    recovered = await StudioSimulationRunner.recover_interrupted_runs(runner)

    assert recovered == ["active:ssim_interrupted"]
    assert repository.failed == []
    assert repository.logs == []
    assert runner._tasks == {}


@pytest.mark.asyncio
async def test_mark_interrupted_runs_marks_incomplete_stages_failed() -> None:
    repository = _MarkInterruptedRepository()

    count = await repository.mark_interrupted_runs()

    assert count == 1
    assert "UPDATE studio_simulation_stages" in repository.executed[0][0]
    assert repository.executed[0][1][0] == "failed"
    assert "UPDATE studio_simulation_runs" in repository.executed[1][0]
    assert repository.executed[1][1][0] == "failed"


@pytest.mark.asyncio
async def test_delete_runs_deletes_existing_runs_in_table_batches() -> None:
    repository = _DeleteRepository(["ssim_1", "ssim_3"])

    deleted = await repository.delete_runs(["ssim_1", "ssim_2", "ssim_3", "ssim_1"])

    assert deleted == ["ssim_1", "ssim_3"]
    assert len(repository.queries) == 1
    query_sql, query_parameters = repository.queries[0]
    assert "SELECT run_id FROM studio_simulation_runs" in query_sql
    assert query_parameters == ("ssim_1", "ssim_2", "ssim_3", "ssim_1", "ssim_2", "ssim_3")
    assert len(repository.executed) == 9
    for sql, parameters in repository.executed:
        assert "DELETE FROM studio_simulation_" in sql
        assert "run_id IN (?, ?)" in sql
        assert parameters == ("ssim_1", "ssim_3")
    assert "DELETE FROM studio_simulation_runs" in repository.executed[-1][0]
