import asyncio
from datetime import datetime, timezone

import pytest

from src.optimizer_service import (
    OptimizerJobRequest,
    OptimizerJobStatus,
    OptimizerService,
)
from src.optimizer_service.models import OptimizerParameterSpace
from src.optimizer_service.service import OptimizerEngine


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
        from src.optimizer_service.models import OptimizerJobResult

        self.invocations.append(task.job_id)
        if reporter is not None:
            await reporter.report(0.55, {"stage": "backtest", "evaluations": 1})
            self.reported.append(0.55)
        return OptimizerJobResult(
            job_id=task.job_id,
            best_parameters=dict(task.parameter_space.first_parameters()),
            metrics={"score": 42, "objective": task.objective},
            samples=7,
            completed_at=datetime.now(timezone.utc),
        )


@pytest.mark.anyio("asyncio")
async def test_submit_job_enqueues_task(optimizer_settings_factory) -> None:
    settings = optimizer_settings_factory()
    service = OptimizerService(settings=settings)
    request = OptimizerJobRequest(
        strategy_id="mean-reversion",
        parameter_space=OptimizerParameterSpace(
            base={"alpha": [0.1, 0.2], "beta": [1, 2, 3]},
            features={},
        ),
        metadata={"window": 20},
    )

    snapshot = await service.submit_job(request)

    assert snapshot.status is OptimizerJobStatus.PENDING
    assert service.queue.size() == 1

    message = await service.queue.dequeue()
    assert message.payload["job_id"] == snapshot.job_id
    await service.queue.ack(message.id)


@pytest.mark.anyio("asyncio")
async def test_worker_processes_job_and_publishes_progress(optimizer_settings_factory) -> None:
    settings = optimizer_settings_factory(publish_progress=True, publish_results=True)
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
        await wait_for_completion(snapshot.job_id)
    finally:
        await worker.stop()

    completed = await service.get_job(snapshot.job_id)
    assert completed is not None
    assert completed.status is OptimizerJobStatus.COMPLETED
    assert completed.result is not None
    assert engine.invocations == [snapshot.job_id]

    channels = {channel for channel, _ in publisher.messages}
    assert settings.progress_channel in channels
    assert settings.result_channel in channels
    assert any(
        message[1]["progress"] > 0.5
        for message in publisher.messages
        if message[0] == settings.progress_channel
    )
