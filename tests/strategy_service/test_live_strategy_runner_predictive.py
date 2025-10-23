from __future__ import annotations

import asyncio

from src.ai_model_ops import schemas
from src.strategies.predictive_strategy import PredictiveStrategy
from src.strategy.base import StrategyManager
from src.strategy.runner import StrategyRunner
from src.strategy_service.live_strategy_runner import (
    PredictiveLiveStrategyRunner,
    PredictiveRuntimeConfig,
)


def _news_provider(symbol: str, timeframe: str, timestamp: int):
    return ({"sentiment": -0.5, "confidence": 0.7, "label": "bearish"},)


def test_live_runner_handles_model_updates_and_activation():
    manager = StrategyManager()
    runner = PredictiveLiveStrategyRunner(
        manager,
        news_signal_provider=_news_provider,
        config=PredictiveRuntimeConfig(
            result_channel="ai_model_ops.result",
            activation_channel="ai_model_ops.model.activated",
            model_name="trend_probability",
            fusion_defaults=schemas.FusionConfig(),
        ),
    )

    result_payload = {
        "status": "succeeded",
        "job_id": "job-1",
        "result": {
            "data": {
                "fusion_strategy": "late",
                "news_features_enabled": True,
                "news_weight": 0.4,
                "news_confidence_threshold": 0.4,
                "news_model_version": "news-v2",
            },
            "bnn": {"posterior_mean": 0.2, "posterior_std": 0.25},
            "rl": {"policy_score": -0.5},
            "evaluation": {"model_version": "trend-v3", "accuracy": 0.72},
        },
    }
    runner.handle_training_result(result_payload)
    runner.handle_activation_event({"model_version": "trend-v3"})

    strategy = PredictiveStrategy(name="predictive")
    strategy.symbol = "BTCUSDT"
    strategy.timeframe = "1h"
    manager.register(strategy)

    captured_orders: list[dict[str, object]] = []

    async def order_handler(_, orders):
        captured_orders.extend(orders)

    async def scenario():
        core = StrategyRunner(manager, order_handler=order_handler)
        await core.start_strategy("predictive")
        await core.dispatch_market_event("predictive", {"timestamp": 1, "price": 100.0})
        await core.dispatch_market_event("predictive", {"timestamp": 2, "price": 70.0})
        await asyncio.sleep(0)
        await core.stop_strategy("predictive")

    asyncio.run(scenario())

    assert captured_orders, "live runner should trigger predictive orders"
    order = captured_orders[0]
    assert order["side"] == "SELL"
    assert order["metadata"]["model_version"] == "trend-v3"
    assert order["metadata"]["news_model_version"] == "news-v2"


def test_live_runner_replays_pending_activation_events():
    manager = StrategyManager()
    runner = PredictiveLiveStrategyRunner(
        manager,
        news_signal_provider=_news_provider,
        config=PredictiveRuntimeConfig(
            result_channel="ai_model_ops.result",
            activation_channel="ai_model_ops.model.activated",
            model_name="trend_probability",
            fusion_defaults=schemas.FusionConfig(),
        ),
    )

    runner.handle_training_result(
        {
            "status": "succeeded",
            "job_id": "job-1",
            "result": {
                "data": {
                    "fusion_strategy": "late",
                    "news_features_enabled": True,
                    "news_weight": 0.3,
                    "news_confidence_threshold": 0.2,
                    "news_model_version": "news-v1",
                },
                "bnn": {"posterior_mean": 0.05, "posterior_std": 0.2},
                "rl": {"policy_score": 0.1},
                "evaluation": {"model_version": "trend-v1", "accuracy": 0.6},
            },
        }
    )

    runner.handle_activation_event({"model_version": "trend-v2"})

    runner.handle_training_result(
        {
            "status": "succeeded",
            "job_id": "job-2",
            "result": {
                "data": {
                    "fusion_strategy": "late",
                    "news_features_enabled": False,
                },
                "bnn": {"posterior_mean": -0.1, "posterior_std": 0.25},
                "rl": {"policy_score": -0.3},
                "evaluation": {"model_version": "trend-v2", "accuracy": 0.7},
            },
        }
    )

    active = runner.repository.get_active()
    assert active.version == "trend-v2"
    assert active.fusion_config.enable_news_features is False
    assert active.fusion_config_provided is True
