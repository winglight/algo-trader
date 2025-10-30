from __future__ import annotations

from pathlib import Path
from typing import Iterable

import pytest

from src.ai_model_ops import schemas
from src.ai_model_ops.dependencies import (
    AiModelOpsSettings,
    DataSettings,
    FusionDefaults,
    IntegrationSettings,
    NewsIntegrationSettings,
    RegistrySettings,
    ServiceRegistrySettings,
)
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import InMemoryEventPublisher, StructuredEventPublisher
from src.ai_model_ops.runtime.training_runner import TrainingRunner
from src.ai.trend_probability.registry import TrendModelRegistry
from src.ai.trend_probability.training.trainer import Trainer as TrendTrainer


def _minute_rows(start_price: float, count: int, *, base_timestamp: int = 1_700_000_000) -> Iterable[dict[str, float]]:
    price = start_price
    for index in range(count):
        drift = 0.15 if index % 2 == 0 else -0.05
        open_price = price
        close_price = price + drift
        high_price = max(open_price, close_price) + 0.1
        low_price = min(open_price, close_price) - 0.1
        volume = 1000.0 + index * 3.0
        yield {
            "open": round(open_price, 6),
            "high": round(high_price, 6),
            "low": round(low_price, 6),
            "close": round(close_price, 6),
            "volume": round(volume, 6),
            "timestamp": base_timestamp + index * 60,
        }
        price = close_price


@pytest.mark.integration
@pytest.mark.minute_models
def test_minute_pipeline_end_to_end(tmp_path: Path) -> None:
    artifacts_dir = tmp_path / "artifacts"
    cache_dir = tmp_path / "cache"
    registry_dir = tmp_path / "registry"
    checkpoints_dir = artifacts_dir / "checkpoints"
    for path in (artifacts_dir, cache_dir, registry_dir, checkpoints_dir):
        path.mkdir(parents=True, exist_ok=True)

    settings = AiModelOpsSettings(
        namespace="ai_model_ops",
        progress_channel="minute.progress",
        result_channel="minute.result",
        artifact_base_path=str(artifacts_dir),
        default_resource_template="minute-small",
        default_hyperparam_algorithm="bayesian",
        resource_templates_path=str(tmp_path / "resource_templates.json"),
        data=DataSettings(
            cache_path=str(cache_dir),
            default_symbol="BTC-USDT",
            default_interval="1m",
            sequence_length=48,
        ),
        registry=RegistrySettings(
            tracking_uri="file:minute-tracking",
            registry_uri="file:minute-registry",
            model_name="minute_tft",
        ),
        news_integration=NewsIntegrationSettings(
            activation_channel="news.minute.activated",
            default_latency_ms=150,
            label_template="{version}",
        ),
        integration=IntegrationSettings(
            fusion=FusionDefaults(
                enabled=True,
                strategy=schemas.FusionStrategy.LATE,
                confidence_threshold=0.55,
                news_weight=0.6,
                news_model_version="minute-news-v1",
                signal_cache_path=str(tmp_path / "signals.json"),
            )
        ),
        service_registry=ServiceRegistrySettings(),
    )

    event_backend = InMemoryEventPublisher()
    event_publisher = StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=event_backend,
    )

    registry = TrendModelRegistry(
        tracking_uri=settings.registry.tracking_uri,
        registry_uri=settings.registry.registry_uri,
        storage_path=registry_dir,
    )

    trainer = TrendTrainer.from_settings(settings, event_publisher=event_publisher, registry=registry)
    runner = TrainingRunner(
        stages=trainer.build_stage_definitions(),
        checkpoint_manager=CheckpointManager(checkpoints_dir),
        event_publisher=event_publisher,
    )

    rows = list(_minute_rows(100.0, 48))
    payload = {
        "synthetic_rows": len(rows),
        "train_records": rows[:32],
        "validation_records": rows[32:],
        "fusion": {
            "enable_news_features": True,
            "strategy": "late",
            "confidence_threshold": 0.55,
            "news_weight": 0.6,
        },
    }

    job_id = "minute-pipeline"
    result = runner.execute(job_id, payload)
    evaluation = result.stage_outputs["evaluation"]

    assert evaluation["model_version"].startswith(settings.registry.model_name)
    assert evaluation["policy_score"] != 0.0
    versions = registry.list_versions(settings.registry.model_name)
    assert len(versions) == 1
    registered = versions[0]
    assert registered.job_id == job_id
    assert registered.metrics["accuracy"] >= 0.0
    assert registered.metrics["avg_probability"] >= 0.0
