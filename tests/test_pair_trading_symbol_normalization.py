import logging

import pytest

from src.strategies.pair_trading import PairTradingStrategy


def _captured_events(caplog: pytest.LogCaptureFixture) -> list[str]:
    events: list[str] = []
    for record in caplog.records:
        event = getattr(record, "event", None)
        if isinstance(event, str) and event:
            events.append(event)
    return events


@pytest.mark.asyncio
async def test_pair_strategy_normalizes_futures_symbol_and_waits_for_peer(
    caplog: pytest.LogCaptureFixture,
):
    strategy = PairTradingStrategy(name="pair-test")
    caplog.set_level(logging.INFO, logger=f"strategy.{strategy.name}")

    await strategy.on_market_event(
        {
            "symbol": "FUT:MNQZ25",
            "interval": "1m",
            "open": 10.0,
            "close": 10.2,
            "timestamp": "2026-02-26T08:00:00+00:00",
        }
    )

    events = _captured_events(caplog)
    assert "MNQ" in strategy._latest_bars
    assert "pair.market_event.received" in events
    assert "pair.market_event.waiting_for_peer" in events


@pytest.mark.asyncio
async def test_pair_strategy_emits_symbol_mismatch_reason(
    caplog: pytest.LogCaptureFixture,
):
    strategy = PairTradingStrategy(name="pair-test")
    caplog.set_level(logging.INFO, logger=f"strategy.{strategy.name}")

    await strategy.on_market_event(
        {
            "symbol": "QQQ",
            "interval": "1m",
            "open": 100.0,
            "close": 100.4,
        }
    )

    ignored = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "pair.market_event.ignored"
    ]
    assert ignored
    assert any(getattr(record, "reason", None) == "symbol_mismatch" for record in ignored)


@pytest.mark.asyncio
async def test_pair_strategy_emits_spread_computed_when_both_legs_arrive(
    caplog: pytest.LogCaptureFixture,
):
    strategy = PairTradingStrategy(name="pair-test")
    strategy.lookback = 2
    caplog.set_level(logging.INFO, logger=f"strategy.{strategy.name}")

    await strategy.on_market_event(
        {"symbol": "MNQ", "interval": "1m", "open": 10.0, "close": 10.1}
    )
    await strategy.on_market_event(
        {"symbol": "NVDA", "interval": "1m", "open": 20.0, "close": 20.2}
    )

    assert "pair.spread.computed" in _captured_events(caplog)


def test_pair_strategy_emits_submitted_and_blocked_order_events(
    caplog: pytest.LogCaptureFixture,
):
    strategy = PairTradingStrategy(name="pair-test")
    caplog.set_level(logging.INFO, logger=f"strategy.{strategy.name}")

    strategy.produce_signal = lambda *_args, **_kwargs: True  # type: ignore[method-assign]
    strategy._enqueue_entry_signal(
        deviation=0.01,
        spread=0.01,
        average_spread=0.0,
    )
    events = _captured_events(caplog)
    assert "pair.signal.generated" in events
    assert "pair.order.submitted" in events

    caplog.clear()
    strategy.produce_signal = lambda *_args, **_kwargs: False  # type: ignore[method-assign]
    strategy._enqueue_entry_signal(
        deviation=0.01,
        spread=0.01,
        average_spread=0.0,
    )
    assert "pair.order.blocked_by_risk" in _captured_events(caplog)
