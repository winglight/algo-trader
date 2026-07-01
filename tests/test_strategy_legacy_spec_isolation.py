from __future__ import annotations

from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import _is_spec_strategy_config


def test_legacy_strategy_service_identifies_spec_origin_configs() -> None:
    config = StrategyConfigModel(
        strategy_type="candle",
        strategy_origin="strategy_spec",
        title="TrendTracker 2.1 Pro",
        parameters={},
    )

    assert _is_spec_strategy_config(config) is True


def test_legacy_strategy_service_identifies_spec_payload_configs() -> None:
    config = StrategyConfigModel(
        strategy_type="candle",
        strategy_origin="internal",
        title="TrendTracker 2.1 Pro",
        parameters={"kind": "StrategySpec", "simulationSpec": {"enabled": True}},
    )

    assert _is_spec_strategy_config(config) is True


def test_legacy_strategy_service_allows_internal_non_spec_configs() -> None:
    config = StrategyConfigModel(
        strategy_type="candle",
        strategy_origin="internal",
        title="Internal Candle",
        parameters={"symbol": "MNQ"},
    )

    assert _is_spec_strategy_config(config) is False
