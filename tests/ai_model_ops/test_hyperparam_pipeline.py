"""Tests covering the training and hyper-parameter pipelines."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from src.ai_model_ops import dependencies
from src.ai_model_ops.pipelines import HyperparameterPipeline, TrainingPipeline
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import InMemoryEventPublisher, StructuredEventPublisher
from src.ai.trend_probability.registry import TrendModelRegistry


def _make_records(count: int, *, start: float = 100.0) -> list[Mapping[str, float]]:
    records: list[Mapping[str, float]] = []
    price = start
    for index in range(count):
        drift = 1.2 if index % 2 == 0 else -0.7
        price = max(1.0, price + drift)
        records.append(
            {
                "open": price - 0.2,
                "high": price + 0.4,
                "low": price - 0.4,
                "close": price,
                "volume": 1200 + index * 5,
                "timestamp": index,
            }
        )
    return records


def _build_settings(tmp_path: Path) -> dependencies.AiModelOpsSettings:
    return dependencies.AiModelOpsSettings(
        namespace="ai_model_ops",
        progress_channel="progress",
        result_channel="result",
        artifact_base_path=str(tmp_path / "artifacts"),
        default_resource_template="standard",
        default_hyperparam_algorithm="bayesian",
        data=dependencies.DataSettings(
            cache_path=str(tmp_path / "cache"),
            default_symbol="BTC-USDT",
            default_interval="1h",
            sequence_length=64,
        ),
    )


def test_training_pipeline_run_and_resume(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    backend = InMemoryEventPublisher()
    publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=backend,
    )
    checkpoint_manager = CheckpointManager(Path(settings.artifact_base_path))
    registry = TrendModelRegistry.from_settings(settings, base_path=tmp_path / "registry")
    pipeline = TrainingPipeline(
        settings=settings,
        checkpoint_manager=checkpoint_manager,
        event_publisher=publisher,
        registry=registry,
    )

    request = {
        "train_records": _make_records(64),
        "validation_records": _make_records(32, start=150.0),
        "synthetic_rows": 64,
    }
    result = pipeline.run("train-job", request)

    assert result.job_id == "train-job"
    assert set(result.stage_outputs.keys()) == {"data", "bnn", "rl", "evaluation"}
    assert "model_version" in result.stage_outputs["evaluation"]

    resumed = pipeline.resume("train-job", request)
    assert resumed.stage_outputs == result.stage_outputs

    checkpoint = checkpoint_manager.get_stage_metadata("train-job", "evaluation")
    assert checkpoint is not None

    events = [event.payload for event in backend.iter_events(settings.progress_channel)]
    assert any(event["stage"] == "evaluation" and event["status"] == "completed" for event in events)


def test_hyperparam_pipeline_search_publishes_results_and_runs_training(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    backend = InMemoryEventPublisher()
    publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=backend,
    )
    checkpoint_manager = CheckpointManager(Path(settings.artifact_base_path))
    registry = TrendModelRegistry.from_settings(settings, base_path=tmp_path / "registry")
    training_pipeline = TrainingPipeline(
        settings=settings,
        checkpoint_manager=checkpoint_manager,
        event_publisher=publisher,
        registry=registry,
    )
    pipeline = HyperparameterPipeline(
        settings=settings,
        checkpoint_manager=checkpoint_manager,
        event_publisher=publisher,
        training_pipeline=training_pipeline,
    )

    request = {
        "algorithm": "grid",
        "num_trials": 3,
        "search_space": {
            "learning_rate": [0.01, 0.02],
            "dropout": [0.0, 0.1],
        },
        "training_request": {
            "synthetic_rows": 48,
            "train_records": _make_records(80),
            "validation_records": _make_records(40, start=200.0),
        },
    }

    result = pipeline.run("opt-job", request)

    assert result.job_id == "opt-job"
    assert result.trials
    assert result.best_parameters

    hyperparam_metadata = checkpoint_manager.get_stage_metadata("opt-job", "hyperparam")
    assert hyperparam_metadata is not None
    assert hyperparam_metadata["completed"] is True
    assert hyperparam_metadata["best_parameters"] == result.best_parameters

    evaluation_metadata = checkpoint_manager.get_stage_metadata("opt-job", "evaluation")
    assert evaluation_metadata is not None
    assert "accuracy" in evaluation_metadata

    progress_events = [event.payload for event in backend.iter_events(settings.progress_channel)]
    assert any(event["stage"] == "hyperparam" and event["status"] == "completed" for event in progress_events)

    result_events = [event.payload for event in backend.iter_events(settings.result_channel)]
    assert any(event["job_type"] == "optimize" for event in result_events)


def test_hyperparam_pipeline_resume_from_partial_state(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)
    backend = InMemoryEventPublisher()
    publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=backend,
    )
    checkpoint_manager = CheckpointManager(Path(settings.artifact_base_path))
    pipeline = HyperparameterPipeline(
        settings=settings,
        checkpoint_manager=checkpoint_manager,
        event_publisher=publisher,
        training_pipeline=None,
    )

    partial_metadata = {
        "algorithm": "grid",
        "completed_trials": 1,
        "total_trials": 3,
        "best_score": 0.5,
        "best_parameters": {"learning_rate": 0.01, "dropout": 0.0},
        "trials": [
            {"index": 1, "parameters": {"learning_rate": 0.01, "dropout": 0.0}, "score": 0.5}
        ],
        "completed": False,
    }
    checkpoint_manager.mark_stage_complete("resume-job", "hyperparam", partial_metadata)

    request = {
        "search_space": {
            "learning_rate": [0.01, 0.02],
            "dropout": [0.0, 0.1],
        },
        "num_trials": 3,
    }

    result = pipeline.resume("resume-job", request)

    assert result.best_parameters["learning_rate"] in {0.01, 0.02}
    assert len(result.trials) == 3

    metadata = checkpoint_manager.get_stage_metadata("resume-job", "hyperparam")
    assert metadata["completed"] is True
    assert metadata["completed_trials"] == 3

    progress_events = [event.payload for event in backend.iter_events(settings.progress_channel)]
    assert any(event.get("completed_trials") == 1 for event in progress_events if event.get("stage") == "hyperparam")

