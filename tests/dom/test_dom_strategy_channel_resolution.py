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


def test_clear_listener_task_preserves_restarted_dom_listener() -> None:
    strategy = _build_strategy()
    stale_task = object()
    replacement_task = object()

    strategy._listener_task = replacement_task
    strategy._clear_listener_task(stale_task)  # type: ignore[arg-type]

    assert strategy._listener_task is replacement_task


def test_clear_listener_task_removes_current_dom_listener() -> None:
    strategy = _build_strategy()
    current_task = object()

    strategy._listener_task = current_task
    strategy._clear_listener_task(current_task)  # type: ignore[arg-type]

    assert strategy._listener_task is None
