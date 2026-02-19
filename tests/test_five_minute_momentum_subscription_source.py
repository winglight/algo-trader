from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy


def test_five_minute_momentum_uses_single_1m_source_interval() -> None:
    strategy = FiveMinuteMomentumStrategy.__new__(FiveMinuteMomentumStrategy)
    strategy.interval = "1m"
    strategy.intervals = ["1m", "5m", "1h"]

    assert strategy._resolve_bar_source_interval("1m") == "1m"
    assert strategy._resolve_bar_source_interval("5m") == "1m"
    assert strategy._resolve_bar_source_interval("1h") == "1m"
    assert strategy._resolve_subscription_intervals() == ["1m"]
