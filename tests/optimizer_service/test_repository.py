from datetime import datetime, timezone

import pytest

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from datetime import datetime, timezone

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
        optimizer_plan_id="plan-123",
        plan_id="plan-123",
        strategy_id="momentum",
        objective="sharpe",
        parameter_space=OptimizerParameterSpace(base={"alpha": [0.1, 0.2]}, features={}),
        metadata={"window": 20},
        legacy_job_id="job-1",
    )

    stored = await repository.create(job)
    assert stored.id is not None
    assert stored.legacy_job_id == "job-1"
    assert stored.optimizer_plan_id == "plan-123"
    assert stored.status is OptimizerJobStatus.PENDING
    assert stored.metadata == {"window": 20}
    assert stored.id is not None
    primary_id = stored.id

    stored.status = OptimizerJobStatus.RUNNING
    stored.progress = 0.5
    stored.updated_at = datetime.now(timezone.utc)
    stored = await repository.update(stored)
    assert stored.status is OptimizerJobStatus.RUNNING
    assert pytest.approx(stored.progress, rel=1e-6) == 0.5
    assert stored.id == primary_id
    assert stored.optimizer_plan_id == "plan-123"

    result = OptimizerJobResult(
        id=stored.id,
        legacy_job_id=stored.legacy_job_id,
        best_parameters={"alpha": 0.1},
        metrics={"score": 42},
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
    assert stored.id == primary_id
    assert stored.optimizer_plan_id == "plan-123"

    all_jobs = await repository.list_jobs()
    assert len(all_jobs) == 1
    assert all_jobs[0].result is not None
    assert all_jobs[0].id == primary_id

    await engine.dispose()


@pytest.mark.anyio
async def test_repository_translates_legacy_rows() -> None:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)

    async with engine.begin() as session:
        await session.execute(
            """
            CREATE TABLE optimizer_jobs (
                job_id VARCHAR(191) PRIMARY KEY,
                plan_id VARCHAR(191) NOT NULL,
                objective VARCHAR(128) NOT NULL,
                status VARCHAR(32) NOT NULL,
                progress DOUBLE NOT NULL,
                metadata JSON NULL,
                parameter_space JSON NULL,
                result_payload JSON NULL,
                error TEXT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        )

    repository = OptimizerJobRepository(engine.session_factory())

    row = {
        "job_id": "legacy-42",
        "plan_id": "plan-legacy",
        "objective": "sharpe",
        "status": "completed",
        "progress": 1.0,
        "metadata": "{}",
        "parameter_space": "{}",
        "result_payload": None,
        "error": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    entity = repository._from_row(row)
    assert entity.id == "legacy-42"
    assert entity.legacy_job_id == "legacy-42"
    assert entity.optimizer_plan_id == "plan-legacy"

    await engine.dispose()
