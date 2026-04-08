from __future__ import annotations

from src.strategies.strategy_studio_signal_strategy import StrategyStudioSignalStrategy
from src.strategy.registry import StrategyConfigModel, StrategyRegistry


def test_registry_create_instance_supports_strategy_studio_list_parameters() -> None:
    registry = StrategyRegistry()
    registry.register(StrategyStudioSignalStrategy)

    config = StrategyConfigModel(
        strategy_type="strategy_studio_signal",
        title="Strategy Studio Test",
        description="Strategy Studio workflow execution strategy.",
        enabled=True,
        parameters={
            "workflow_id": "trend-tracker-v1",
            "signal_source": "strategy_studio",
            "default_quantity": 1,
            "holding_period_days": 5,
            "execution_interval": "1h",
            "analysis_interval": "1d",
            "symbol_whitelist": [],
        },
    )

    strategy = registry.create_instance(config)

    assert isinstance(strategy, StrategyStudioSignalStrategy)
    assert strategy.workflow_id == "trend-tracker-v1"
    assert strategy.signal_source == "strategy_studio"
    assert strategy.default_quantity == 1
    assert strategy.symbol_whitelist == []
