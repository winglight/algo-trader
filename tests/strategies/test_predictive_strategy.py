from __future__ import annotations

import asyncio

from src.ai_model_ops import schemas
from src.strategies.predictive_strategy import (
    PredictiveModelRepository,
    PredictiveModelState,
    PredictiveStrategy,
)


async def _run_strategy(strategy: PredictiveStrategy, events: list[dict[str, object]]):
    started = strategy.start()
    assert started
    await strategy.on_start()
    for payload in events:
        await strategy.on_market_event(payload)
    orders = await strategy.generate_orders()
    await strategy.on_stop()
    strategy.stop()
    return orders


def _news_provider(symbol: str, timeframe: str, timestamp: int):
    return (
        {"sentiment": 0.8, "confidence": 0.9, "label": "positive"},
        {"sentiment": 0.4, "confidence": 0.6, "label": "neutral"},
    )


def test_predictive_strategy_generates_orders_with_news_fusion():
    repository = PredictiveModelRepository()
    fusion_config = schemas.FusionConfig(
        enable_news_features=True,
        strategy=schemas.FusionStrategy.MID,
        confidence_threshold=0.5,
        news_weight=0.6,
        news_model_version="news-v1",
    )
    repository.upsert(
        PredictiveModelState(
            version="trend-v1",
            posterior_mean=0.15,
            posterior_std=0.2,
            policy_score=0.8,
            fusion_config=fusion_config,
        )
    )
    repository.activate("trend-v1")

    strategy = PredictiveStrategy(name="predictive")
    strategy.symbol = "BTCUSDT"
    strategy.timeframe = "1h"
    strategy.set_dependencies(
        predictive_model_repository=repository,
        news_signal_provider=_news_provider,
    )

    orders = asyncio.run(
        _run_strategy(
            strategy,
            [
                {"timestamp": 1, "price": 100.0},
                {"timestamp": 2, "price": 103.0},
            ],
        )
    )

    assert orders, "expected predictive strategy to emit an order"
    order = orders[0]
    assert order["side"] == "BUY"
    metadata = order["metadata"]
    assert metadata["model_version"] == "trend-v1"
    assert metadata["news_enabled"] is True
    assert metadata["news_confidence"] > 0.0
    assert metadata["fusion_strategy"] == "mid"


def test_predictive_strategy_updates_on_new_activation():
    repository = PredictiveModelRepository()
    repository.upsert(
        PredictiveModelState(
            version="trend-v1",
            posterior_mean=0.05,
            posterior_std=0.3,
            policy_score=0.2,
            fusion_config=schemas.FusionConfig(),
        )
    )
    repository.activate("trend-v1")

    strategy = PredictiveStrategy(name="predictive")
    strategy.symbol = "ETHUSDT"
    strategy.timeframe = "1h"
    strategy.set_dependencies(predictive_model_repository=repository)

    async def scenario():
        started = strategy.start()
        assert started
        await strategy.on_start()
        await strategy.on_market_event({"timestamp": 1, "price": 200.0})
        await strategy.on_market_event({"timestamp": 2, "price": 180.0})
        first = await strategy.generate_orders()

        repository.upsert(
            PredictiveModelState(
                version="trend-v2",
                posterior_mean=-0.2,
                posterior_std=0.15,
                policy_score=-0.6,
                fusion_config=schemas.FusionConfig(),
            )
        )
        repository.activate("trend-v2")

        await strategy.on_market_event({"timestamp": 3, "price": 150.0})
        await strategy.on_market_event({"timestamp": 4, "price": 130.0})
        second = await strategy.generate_orders()
        await strategy.on_stop()
        strategy.stop()
        return first, second

    first_orders, second_orders = asyncio.run(scenario())
    assert first_orders, "initial model should emit an order"
    assert second_orders, "updated model should emit an order"
    assert second_orders[0]["side"] == "SELL"
    assert second_orders[0]["metadata"]["model_version"] == "trend-v2"


def test_predictive_strategy_clamps_fractional_default_quantity():
    repository = PredictiveModelRepository()
    repository.upsert(
        PredictiveModelState(
            version="trend-v1",
            posterior_mean=0.2,
            posterior_std=0.1,
            policy_score=0.6,
            fusion_config=schemas.FusionConfig(enable_news_features=False),
        )
    )
    repository.activate("trend-v1")

    strategy = PredictiveStrategy(name="predictive")
    strategy.symbol = "ETHUSDT"
    strategy.timeframe = "1h"
    strategy.default_quantity = 2.75
    assert strategy.default_quantity == 2
    strategy.set_dependencies(predictive_model_repository=repository)

    orders = asyncio.run(
        _run_strategy(
            strategy,
            [
                {"timestamp": 1, "price": 1000.0},
                {"timestamp": 2, "price": 1100.0},
            ],
        )
    )

    assert orders, "expected predictive strategy to emit an order"
    order = orders[0]
    assert isinstance(order["quantity"], int)
    assert order["quantity"] == 2
    assert order["metadata"]["default_quantity_raw"] == 2.75
