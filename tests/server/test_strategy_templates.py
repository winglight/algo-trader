from src.server.strategy_templates import discover_local_strategy_templates


def test_discover_local_strategy_templates_includes_known_templates() -> None:
    listing = discover_local_strategy_templates()
    identifiers = {template.identifier for template in listing.templates}
    # Core DOM templates should always be discoverable from src/strategies.
    assert {"dom_momentum", "dom_structure", "mean_reversion"}.issubset(identifiers)
