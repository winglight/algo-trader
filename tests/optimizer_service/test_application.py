import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.optimizer_service import (
    OptimizerJobStatus,
    OptimizerServiceResources,
    OptimizerServiceSettings,
    create_app,
)
from src.optimizer_service.models import OptimizerJobResult, OptimizerTaskDefinition
from src.optimizer_service.repository import OPTIMIZER_JOBS_SCHEMA
from src.optimizer_service.service import OptimizerEngine


def test_optimizer_app_configures_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("LOG_RETENTION_DAYS", "5")

    app = create_app(settings=OptimizerServiceSettings())

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config
    assert config.module_name == "optimizer_service"
    assert Path(config.log_dir) == tmp_path / "optimizer_service"
    assert config.retention_days == 5


class DummyPublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, message: dict[str, Any]) -> int:
        self.messages.append((channel, dict(message)))
        return 1


class ImmediateEngine(OptimizerEngine):
    async def evaluate(
        self,
        task: OptimizerTaskDefinition,
        reporter: "ProgressReporter | None" = None,
    ) -> OptimizerJobResult:
        combos = 1
        for values in task.parameter_space.values():
            combos *= max(1, len(values))
        if reporter is not None:
            await reporter.report(0.5, {"evaluations": combos})
        return OptimizerJobResult(
            job_id=task.job_id,
            best_parameters={key: values[0] for key, values in task.parameter_space.items()},
            metrics={"score": combos, "objective": task.objective},
            samples=combos,
        )


def _create_test_client() -> tuple[TestClient, DummyPublisher, ImmediateEngine, Any]:
    db_settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(db_settings)

    async def setup_schema() -> None:
        async with engine.begin() as session:
            await session.execute(OPTIMIZER_JOBS_SCHEMA)

    asyncio.run(setup_schema())

    publisher = DummyPublisher()
    optimizer_engine = ImmediateEngine()

    resources = OptimizerServiceResources(
        database_factory=lambda: engine,
        publisher=publisher,  # type: ignore[arg-type]
        engine=optimizer_engine,
    )

    settings = OptimizerServiceSettings(publish_progress=True, publish_results=True)
    app = create_app(settings=settings, resources=resources)
    client = TestClient(app)
    return client, publisher, optimizer_engine, engine


def test_optimizer_application_endpoints() -> None:
    client, publisher, _, engine = _create_test_client()

    payload = {
        "strategy_id": "sma-crossover",
        "parameter_space": {"fast": [5, 10], "slow": [20, 30, 40]},
        "objective": "sharpe",
        "metadata": {"note": "integration"},
    }

    with client:
        response = client.post("/optimizer/tasks", json=payload)
        assert response.status_code == 202
        job = response.json()["job"]
        job_id = job["job_id"]

        deadline = time.time() + 2.0
        completed_payload = None
        while time.time() < deadline:
            detail = client.get(f"/optimizer/tasks/{job_id}")
            assert detail.status_code == 200
            payload_body = detail.json()["job"]
            if payload_body["status"] == OptimizerJobStatus.COMPLETED.value:
                completed_payload = payload_body
                break
            time.sleep(0.05)
        else:
            raise AssertionError("job did not complete in time")

        assert completed_payload is not None
        assert completed_payload["result"]["samples"] == 6

        listing = client.get("/optimizer/tasks")
        assert listing.status_code == 200
        items = listing.json()["items"]
        assert any(item["job_id"] == job_id for item in items)

        result_response = client.get(f"/optimizer/tasks/{job_id}/result")
        assert result_response.status_code == 200
        result_data = result_response.json()
        assert result_data["result"]["metrics"]["score"] == 6

    assert any(channel == "optimizer.progress" for channel, _ in publisher.messages)
    assert any(channel == "optimizer.result" for channel, _ in publisher.messages)

    asyncio.run(engine.dispose())
