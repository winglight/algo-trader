from src.strategies.dom import DOMSubscriptionStrategy


def _build_strategy(**kwargs):
    strategy = DOMSubscriptionStrategy(name="DomTest")
    for key, value in kwargs.items():
        setattr(strategy, key, value)
    return strategy


def test_resolve_channel_with_subscription_id_returns_exact_channel():
    strategy = _build_strategy(
        dom_channel="market.dom",
        symbol="MES",
        subscription_id="MES",
        redis_channel_prefix="",
    )
    assert strategy._resolve_channel(strategy.dom_channel) == "market.dom-MES"


def test_resolve_channel_with_trailing_dash_base_returns_exact_channel():
    strategy = _build_strategy(
        dom_channel="market.dom-",
        symbol="MES",
        subscription_id="MES",
        redis_channel_prefix="",
    )
    assert strategy._resolve_channel(strategy.dom_channel) == "market.dom-MES"


def test_resolve_channel_without_identifier_uses_suffix_wildcard():
    strategy = _build_strategy(
        dom_channel="market.dom",
        symbol="",
        subscription_id=None,
        redis_channel_prefix="",
    )
    assert strategy._resolve_channel(strategy.dom_channel) == "market.dom-*"
