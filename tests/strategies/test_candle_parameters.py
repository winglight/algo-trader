"""Regression tests for candle-based strategy parameter definitions."""

from src.strategies.templates import MeanReversionStrategy


def test_mean_reversion_strategy_preserves_template_parameters() -> None:
    """Template-specific parameters should remain after candle setup."""

    strategy = MeanReversionStrategy(name="mean_reversion_test")

    definitions = strategy.get_parameter_definitions()

    assert "lookback" in definitions
