from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import (
    StrategyServiceResources,
    _build_public_template_seed_config,
    _is_spec_strategy_config,
)
from src.strategies.buy_the_dip import BuyTheDipStrategy
from src.strategies.candle import CandleSubscriptionStrategy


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


def test_public_template_seed_config_skips_base_candle_template() -> None:
    assert _build_public_template_seed_config("CandleSubscriptionStrategy", CandleSubscriptionStrategy) is None


def test_public_template_seed_config_uses_template_defaults_disabled() -> None:
    config = _build_public_template_seed_config("buy_the_dip", BuyTheDipStrategy)

    assert config is not None
    assert config.strategy_type == "buy_the_dip"
    assert config.strategy_origin == "public_template"
    assert config.enabled is False
    assert config.file_path == "src/strategies/buy_the_dip.py"
    assert config.parameters["symbol"] == "ES"
    assert config.primary_symbol == "ES"


def test_seed_public_strategy_templates_is_idempotent() -> None:
    class FakeRepository:
        def __init__(self) -> None:
            self.records: list[object] = []
            self.saved: list[StrategyConfigModel] = []

        async def list(self) -> list[object]:
            return list(self.records)

        async def save(self, config: StrategyConfigModel) -> object:
            self.saved.append(config)
            record = SimpleNamespace(
                id=len(self.records) + 1,
                strategy_type=config.strategy_type,
            )
            self.records.append(record)
            return record

    repository = FakeRepository()
    resources = StrategyServiceResources(repository=repository)
    resources.registry.register(BuyTheDipStrategy, identifier="buy_the_dip")
    resources.registry.register(CandleSubscriptionStrategy, identifier="CandleSubscriptionStrategy")

    async def scenario() -> tuple[list[str], list[str]]:
        first = await resources.seed_public_strategy_templates()
        second = await resources.seed_public_strategy_templates()
        return first, second

    first, second = asyncio.run(scenario())

    assert first == ["buy_the_dip"]
    assert second == []
    assert len(repository.saved) == 1
    assert repository.saved[0].enabled is False
