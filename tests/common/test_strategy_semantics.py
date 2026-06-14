from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.common.risk_semantics import evaluate_mtf_alignment
from src.common.strategy_semantics import (
    compute_trend_bias_series,
    latest_trend_at_or_before,
    trend_bias_context_at,
)
from src.strategy_studio_service.backtest_runner import StudioBacktestRunner
from src.strategy_studio_service.simulation_runner import StudioSimulationRunner


def _convex_up_bars(count: int, *, start: datetime, step: timedelta) -> list[dict[str, object]]:
    bars: list[dict[str, object]] = []
    for index in range(count):
        close = 100.0 + float(index * index)
        timestamp = start + (step * index)
        bars.append(
            {
                "timestamp": timestamp,
                "time": timestamp,
                "open": close - 0.5,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 1000 + index,
            }
        )
    return bars


def test_trend_bias_context_matches_backtest_and_simulation_adapters() -> None:
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    bars = _convex_up_bars(20, start=start, step=timedelta(hours=1))
    timestamp = start + timedelta(hours=19)
    config = {"hmaLen": 8}
    shared = trend_bias_context_at(bars, timestamp.isoformat(), config)
    series = compute_trend_bias_series(bars, config)

    backtest = object.__new__(StudioBacktestRunner)
    simulation = object.__new__(StudioSimulationRunner)

    backtest_series = backtest._compute_trend_bias_series(bars, config)
    backtest_bias = backtest._latest_trend_at_or_before(backtest_series, timestamp)
    simulation_bias, simulation_status = simulation._trend_bias_context_at(bars, timestamp.isoformat(), config)

    assert shared.status == "ready"
    assert shared.bias == "long"
    assert latest_trend_at_or_before(series, timestamp) == "long"
    assert backtest_bias == shared.bias
    assert simulation_bias == shared.bias
    assert simulation_status == shared.status


def test_trend_bias_context_distinguishes_warmup_from_missing_bars() -> None:
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    warmup = trend_bias_context_at(
        _convex_up_bars(3, start=start, step=timedelta(hours=1)),
        (start + timedelta(hours=2)).isoformat(),
        {"hmaLen": 8},
    )
    no_bars = trend_bias_context_at([], start.isoformat(), {"hmaLen": 8})

    assert warmup.status == "warmup"
    assert warmup.bias is None
    assert no_bars.status == "no_bars"
    assert no_bars.bias is None


def test_shared_mtf_alignment_blocks_missing_htf_only_when_configured() -> None:
    neutral = evaluate_mtf_alignment(
        direction="long",
        primary_bias="long",
        higher_bias=None,
        require_alignment=True,
        block_on_misalignment=True,
        block_on_missing_htf=False,
    )
    blocked = evaluate_mtf_alignment(
        direction="long",
        primary_bias="long",
        higher_bias=None,
        require_alignment=True,
        block_on_misalignment=True,
        block_on_missing_htf=True,
    )

    assert neutral.state == "pass"
    assert neutral.hard_failures == ()
    assert blocked.state == "missing"
    assert blocked.hard_failures == ("MTF higher-timeframe trend input missing.",)
