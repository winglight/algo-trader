"""Tests for the AI Model Ops scheduler runtime components."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.ai_model_ops import dependencies
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import InMemoryEventPublisher, StructuredEventPublisher
from src.ai_model_ops.schemas import ResourceTemplate, TemplateResources
from src.ai_model_ops.runtime.training_runner import StageDefinition, TrainingRunner
from src.ai_model_ops.scheduler.tasks import run_optimize_job, run_training_job


def test_checkpoint_manager_records_stage_metadata(tmp_path: Path) -> None:
    manager = CheckpointManager(tmp_path)
    manager.mark_stage_complete("job-1", "stage-a", {"value": 42})

    checkpoints = tuple(manager.get_completed_stages("job-1"))
    assert len(checkpoints) == 1
    assert checkpoints[0].stage == "stage-a"
    assert checkpoints[0].metadata["value"] == 42

    stored = manager.get_stage_metadata("job-1", "stage-a")
    assert stored == {"value": 42}


def test_training_runner_execute_emits_events_and_checkpoints(tmp_path: Path) -> None:
    backend = InMemoryEventPublisher()
    publisher = StructuredEventPublisher(progress_channel="progress", result_channel="result", backend=backend)
    manager = CheckpointManager(tmp_path)

    calls: list[str] = []

    def handler(stage_name: str):
        def _inner(job_id: str, request, checkpoint_manager) -> dict[str, object]:
            calls.append(stage_name)
            return {"stage": stage_name, "job": job_id, "param": request.get("param")}

        return _inner

    stages = (
        StageDefinition(name="first", handler=handler("first")),
        StageDefinition(name="second", handler=handler("second")),
    )

    runner = TrainingRunner(stages=stages, checkpoint_manager=manager, event_publisher=publisher, job_type="training")
    result = runner.execute("job-2", {"param": 1})

    assert tuple(calls) == ("first", "second")
    assert result.stage_outputs["first"]["param"] == 1
    assert Path(tmp_path / "job-2" / "checkpoint.json").exists()

    progress_events = tuple(event for event in backend.iter_events("progress"))
    assert any(event.payload["status"] == "completed" and event.payload["stage"] == "second" for event in progress_events)


def test_run_training_job_uses_container_dependencies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = dependencies.AiModelOpsSettings(
        namespace="ai_model_ops",
        progress_channel="progress",
        result_channel="result",
        artifact_base_path=str(tmp_path),
        default_resource_template="standard",
        default_hyperparam_algorithm="bayesian",
        data=dependencies.DataSettings(
            cache_path=str(tmp_path / "cache"),
            default_symbol="BTC-USDT",
            default_interval="1h",
            sequence_length=128,
        ),
    )

    backend = InMemoryEventPublisher()
    publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=backend,
    )

    news_catalog = dependencies.NewsModelCatalog()
    news_bridge = dependencies.NewsActivationBridge(
        news_catalog, settings.news_integration.activation_channel
    )

    template_repository = dependencies.ResourceTemplateRepository(
        tmp_path / "templates.json",
        default_template=settings.default_resource_template,
        seed_templates=[
            ResourceTemplate(
                id=settings.default_resource_template,
                name="Standard",
                description="Default test template",
                resources=TemplateResources(cpu=4, memory_gb=16, gpu=None),
            )
        ],
    )

    container = dependencies._Container(
        settings=settings,
        scheduler=dependencies.InMemoryScheduler(publisher, settings),
        registry=dependencies.InMemoryModelRegistry(),
        event_publisher=publisher,
        news_catalog=news_catalog,
        news_bridge=news_bridge,
        resource_templates=template_repository,
    )

    dependencies._get_container.cache_clear()
    monkeypatch.setattr(dependencies, "_get_container", lambda: container)

    result = run_training_job("job-3", {"synthetic_rows": 64})

    assert result.job_id == "job-3"
    assert "data" in result.stage_outputs
    assert result.stage_outputs["data"]["train_rows"] >= 32
    assert "model_version" in result.stage_outputs["evaluation"]

    result_events = tuple(backend.iter_events(settings.result_channel))
    assert result_events
    assert result_events[-1].payload["status"] == "succeeded"


def test_run_optimize_job_executes_search_and_training(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = dependencies.AiModelOpsSettings(
        namespace="ai_model_ops",
        progress_channel="progress",
        result_channel="result",
        artifact_base_path=str(tmp_path),
        default_resource_template="standard",
        default_hyperparam_algorithm="grid",
        data=dependencies.DataSettings(
            cache_path=str(tmp_path / "cache"),
            default_symbol="BTC-USDT",
            default_interval="1h",
            sequence_length=64,
        ),
    )

    backend = InMemoryEventPublisher()
    publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=backend,
    )

    news_catalog = dependencies.NewsModelCatalog()
    news_bridge = dependencies.NewsActivationBridge(
        news_catalog, settings.news_integration.activation_channel
    )

    template_repository = dependencies.ResourceTemplateRepository(
        tmp_path / "templates.json",
        default_template=settings.default_resource_template,
        seed_templates=[
            ResourceTemplate(
                id=settings.default_resource_template,
                name="Standard",
                description="Default test template",
                resources=TemplateResources(cpu=4, memory_gb=16, gpu=None),
            )
        ],
    )

    container = dependencies._Container(
        settings=settings,
        scheduler=dependencies.InMemoryScheduler(publisher, settings),
        registry=dependencies.InMemoryModelRegistry(),
        event_publisher=publisher,
        news_catalog=news_catalog,
        news_bridge=news_bridge,
        resource_templates=template_repository,
    )

    dependencies._get_container.cache_clear()
    monkeypatch.setattr(dependencies, "_get_container", lambda: container)

    search_request = {
        "search_space": {"learning_rate": [0.01, 0.02], "dropout": [0.0, 0.1]},
        "num_trials": 3,
        "training_request": {
            "synthetic_rows": 32,
            "train_records": [
                {
                    "open": 1.0 + idx * 0.1,
                    "high": 1.1 + idx * 0.1,
                    "low": 0.9 + idx * 0.1,
                    "close": 1.05 + idx * 0.1,
                    "volume": 1000 + idx,
                    "timestamp": idx,
                }
                for idx in range(40)
            ],
            "validation_records": [
                {
                    "open": 2.0 + idx * 0.1,
                    "high": 2.1 + idx * 0.1,
                    "low": 1.9 + idx * 0.1,
                    "close": 2.05 + idx * 0.1,
                    "volume": 1200 + idx,
                    "timestamp": idx,
                }
                for idx in range(20)
            ],
        },
    }

    result = run_optimize_job("opt-job", search_request)

    assert result.job_id == "opt-job"
    assert result.trials
    assert result.best_parameters

    checkpoint_manager = CheckpointManager(tmp_path)
    hyperparam_state = checkpoint_manager.get_stage_metadata("opt-job", "hyperparam")
    assert hyperparam_state is not None
    assert hyperparam_state["completed"] is True
    evaluation_state = checkpoint_manager.get_stage_metadata("opt-job", "evaluation")
    assert evaluation_state is not None

    progress_events = tuple(backend.iter_events(settings.progress_channel))
    assert any(event.payload.get("stage") == "hyperparam" for event in progress_events)

    result_events = tuple(backend.iter_events(settings.result_channel))
    assert any(event.payload.get("job_type") == "optimize" for event in result_events)

