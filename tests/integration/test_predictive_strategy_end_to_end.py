from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Mapping

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.ai_model_ops import dependencies as ai_dependencies, schemas
from src.ai_model_ops.main import create_app as create_ai_app
from src.news_service import api as news_api
from src.news_service import dependencies as news_dependencies
from src.strategy.base import StrategyManager
from src.strategy.runner import StrategyRunner
from src.strategy_service.live_strategy_runner import (
    PredictiveLiveStrategyRunner,
    PredictiveRuntimeConfig,
)
from src.strategies.predictive_strategy import PredictiveStrategy


def _write_yaml(path: Path, payload: Mapping[str, object]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_dependencies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ai_config = tmp_path / "ai_model_ops.yml"
    integration_config = tmp_path / "integration.yml"
    news_config = tmp_path / "news_service.yml"

    _write_yaml(
        ai_config,
        {
            "artifact_base_path": str(tmp_path / "artifacts"),
            "progress_channel": "ai_model_ops.progress",
            "result_channel": "ai_model_ops.result",
            "data": {
                "cache_path": str(tmp_path / "cache"),
                "default_symbol": "BTC-USDT",
                "default_interval": "1h",
                "sequence_length": 64,
            },
            "registry": {
                "tracking_uri": f"file:{tmp_path / 'mlruns'}",
                "registry_uri": f"file:{tmp_path / 'mlruns'}",
                "model_name": "trend_probability",
            },
            "news_integration": {
                "activation_channel": "news_service.model.activated",
                "label_template": "{version}",
            },
        },
    )

    _write_yaml(
        integration_config,
        {
            "fusion": {
                "enabled": True,
                "default_strategy": "late",
                "confidence_threshold": 0.55,
                "news_weight": 0.6,
                "news_model_version": "news-v1",
            }
        },
    )

    _write_yaml(
        news_config,
        {
            "default_model_version": "news-v0",
            "model_registry_path": str(tmp_path / "news-models"),
            "publisher": {"signal_channel": "news_service.signals"},
            "inference": {
                "activation_channel": "news_service.model.activated",
                "cache": {"ttl_seconds": 3600, "max_items": 100},
            },
        },
    )

    monkeypatch.setenv("AI_MODEL_OPS_CONFIG", str(ai_config))
    monkeypatch.setenv("AI_MODEL_OPS_INTEGRATION_CONFIG", str(integration_config))
    monkeypatch.setenv("NEWS_SERVICE_CONFIG", str(news_config))

    ai_dependencies._get_container.cache_clear()
    news_dependencies.reset_container_for_tests()


def test_predictive_stack_runs_end_to_end(tmp_path: Path) -> None:
    ai_app = create_ai_app()
    ai_client = TestClient(ai_app)

    news_app = FastAPI()
    news_app.include_router(news_api.router)
    news_client = TestClient(news_app)

    repository = news_dependencies.get_repository()
    repository.register_model_version(
        "news-v1",
        description="integration model",
        metrics={"f1": 0.82},
    )

    activate_response = news_client.post("/news-service/news/models/news-v1/activate")
    assert activate_response.status_code == 200

    activation_bridge = ai_dependencies.get_news_activation_bridge()
    activation_bridge.handle_event("news_service.model.activated", {"version": "news-v1"})

    register_payload = {
        "version": "news-v1",
        "artifact_path": str(tmp_path / "news-models" / "news-v1"),
        "metrics": {"f1": 0.82, "latency": 120},
        "metadata": {
            "score_min": -1.0,
            "score_max": 1.0,
            "embedding_dimension": 128,
            "latency_ms": 120,
        },
    }
    register_response = ai_client.post(
        "/ai-model-ops/news-models/register",
        json=register_payload,
    )
    assert register_response.status_code == 201

    repository.add_news_items(
        [
            {
                "id": "story-1",
                "title": "Market rallies on positive outlook",
                "summary": "Market closes higher across majors.",
                "content": "A broad-based rally lifts crypto markets.",
                "symbols": ["BTC-USDT"],
                "sentiment": 0.7,
                "source": "desk",
                "published_at": datetime.now(UTC).isoformat(),
            }
        ]
    )

    predict_response = news_client.post(
        "/news-service/news/predict",
        json={
            "publish": True,
            "items": [
                {
                    "id": "sig-1",
                    "text": "Markets remain optimistic",
                    "summary": "Optimism continues",
                    "symbols": ["BTC-USDT"],
                    "published_at": datetime.now(UTC).isoformat(),
                }
            ],
        },
    )
    assert predict_response.status_code == 200

    start_at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    end_at = datetime.now(UTC).isoformat()
    train_response = ai_client.post(
        "/ai-model-ops/train_jobs",
        json={
            "symbol": "BTC-USDT",
            "timeframe": "1h",
            "start_at": start_at,
            "end_at": end_at,
            "features": ["ohlcv", "news"],
            "fusion": {"enable_news_features": True},
        },
    )
    assert train_response.status_code == 202
    job_id = train_response.json()["job_id"]

    scheduler = ai_dependencies.get_scheduler()
    scheduler._jobs[job_id]["status"] = "succeeded"  # type: ignore[index]

    publisher = ai_dependencies.get_event_publisher()
    publisher.publish_result(
        job_id,
        status="succeeded",
        result={
            "data": {
                "train_rows": 64,
                "fusion_strategy": "late",
                "news_features_enabled": True,
                "news_weight": 0.6,
                "news_confidence_threshold": 0.55,
                "news_model_version": "news-v1",
            },
            "bnn": {"posterior_mean": 0.18, "posterior_std": 0.12},
            "rl": {"policy_score": 0.25},
            "evaluation": {
                "model_version": "trend-v1",
                "accuracy": 0.91,
                "f1": 0.9,
            },
        },
    )

    activate_model_response = ai_client.post(
        "/ai-model-ops/models/trend_probability/trend-v1/activate",
        json={"reason": "integration-test"},
    )
    assert activate_model_response.status_code == 202

    manager = StrategyManager()

    backend = news_dependencies.get_signal_backend()
    news_settings = news_dependencies.get_settings()

    def _news_provider(symbol: str, timeframe: str, timestamp: int | None):
        signals = []
        for channel, payload in backend.events:
            if channel != news_settings.publisher.signal_channel:
                continue
            if payload.get("type") != "prediction":
                continue
            if symbol not in payload.get("symbols", []):
                continue
            signals.append(
                {
                    "sentiment": float(payload.get("probability", 0.0)),
                    "confidence": float(payload.get("confidence", 1.0)),
                    "label": payload.get("id", "news"),
                }
            )
        return tuple(signals)

    fusion_defaults = ai_dependencies.get_settings().integration.fusion
    runtime_defaults = schemas.FusionConfig(
        enable_news_features=fusion_defaults.enabled,
        strategy=fusion_defaults.strategy,
        confidence_threshold=fusion_defaults.confidence_threshold,
        news_weight=fusion_defaults.news_weight,
        news_model_version=fusion_defaults.news_model_version,
    )

    runner = PredictiveLiveStrategyRunner(
        manager,
        news_signal_provider=_news_provider,
        config=PredictiveRuntimeConfig(
            result_channel="ai_model_ops.result",
            activation_channel="ai_model_ops.model.activated",
            model_name="trend_probability",
            fusion_defaults=runtime_defaults,
        ),
    )

    events = list(publisher.iter_events(ai_dependencies.get_settings().result_channel))
    assert events, "result events should be emitted"
    payloads = [event.payload for event in events]
    payload = next(item for item in payloads if item.get("job_id") == job_id and "result" in item)
    result_payload = payload.get("result", {})
    assert result_payload["evaluation"]["model_version"] == "trend-v1"
    runner.handle_training_result(payload)
    assert "trend-v1" in runner.repository._states  # type: ignore[attr-defined]
    runner.handle_activation_event({"model_version": "trend-v1"})

    strategy = PredictiveStrategy(name="predictive")
    strategy.symbol = "BTC-USDT"
    strategy.default_quantity = 3.6
    manager.register(strategy)

    runner.repository.activate("trend-v1")
    state = runner.repository.get_active()
    assert state.project_probability(0.04) > 0.7

    captured_orders: list[Mapping[str, object]] = []

    async def order_handler(_, orders):
        captured_orders.extend(orders)

    async def scenario():
        core = StrategyRunner(manager, order_handler=order_handler)
        await core.start_strategy("predictive")
        await asyncio.sleep(0)
        await core.dispatch_market_event("predictive", {"timestamp": 1, "price": 100.0})
        await core.dispatch_market_event("predictive", {"timestamp": 2, "price": 104.0})
        await asyncio.sleep(0.05)
        await core.stop_strategy("predictive")

    asyncio.run(scenario())

    assert captured_orders, "strategy should emit orders when probability is high"
    order = captured_orders[0]
    assert order["metadata"]["model_version"] == "trend-v1"
    assert order["metadata"]["news_model_version"] == "news-v1"
    assert isinstance(order["quantity"], int)
    assert order["quantity"] == 3
    assert order["metadata"]["default_quantity_raw"] == 3.6

    overview_response = ai_client.get("/ai-model-ops/overview")
    assert overview_response.status_code == 200
    overview = overview_response.json()
    assert overview["active_model"]["version"] == "trend-v1"
    assert overview["fusion"]["news_model_version"] == "news-v1"
    recent_job_ids = [item["job_id"] for item in overview["recent_results"]]
    assert job_id in recent_job_ids

    news_overview_response = news_client.get("/news-service/news/overview")
    assert news_overview_response.status_code == 200
    news_overview = news_overview_response.json()
    assert news_overview["active_model"]["version"] == "news-v1"
    assert any(entry["symbol"] == "BTC-USDT" for entry in news_overview["symbol_heat"])
    assert news_overview["recent_signals"]
