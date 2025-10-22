import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.optimizer_service import (
    OptimizerJobRequest,
    OptimizerJobStatus,
    OptimizerService,
    OptimizerServiceSettings,
)
from src.optimizer_service.models import OptimizerJobResult, OptimizerParameterSpace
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

    async def evaluate(self, task, reporter=None):
        self.invocations.append(task.id)
        if reporter is not None:
            await reporter.report(0.55, {"stage": "backtest", "evaluations": 1})
            self.reported.append(0.55)
        return OptimizerJobResult(
            id=task.id,
            legacy_job_id=task.legacy_job_id,
            best_parameters=dict(task.parameter_space.first_parameters()),
            summary={"score": 42, "objective": task.objective},
            horizons={},
            samples=7,
            completed_at=datetime.now(timezone.utc),
        )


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


class CompletingEngine(OptimizerEngine):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def evaluate(self, task, reporter=None):
        if reporter is not None:
            await reporter.report(0.6, {"index": 2, "total": 2})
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
    assert len(reports[0].report["combinations"]) == 2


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
