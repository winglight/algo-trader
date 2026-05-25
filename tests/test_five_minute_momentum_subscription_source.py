import pytest
from types import SimpleNamespace
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from src.strategy.exit import ExitConfig, ExitMode
from src.strategies.brr_strategy import BRRStrategy
from src.strategies.buy_the_dip import BuyTheDipStrategy
from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy
from src.strategies.orb_fvg import OpeningRangeBreakoutStrategy
from src.strategies.stage_graph_spec_strategy import StageGraphSpecStrategy


def test_five_minute_momentum_subscribes_direct_execution_intervals() -> None:
    strategy = FiveMinuteMomentumStrategy.__new__(FiveMinuteMomentumStrategy)
    strategy.interval = "5m"
    strategy.intervals = ["5m", "1h"]

    assert strategy._resolve_bar_source_interval("5m") == "5m"
    assert strategy._resolve_bar_source_interval("1h") == "1h"
    assert strategy._resolve_subscription_intervals() == ["5m", "1h"]


def test_generic_candle_strategy_subscribes_requested_intervals_directly() -> None:
    strategy = BuyTheDipStrategy.__new__(BuyTheDipStrategy)
    strategy.interval = "5m"
    strategy.intervals = ["5m", "30m", "4h", "1d", "1M"]

    assert strategy._resolve_bar_source_interval("5m") == "5m"
    assert strategy._resolve_bar_source_interval("30m") == "30m"
    assert strategy._resolve_bar_source_interval("4h") == "4h"
    assert strategy._resolve_bar_source_interval("1d") == "1d"
    assert strategy._resolve_bar_source_interval("1M") == "1mo"
    assert strategy._resolve_subscription_intervals() == ["5m", "30m", "4h", "1d", "1mo"]


def test_legacy_templates_do_not_emit_base_exit_orders() -> None:
    assert BuyTheDipStrategy.use_base_exit is False
    assert FiveMinuteMomentumStrategy.use_base_exit is False


def test_orb_fvg_ignores_interval_drift_and_keeps_1m_runtime() -> None:
    strategy = OpeningRangeBreakoutStrategy(symbol="MNQ", interval="5m")

    assert strategy.interval == "1m"
    assert strategy.intervals == ["1m"]

    definitions = strategy.get_parameter_definitions()
    assert definitions["interval"]["readonly"] is True
    assert definitions["interval"]["default"] == "1m"
    assert definitions["intervals"]["readonly"] is True
    assert definitions["intervals"]["default"] == ["1m"]

def test_brr_subscribes_direct_entry_and_trend_intervals() -> None:
    strategy = BRRStrategy(symbol="M2K", interval="5m", entry_timeframe="5m")

    assert strategy.interval == "5m"
    assert set(strategy.intervals) == {"5m", "30m"}
    assert strategy._resolve_subscription_intervals() == ["5m", "30m"]

    definitions = strategy.get_parameter_definitions()
    assert definitions["interval"]["readonly"] is True
    assert definitions["interval"]["default"] == "5m"


def test_stage_graph_spec_strategy_uses_spec_subscriptions_directly() -> None:
    strategy = StageGraphSpecStrategy()
    strategy.apply_parameter_updates(
        {
            "strategy_spec": {
                "apiVersion": "winglight.trade/v0",
                "kind": "StrategySpec",
                "metadata": {
                    "workflowId": "wf-trend-coded",
                    "name": "Trend Coded Signal",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "MNQ:bars:5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "historyLookback": "10d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "stageGraphSpec": {
                    "nodes": [
                        {
                            "nodeId": "bars-source",
                            "type": "source.market_bars",
                            "title": "Market Bars",
                            "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 20},
                        }
                    ],
                    "edges": [],
                    "outputNodeId": "bars-source",
                },
            }
        }
    )

    assert strategy.symbol == "MNQ"
    assert strategy.interval == "5m"
    assert strategy.intervals == ["5m"]
    assert strategy._resolve_subscription_intervals() == ["5m"]


@pytest.mark.asyncio
async def test_stage_graph_spec_strategy_infers_futures_contract_metadata() -> None:
    strategy = StageGraphSpecStrategy()
    strategy.identifier = 18
    strategy.apply_parameter_updates(
        {
            "strategy_spec": {
                "apiVersion": "winglight.trade/v0",
                "kind": "StrategySpec",
                "metadata": {
                    "workflowId": "wf-trend-coded",
                    "name": "Trend Coded Signal",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "MNQ:bars:5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "historyLookback": "10d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "stageGraphSpec": {
                    "nodes": [
                        {
                            "nodeId": "bars-source",
                            "type": "source.market_bars",
                            "title": "Market Bars",
                            "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 20},
                        }
                    ],
                    "edges": [],
                    "outputNodeId": "bars-source",
                },
            }
        }
    )

    candle = {
        "is_closed": True,
        "interval": "5m",
        "end": datetime(2024, 1, 4, 8, 55, tzinfo=timezone.utc),
    }
    output = {
        "signals": [
            {
                "symbol": "MNQ",
                "action": "BUY",
                "reason": "trend_breakout",
                "confidence": 0.81,
            }
        ]
    }

    await strategy._emit_trade_signals(output, candle=candle)

    orders = await strategy.generate_orders()

    assert len(orders) == 1
    assert orders[0]["symbol"] == "MNQ"
    assert orders[0]["sec_type"] == "FUT"
    assert orders[0]["exchange"] == "CME"
    assert orders[0]["metadata"]["sec_type"] == "FUT"
    assert orders[0]["metadata"]["exchange"] == "CME"


@pytest.mark.asyncio
async def test_stage_graph_spec_strategy_accepts_nested_signal_output() -> None:
    strategy = StageGraphSpecStrategy()
    strategy.identifier = 19
    strategy.apply_parameter_updates(
        {
            "strategy_spec": {
                "apiVersion": "winglight.trade/v0",
                "kind": "StrategySpec",
                "metadata": {
                    "workflowId": "wf-nested-signals",
                    "name": "Nested Signals",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "MNQ:bars:5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "historyLookback": "10d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "stageGraphSpec": {
                    "nodes": [],
                    "edges": [],
                    "outputNodeId": "trade-plan",
                },
            }
        }
    )

    candle = {
        "is_closed": True,
        "interval": "5m",
        "end": datetime(2024, 1, 4, 8, 55, tzinfo=timezone.utc),
    }
    output = {
        "type": "trade_signal_batch",
        "data": {
            "signals": [
                {
                    "symbol": "MNQ",
                    "action": "BUY",
                    "reason": "nested_signal",
                    "confidence": 0.8,
                }
            ],
            "latestSignal": {
                "symbol": "MNQ",
                "action": "BUY",
                "reason": "nested_signal",
                "confidence": 0.8,
            },
        },
    }

    await strategy._emit_trade_signals(output, candle=candle)

    orders = await strategy.generate_orders()

    assert len(orders) == 1
    assert orders[0]["symbol"] == "MNQ"
    assert orders[0]["side"] == "BUY"


@pytest.mark.asyncio
async def test_stage_graph_spec_strategy_ignores_historical_only_signal_output() -> None:
    strategy = StageGraphSpecStrategy()
    strategy.identifier = 20
    strategy.apply_parameter_updates(
        {
            "strategy_spec": {
                "apiVersion": "winglight.trade/v0",
                "kind": "StrategySpec",
                "metadata": {
                    "workflowId": "wf-runtime-signals-only",
                    "name": "Runtime Signals Only",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "MNQ:bars:5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "historyLookback": "10d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "stageGraphSpec": {
                    "nodes": [],
                    "edges": [],
                    "outputNodeId": "trade-plan",
                },
            }
        }
    )

    candle = {
        "is_closed": True,
        "interval": "5m",
        "end": datetime(2024, 1, 4, 9, 0, tzinfo=timezone.utc),
    }
    output = {
        "signals": [
            {
                "symbol": "MNQ",
                "action": "BUY",
                "reason": "historical_signal",
                "timestamp": "2024-01-04T08:55:00+00:00",
            }
        ],
        "runtimeSignals": [],
        "latestSignal": None,
    }

    await strategy._emit_trade_signals(output, candle=candle)

    orders = await strategy.generate_orders()

    assert orders == []


@pytest.mark.asyncio
async def test_stage_graph_spec_strategy_dedupes_same_closed_bar_runs() -> None:
    strategy = StageGraphSpecStrategy()
    strategy.apply_parameter_updates(
        {
            "strategy_spec": {
                "apiVersion": "winglight.trade/v0",
                "kind": "StrategySpec",
                "metadata": {
                    "workflowId": "wf-trend-guardrails",
                    "name": "Trend Guardrails Workflow",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "MNQ:bars:5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "historyLookback": "10d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "stageGraphSpec": {
                    "nodes": [
                        {
                            "nodeId": "bars-source",
                            "type": "source.market_bars",
                            "title": "Market Bars",
                            "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 20},
                        },
                        {
                            "nodeId": "decision",
                            "type": "decision.signal_rule_engine",
                            "title": "Decision",
                            "config": {"strategyType": "stock_swing_trend_breakout_research", "direction": "long_only"},
                        },
                        {
                            "nodeId": "trade-signal-batch",
                            "type": "execution.trade_signal_batch",
                            "title": "Trade Signal Batch",
                            "config": {},
                        },
                    ],
                    "edges": [
                        {
                            "fromNodeId": "bars-source",
                            "toNodeId": "decision",
                            "toInputKey": "features",
                            "fromPath": "$.data",
                        },
                        {
                            "fromNodeId": "decision",
                            "toNodeId": "trade-signal-batch",
                            "toInputKey": "decision",
                            "fromPath": "$.data",
                        },
                    ],
                    "outputNodeId": "trade-signal-batch",
                },
            }
        }
    )
    strategy._candles["5m"].append(
        {
            "symbol": "MNQ",
            "interval": "5m",
            "timeframe": "5m",
            "close": 100.0,
            "end": datetime(2024, 1, 4, 8, 55, tzinfo=timezone.utc),
        }
    )
    engine = AsyncMock()
    engine.run = AsyncMock(
        return_value=SimpleNamespace(
            status="completed",
            output={
                "signals": [
                    {
                        "symbol": "MNQ",
                        "action": "BUY",
                        "reason": "trend_breakout",
                        "confidence": 0.81,
                        "timestamp": "2024-01-04T08:55:00+00:00",
                    }
                ]
            },
            error=None,
        )
    )
    strategy._ensure_workflow_engine = lambda: engine

    candle = {
        "is_closed": True,
        "interval": "5m",
        "timeframe": "5m",
        "end": "2024-01-04T08:55:00+00:00",
    }

    await strategy.on_candle(candle)
    await strategy.on_candle(candle)

    assert engine.run.await_count == 1


@pytest.mark.asyncio
async def test_stage_graph_spec_strategy_runs_without_prefilled_local_bars() -> None:
    strategy = StageGraphSpecStrategy()
    strategy.apply_parameter_updates(
        {
            "strategy_spec": {
                "apiVersion": "winglight.trade/v0",
                "kind": "StrategySpec",
                "metadata": {
                    "workflowId": "wf-history-fetch",
                    "name": "History Fetch Workflow",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "MNQ:bars:1h",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "1h",
                            "historyLookback": "30d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "stageGraphSpec": {
                    "nodes": [
                        {
                            "nodeId": "bars-source",
                            "type": "source.market_bars",
                            "title": "Market Bars",
                            "config": {"symbol": "MNQ", "timeframe": "1h", "lookbackBars": 200},
                        }
                    ],
                    "edges": [],
                    "outputNodeId": "bars-source",
                },
            }
        }
    )
    engine = AsyncMock()
    engine.run = AsyncMock(
        return_value=SimpleNamespace(
            status="completed",
            output={"signals": []},
            error=None,
        )
    )
    strategy._ensure_workflow_engine = lambda: engine

    await strategy.on_candle(
        {
            "is_closed": True,
            "interval": "1h",
            "timeframe": "1h",
            "end": "2024-01-04T09:00:00+00:00",
        }
    )

    assert engine.run.await_count == 1
    assert engine.run.await_args.kwargs["inputs"] == {}


@pytest.mark.asyncio
async def test_stage_graph_spec_strategy_does_not_inline_cached_bars_into_market_nodes() -> None:
    strategy = StageGraphSpecStrategy()
    strategy.apply_parameter_updates(
        {
            "strategy_spec": {
                "apiVersion": "winglight.trade/v0",
                "kind": "StrategySpec",
                "metadata": {
                    "workflowId": "wf-history-source-of-truth",
                    "name": "History Source Of Truth",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": "MNQ:bars:5m",
                            "symbol": "MNQ",
                            "stream": "bars",
                            "timeframe": "5m",
                            "historyLookback": "10d",
                            "realtimeRequired": True,
                        }
                    ]
                },
                "stageGraphSpec": {
                    "nodes": [
                        {
                            "nodeId": "bars-source",
                            "type": "source.market_bars",
                            "title": "Market Bars",
                            "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 20},
                        }
                    ],
                    "edges": [],
                    "outputNodeId": "bars-source",
                },
            }
        }
    )
    strategy._candles["5m"].append(
        {
            "symbol": "MNQ",
            "interval": "5m",
            "timeframe": "5m",
            "close": 100.0,
            "end": datetime(2024, 1, 4, 8, 55, tzinfo=timezone.utc),
        }
    )
    engine = AsyncMock()
    engine.run = AsyncMock(
        return_value=SimpleNamespace(
            status="completed",
            output={"signals": []},
            error=None,
        )
    )
    strategy._ensure_workflow_engine = lambda: engine

    await strategy.on_candle(
        {
            "is_closed": True,
            "interval": "5m",
            "timeframe": "5m",
            "end": "2024-01-04T08:55:00+00:00",
        }
    )

    assert engine.run.await_count == 1
    assert engine.run.await_args.kwargs["inputs"] == {}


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


def test_resolve_position_state_prefers_non_zero_strategy_position_over_flat_risk_state() -> None:
    strategy = FiveMinuteMomentumStrategy(symbol="MNQ")
    strategy._position = -1.0
    strategy._entry_price = 16549.75
    strategy.risk_manager = SimpleNamespace(
        current_state=lambda _identifier: {"net_position": 0.0, "avg_entry_price": None}
    )

    position, entry_price = strategy._resolve_position_state()

    assert position == pytest.approx(-1.0)
    assert entry_price == pytest.approx(16549.75)


def test_five_minute_momentum_respects_forced_trade_quantity_before_risk_sizing() -> None:
    strategy = FiveMinuteMomentumStrategy(symbol="MNQ")
    strategy.exit_config = ExitConfig(mode=ExitMode.FIXED_RR, risk_amount=40.0, rr_ratio=2.0)
    strategy._force_trade_quantity = 4

    quantity = strategy._determine_quantity(price=16549.75, stop_loss_price=16589.75)

    assert quantity == 4


@pytest.mark.asyncio
async def test_five_minute_momentum_entry_order_preserves_active_exit_levels() -> None:
    strategy = FiveMinuteMomentumStrategy(symbol="MNQ")
    strategy.exit_config = ExitConfig(mode=ExitMode.FIXED_RR, risk_amount=40.0, rr_ratio=2.0)

    strategy._submit_order(
        side="SELL",
        entry=16549.75,
        stop=16589.75,
        target=16469.75,
        candle={"end": datetime(2024, 1, 4, 8, 55, tzinfo=timezone.utc)},
        reason="test_entry",
        metrics={},
    )

    orders = await strategy.generate_orders()

    assert orders
    assert orders[0]["metadata"]["entry_price_hint"] == pytest.approx(16549.75)
    assert strategy._active_stop_loss == pytest.approx(16589.75)
    assert strategy._active_take_profit == pytest.approx(16469.75)


@pytest.mark.asyncio
async def test_close_position_uses_inverse_of_closing_side_when_position_unknown() -> None:
    strategy = FiveMinuteMomentumStrategy(symbol="MNQ")
    strategy._dependencies["position_provider"] = lambda _symbol: 0.0
    strategy.risk_manager = SimpleNamespace(current_state=lambda _identifier: {"net_position": 0.0})
    strategy.queue_order(
        {
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1.0,
            "order_type": "MARKET",
            "reason": "test_close_short",
            "metadata": {"close_position": True},
        }
    )

    orders = await strategy.generate_orders()

    assert orders
    assert orders[0]["side"] == "BUY"
    assert orders[0]["quantity"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_generic_candle_handler_uses_simulated_wall_clock_for_backtest_bars() -> None:
    strategy = BuyTheDipStrategy(symbol="MNQ", interval="5m")
    target_end = datetime(2024, 1, 4, 9, 0, tzinfo=timezone.utc)
    strategy.allow_history_replay_orders = True
    strategy._wall_clock_now = lambda: target_end.timestamp()

    await strategy._invoke_candle_handlers(
        {
            "symbol": "MNQ",
            "interval": "5m",
            "timeframe": "5m",
            "start": datetime(2024, 1, 4, 8, 55, tzinfo=timezone.utc),
            "end": target_end,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 10.0,
            "is_closed": True,
        }
    )

    assert strategy._history_replay_in_progress is False


def test_buy_the_dip_accepts_closed_bar_with_close_time_only() -> None:
    strategy = BuyTheDipStrategy(symbol="M2K", interval="5m")

    events = strategy._ingest_bar_payload(
        {
            "symbol": "M2K",
            "interval": "5m",
            "open": 100.0,
            "high": 101.0,
            "low": 99.5,
            "close": 100.5,
            "volume": 12.0,
            "close_time": "2024-01-04T09:05:00+00:00",
            "is_closed": True,
        }
    )

    assert len(events) == 1
    assert events[0]["interval"] == "5m"
    assert events[0]["start"] == datetime(2024, 1, 4, 9, 0, tzinfo=timezone.utc)
    assert events[0]["end"] == datetime(2024, 1, 4, 9, 5, tzinfo=timezone.utc)
