from __future__ import annotations

from ati_shared_sdk.common.market_data.bootstrap import _normalise_stream_name as _normalise_market_stream_name
from src.strategy.resources import _normalise_stream_name as _normalise_strategy_stream_name


def test_strategy_stream_normaliser_ignores_non_market_stream_name() -> None:
    assert _normalise_strategy_stream_name("news_signal") is None


def test_market_bootstrap_stream_normaliser_ignores_non_market_stream_name() -> None:
    assert _normalise_market_stream_name("news_signal") is None
