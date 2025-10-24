"""Integration tests for the default training runner configuration."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from src.ai_model_ops import dependencies
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import InMemoryEventPublisher, StructuredEventPublisher
from src.ai_model_ops.runtime.training_runner import TrainingRunner, default_training_stages
from src.ai.trend_probability.registry import TrendModelRegistry


def _make_raw_records(count: int, *, start: float = 100.0) -> list[Mapping[str, float]]:
    records: list[Mapping[str, float]] = []
    price = start
    for index in range(count):
        price += 1.5 if index % 2 == 0 else -1.0
        records.append(
            {
                "open": price - 0.5,
                "high": price + 0.75,
                "low": price - 0.75,
                "close": price,
                "volume": 1000 + index * 3,
                "timestamp": index,
            }
        )
    return records


def test_default_training_stages_execute_successfully(tmp_path: Path) -> None:
    settings = dependencies.AiModelOpsSettings(
        artifact_base_path=str(tmp_path / "artifacts"),
        progress_channel="test.progress",
        result_channel="test.result",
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
    registry = TrendModelRegistry.from_settings(settings, base_path=tmp_path / "registry")

    stages = default_training_stages(settings=settings, event_publisher=publisher, registry=registry)
    runner = TrainingRunner(
        stages=stages,
        checkpoint_manager=CheckpointManager(tmp_path / "artifacts"),
        event_publisher=publisher,
        job_type="training",
    )

    request = {
        "train_records": _make_raw_records(80),
        "validation_records": _make_raw_records(40, start=120.0),
        "synthetic_rows": 80,
    }
    result = runner.execute("integration-job", request)

    assert set(result.stage_outputs.keys()) == {"data", "bnn", "rl", "evaluation"}
    assert result.stage_outputs["data"]["train_rows"] == 64 or result.stage_outputs["data"]["train_rows"] == 80
    assert "posterior_mean" in result.stage_outputs["bnn"]
    assert "policy_score" in result.stage_outputs["rl"]
    assert result.stage_outputs["evaluation"]["accuracy"] >= 0.0
    assert Path(tmp_path / "artifacts" / "integration-job" / "checkpoint.json").exists()

    progress_events = [event.payload for event in backend.iter_events(settings.progress_channel)]
    assert any(event.get("stage") == "evaluation" and event.get("status") == "completed" for event in progress_events)
    assert any(event.get("stage") == "evaluation" and event.get("status") == "update" for event in progress_events)

    version_files = list((tmp_path / "registry").glob("*.json"))
    assert version_files, "model registry files should be persisted"
