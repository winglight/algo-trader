import pytest
from types import SimpleNamespace

from src.strategy.exit import ExitConfig, ExitMode
from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy


def test_five_minute_momentum_uses_single_1m_source_interval() -> None:
    strategy = FiveMinuteMomentumStrategy.__new__(FiveMinuteMomentumStrategy)
    strategy.interval = "1m"
    strategy.intervals = ["1m", "5m", "1h"]

    assert strategy._resolve_bar_source_interval("1m") == "1m"
    assert strategy._resolve_bar_source_interval("5m") == "1m"
    assert strategy._resolve_bar_source_interval("1h") == "1m"
    assert strategy._resolve_subscription_intervals() == ["1m"]


def test_five_minute_momentum_push_threshold_min_allows_zero() -> None:
    strategy = FiveMinuteMomentumStrategy()
    definitions = strategy.get_parameter_definitions()
    assert definitions["momentum_push_threshold"]["min"] == 0.0


def test_five_minute_momentum_reuses_fixed_rr_levels_for_same_entry() -> None:
    strategy = FiveMinuteMomentumStrategy()
    strategy.exit_config = ExitConfig(mode=ExitMode.FIXED_RR, risk_amount=10.0, rr_ratio=2.0)
    strategy._active_stop_loss = 110.0
    strategy._active_take_profit = 80.0
    strategy._active_exit_entry_price = 100.0
    strategy._active_exit_position_sign = -1

    result = strategy.evaluate_exit_signal(position=-1.0, entry_price=100.0)

    assert result is not None
    assert result.stop_loss == pytest.approx(110.0)
    assert result.take_profit == pytest.approx(80.0)
    assert result.details == {"reason": "stored_levels"}


def test_five_minute_momentum_recomputes_fixed_rr_levels_for_new_entry() -> None:
    strategy = FiveMinuteMomentumStrategy()
    strategy.exit_config = ExitConfig(mode=ExitMode.FIXED_RR, risk_amount=10.0, rr_ratio=2.0)
    strategy._active_stop_loss = 110.0
    strategy._active_take_profit = 80.0
    strategy._active_exit_entry_price = 100.0
    strategy._active_exit_position_sign = -1

    result = strategy.evaluate_exit_signal(position=-1.0, entry_price=200.0)

    assert result is not None
    assert result.stop_loss == pytest.approx(210.0)
    assert result.take_profit == pytest.approx(180.0)
    assert strategy._active_stop_loss is None
    assert strategy._active_take_profit is None


def test_five_minute_momentum_current_position_falls_back_to_strategy_position() -> None:
    strategy = FiveMinuteMomentumStrategy()
    strategy._position = -3.0
    strategy._dependencies["position_provider"] = lambda _symbol: 0.0
    strategy.risk_manager = SimpleNamespace(current_state=lambda _identifier: {"net_position": 0.0})

    assert strategy._get_current_position() == -3.0
