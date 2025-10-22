from datetime import datetime, timezone

import pytest

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.optimizer_service.models import (
    OptimizerJobEntity,
    OptimizerJobResult,
    OptimizerJobStatus,
    OptimizerParameterSpace,
)
from src.optimizer_service.repository import OPTIMIZER_JOBS_SCHEMA, OptimizerJobRepository


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_repository_persists_and_recovers_jobs() -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)

    async with engine.begin() as session:
        await session.execute(OPTIMIZER_JOBS_SCHEMA)

    repository = OptimizerJobRepository(engine.session_factory())

    job = OptimizerJobEntity(
        id=None,
        plan_id="plan-123",
        strategy_id="momentum",
        objective="sharpe",
        parameter_space=OptimizerParameterSpace(base={"alpha": [0.1, 0.2]}, features={}),
        metadata={"window": 20},
        legacy_job_id="job-1",
    )

    stored = await repository.create(job)
    assert stored.id is not None
    # Canonical identifiers are now numeric auto-incrementing values.
    assert int(str(stored.id)) >= 1
    assert stored.legacy_job_id == "job-1"
    assert stored.metadata["legacy_job_id"] == "job-1"
    assert stored.plan_id == "plan-123"
    assert stored.status is OptimizerJobStatus.PENDING
    assert stored.metadata == {"window": 20, "legacy_job_id": "job-1"}
    assert stored.id is not None
    primary_id = stored.id

    reloaded_by_id = await repository.get(primary_id)
    assert reloaded_by_id is not None
    assert reloaded_by_id.id == primary_id
    assert reloaded_by_id.legacy_job_id == "job-1"

    stored.status = OptimizerJobStatus.RUNNING
    stored.progress = 0.5
    stored.updated_at = datetime.now(timezone.utc)
    stored = await repository.update(stored)
    assert stored.status is OptimizerJobStatus.RUNNING
    assert pytest.approx(stored.progress, rel=1e-6) == 0.5
    assert stored.id == primary_id
    assert stored.plan_id == "plan-123"
    assert stored.metadata["legacy_job_id"] == "job-1"

    result = OptimizerJobResult(
        id=stored.id,
        legacy_job_id=stored.legacy_job_id,
        best_parameters={"alpha": 0.1},
        summary={"score": 42, "objective": "sharpe"},
        horizons={"5m": {"return": 0.12}},
        combinations=[{"index": 1, "score": 1.2}],
        combinations_uri="file:///tmp/combinations",
        samples=7,
        completed_at=datetime.now(timezone.utc),
    )
    stored.result = result
    stored.status = OptimizerJobStatus.COMPLETED
    stored.progress = 1.0
    stored.updated_at = datetime.now(timezone.utc)

    stored = await repository.update(stored)
    assert stored.status is OptimizerJobStatus.COMPLETED
    assert stored.result is not None
    assert stored.result.best_parameters["alpha"] == 0.1
    assert stored.result.summary["score"] == 42
    assert stored.result.horizons["5m"]["return"] == 0.12
    assert stored.result.combinations_uri == "file:///tmp/combinations"
    assert stored.id == primary_id
    assert stored.plan_id == "plan-123"
    assert stored.metadata["legacy_job_id"] == "job-1"

    all_jobs = await repository.list_jobs()
    assert len(all_jobs) == 1
    assert all_jobs[0].result is not None
    assert all_jobs[0].id == primary_id
    assert all_jobs[0].metadata["legacy_job_id"] == "job-1"

    await engine.dispose()


@pytest.mark.anyio
async def test_repository_delete_removes_job() -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)

    async with engine.begin() as session:
        await session.execute(OPTIMIZER_JOBS_SCHEMA)

    repository = OptimizerJobRepository(engine.session_factory())

    job = OptimizerJobEntity(
        id=None,
        plan_id="plan-456",
        strategy_id="momentum",
        objective="sharpe",
        parameter_space=OptimizerParameterSpace(base={"alpha": [0.1]}, features={}),
        metadata={"note": "delete-me"},
    )

    stored = await repository.create(job)
    assert stored.id is not None

    deleted = await repository.delete(stored.id)
    assert deleted is True
    assert await repository.get(stored.id) is None

    deleted_again = await repository.delete(stored.id)
    assert deleted_again is False

    await engine.dispose()
