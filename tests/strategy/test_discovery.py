from src.strategy.resources import StrategyServiceResources
from src.strategy_service.config import StrategyServiceSettings


def test_refresh_templates_discovers_generated_strategy():
    settings = StrategyServiceSettings()
    resources = StrategyServiceResources()
    resources.initialise(settings)

    identifiers = {info.identifier for info in resources.registry.list_templates()}

    assert "test_dom_1" in identifiers
