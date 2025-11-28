import pytest

from src.strategies.templates import MeanReversionStrategy


def _activate_guards(strategy: MeanReversionStrategy) -> None:
    strategy.breaker_tripped = True
    strategy.cooldown_seconds = 100.0
    strategy._cooldown_until = strategy._monotonic_now() + 100.0
    strategy.signal_frequency_seconds = 100.0
    strategy._last_signal_wall = strategy._wall_clock_now()


def test_exit_bypass_for_long_position() -> None:
    strategy = MeanReversionStrategy(name="mrs-long", symbol="ES")
    strategy._position = 1
    _activate_guards(strategy)

    ok = strategy.queue_order({"side": "SELL", "quantity": 1, "symbol": "ES"})
    assert ok is True

    with strategy._pending_orders_lock:
        assert len(strategy._pending_orders) == 1


def test_entry_blocked_by_breaker() -> None:
    strategy = MeanReversionStrategy(name="mrs-entry", symbol="ES")
    strategy._position = 0
    _activate_guards(strategy)

    ok = strategy.queue_order({"side": "SELL", "quantity": 1, "symbol": "ES"})
    assert ok is False


def test_exit_bypass_for_short_position() -> None:
    strategy = MeanReversionStrategy(name="mrs-short", symbol="ES")
    strategy._position = -1
    _activate_guards(strategy)

    ok = strategy.queue_order({"side": "BUY", "quantity": 1, "symbol": "ES"})
    assert ok is True

    with strategy._pending_orders_lock:
        assert len(strategy._pending_orders) == 1