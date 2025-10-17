from src.strategy.resources import StrategyServiceResources


def test_refresh_templates_discovers_generated_strategy(strategy_settings_factory):
    settings = strategy_settings_factory({"publish_status_events": False})
    resources = StrategyServiceResources()
    resources.initialise(settings)

    identifiers = {info.identifier for info in resources.registry.list_templates()}

    assert "test_dom_1" in identifiers
