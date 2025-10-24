"""Unit tests covering trainer components for the trend probability workflow."""

from __future__ import annotations

from pathlib import Path

from src.ai_model_ops import dependencies
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import InMemoryEventPublisher, StructuredEventPublisher
from src.ai.trend_probability.data.dataset_manager import DatasetManager
from src.ai.trend_probability.models.bnn import BNNConfig, BNNModel
from src.ai.trend_probability.models.config import RLConfig, TrainingLoopConfig
from src.ai.trend_probability.models.rl import RLAgent
from src.ai.trend_probability.registry import TrendModelRegistry
from src.ai.trend_probability.training.evaluator import Evaluator
from src.ai.trend_probability.training.trainer import Trainer


def _sample_records(count: int, *, bias: float = 0.0) -> list[dict[str, float]]:
    records: list[dict[str, float]] = []
    price = 100.0 + bias
    for index in range(count):
        step = 0.6 if index % 2 == 0 else -0.3
        price += step
        records.append(
            {
                "open": price - 0.4,
                "high": price + 0.6,
                "low": price - 0.6,
                "close": price,
                "volume": 1000 + index * 2,
                "timestamp": index,
            }
        )
    return records


def test_trainer_emits_metrics_and_registers_model(tmp_path: Path) -> None:
    settings = dependencies.AiModelOpsSettings(
        artifact_base_path=str(tmp_path / "artifacts"),
        data=dependencies.DataSettings(
            cache_path=str(tmp_path / "cache"),
            default_symbol="BTC-USDT",
            default_interval="1h",
            sequence_length=32,
        ),
    )

    dataset_manager = DatasetManager.from_settings(settings)
    backend = InMemoryEventPublisher()
    publisher = StructuredEventPublisher(
        progress_channel="trainer.progress",
        result_channel="trainer.result",
        backend=backend,
    )
    registry = TrendModelRegistry.from_settings(settings, base_path=tmp_path / "registry")
    evaluator = Evaluator(registry, registry_settings=settings.registry)
    trainer = Trainer(
        dataset_manager=dataset_manager,
        event_publisher=publisher,
        bnn_model=BNNModel(BNNConfig(input_size=6, epochs=3)),
        rl_agent=RLAgent(RLConfig(state_size=6, episodes=5)),
        evaluator=evaluator,
        loop_config=TrainingLoopConfig(synthetic_rows=40, validation_split=0.25, minimum_rows=16),
    )

    checkpoint_manager = CheckpointManager(tmp_path / "artifacts")
    outputs = trainer.start_training(
        "trainer-job",
        {
            "train_records": _sample_records(40),
            "validation_records": _sample_records(20, bias=2.0),
            "synthetic_rows": 40,
        },
        checkpoint_manager,
    )

    assert outputs["data"]["train_rows"] == 32 or outputs["data"]["train_rows"] == 40
    assert outputs["bnn"]["train_loss"] >= 0.0
    assert "policy_score" in outputs["rl"]
    assert outputs["evaluation"]["model_version"].startswith(settings.registry.model_name)

    progress_events = [event.payload for event in backend.iter_events("trainer.progress")]
    stages = {event["stage"] for event in progress_events if "stage" in event}
    assert stages >= {"data", "bnn", "rl", "evaluation"}

    registry_files = list((tmp_path / "registry").glob("*.json"))
    assert registry_files, "evaluation report should be registered"
