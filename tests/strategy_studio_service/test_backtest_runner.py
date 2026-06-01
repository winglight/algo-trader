from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from src.common.schemas.strategy_spec import ExitEngineSpec
from src.strategy_studio_service.backtest_runner import StudioBacktestRunner
from src.strategy_studio_service.backtest_schemas import StudioBacktestRunCreateRequest


def _request(start: datetime) -> StudioBacktestRunCreateRequest:
    return StudioBacktestRunCreateRequest(
        workflowId="mnq_5m_buy_the_dip_mean_reversion",
        symbols=["MNQ"],
        timeframe="5m",
        startTime=start,
        endTime=start + timedelta(days=1),
    )


def _buy_the_dip_workflow(direction: str = "long_only") -> SimpleNamespace:
    return SimpleNamespace(
        nodes=[
            SimpleNamespace(
                type="feature.indicator_pack",
                config={"hmaLen": 21, "rsiLen": 14, "atrLen": 14},
            ),
            SimpleNamespace(
                type="decision.signal_rule_engine",
                config={
                    "strategyType": "mnq_5m_buy_the_dip_mean_reversion",
                    "direction": direction,
                },
            ),
        ]
    )


def _generic_signal_workflow(strategy_type: str = "new_custom_rule_strategy") -> SimpleNamespace:
    return SimpleNamespace(
        nodes=[
            SimpleNamespace(
                type="source.market_bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 300},
            ),
            SimpleNamespace(
                type="feature.indicator_pack",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            SimpleNamespace(
                type="decision.signal_rule_engine",
                config={"strategyType": strategy_type, "direction": "long_short"},
            ),
            SimpleNamespace(
                type="execution.trade_signal_batch",
                config={"publishable": True},
            ),
        ]
    )


def _dip_bars(count: int = 80) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for index in range(count):
        price = 100.0 + (index % 2) * 0.05 if index < 50 else 100.0 - ((index - 49) * 0.8)
        timestamp = start + timedelta(minutes=5 * index)
        rows.append(
            {
                "timestamp": timestamp,
                "open": price + 0.2,
                "high": price + 0.4,
                "low": price - 0.4,
                "close": price,
                "volume": 1000,
            }
        )
    return rows


def _uptrend_bars(count: int = 80) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for index in range(count):
        price = 100.0 + (index * 0.35 if index >= 20 else (index % 2) * 0.05)
        timestamp = start + timedelta(minutes=5 * index)
        rows.append(
            {
                "timestamp": timestamp,
                "open": price - 0.2,
                "high": price + 0.4,
                "low": price - 0.4,
                "close": price,
                "volume": 1000,
            }
        )
    return rows


def test_buy_the_dip_backtest_uses_fast_signal_path() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _dip_bars()

    signals = runner._try_compute_fast_signals(
        _buy_the_dip_workflow(),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert signals is not None
    assert len(signals) == len(bars)
    first_signal = next(item for item in signals if item is not None)
    assert first_signal["action"] == "BUY"
    assert first_signal["reason"] == "buy_the_dip_mean_reversion_setup"
    assert first_signal["symbol"] == "MNQ"


def test_new_signal_rule_engine_strategy_uses_generic_fast_signal_path() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars()

    signals = runner._try_compute_fast_signals(
        _generic_signal_workflow(),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert signals is not None
    assert len(signals) == len(bars)
    first_signal = next(item for item in signals if item is not None)
    assert first_signal["action"] == "BUY"
    assert first_signal["reason"] == "signal_rule_engine"


def test_full_workflow_signal_rows_are_mapped_without_per_bar_replay() -> None:
    class _Engine:
        def __init__(self, signal_timestamp: str) -> None:
            self.calls = 0
            self.signal_timestamp = signal_timestamp

        async def run(self, *_args, **_kwargs) -> SimpleNamespace:
            self.calls += 1
            return SimpleNamespace(
                status="completed",
                output={
                    "signals": [
                        {
                            "timestamp": self.signal_timestamp,
                            "symbol": "MNQ",
                            "action": "BUY",
                            "entryPrice": 101.0,
                        }
                    ]
                },
            )

    runner = object.__new__(StudioBacktestRunner)
    bars = _uptrend_bars()
    engine = _Engine(bars[10]["timestamp"].isoformat())  # type: ignore[union-attr]
    runner._studio_service = SimpleNamespace(_workflow_engine=engine)

    signals = runner._try_compute_fast_signals(
        SimpleNamespace(nodes=[SimpleNamespace(type="strategy.trend_tracker", config={})]),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert engine.calls == 1
    assert signals is not None
    assert signals[10] is not None
    assert signals[10]["action"] == "BUY"


def test_buy_the_dip_fast_signal_path_respects_short_only_filter() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _dip_bars()

    signals = runner._try_compute_fast_signals(
        _buy_the_dip_workflow(direction="short_only"),
        bars,
        _request(bars[0]["timestamp"]),  # type: ignore[arg-type]
    )

    assert signals is not None
    assert all(item is None for item in signals)


def test_precomputed_ee_atr_series_matches_per_bar_estimate() -> None:
    runner = object.__new__(StudioBacktestRunner)
    bars = _dip_bars()
    ee_spec = ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.test",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "scope": "strategy_position",
                "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": "5m", "priceSource": "close"},
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"atrPeriod": 14, "multiplier": 2},
                        }
                    ],
                    "profit": [],
                    "state": [],
                },
            },
        }
    )

    values = runner._estimate_atr_series(bars, ee_spec)

    assert values[0] is None
    for index in (1, 7, 14, 30, len(bars) - 1):
        assert values[index] == runner._estimate_atr(bars, index, ee_spec)
