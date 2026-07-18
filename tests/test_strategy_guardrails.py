from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar, Mapping

from ati_shared_sdk.common.strategy_semantics import live_guardrails
from src.strategy.base import BaseStrategy
from src.strategy.guardrails import StrategyGuardrails, StrategyGuardrailsConfig


@dataclass
class _DummyStrategy(BaseStrategy):
    data_feed_mode: ClassVar[str] = "dom"
    reset_reasons: list[str] | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        self.reset_reasons = []

    def reset_signals(self, reason: str) -> None:
        assert self.reset_reasons is not None
        self.reset_reasons.append(reason)


def _event(**kwargs: Any) -> Mapping[str, Any]:
    payload = {
        "symbol": "MES",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "vol_ticks": 1.2,
        "data_quality": {"status": "GREEN"},
    }
    payload.update(kwargs)
    return payload


def test_guardrails_blocks_low_volatility_entry() -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            min_entry_vol_ticks=0.8,
        )
    )
    filtered = guardrails.filter_orders(
        strategy,
        _event(vol_ticks=0.3),
        [{"side": "BUY", "quantity": 1}],
    )
    assert filtered == []


def test_live_entry_guardrail_semantics_block_low_volatility() -> None:
    result = live_guardrails.evaluate_live_entry_guardrails(
        _event(vol_ticks=0.3),
        {
            "entryEnabled": True,
            "entryTimezone": "UTC",
            "allowedWindows": ("00:00-23:59",),
            "minEntryVolTicks": 0.8,
            "maxSpreadTicks": 0.0,
            "minTotalDepth": 0.0,
        },
        {"tickSize": 1.0, "nowUtc": datetime.now(timezone.utc)},
    )

    assert result["decision"] == "block"
    assert result["reason"] == "low_volatility"


def test_strategy_guardrails_delegate_entry_rules_to_shared_semantics(monkeypatch: Any) -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            min_entry_vol_ticks=0.8,
        )
    )
    calls: list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]] = []

    def fake_evaluator(
        event: Mapping[str, Any],
        config: Mapping[str, Any],
        runtime_state: Mapping[str, Any],
    ) -> dict[str, Any]:
        calls.append((event, config, runtime_state))
        return {"decision": "block", "reason": "low_volatility", "metrics": {}}

    monkeypatch.setattr(live_guardrails, "evaluate_live_entry_guardrails", fake_evaluator)

    filtered = guardrails.filter_orders(
        strategy,
        _event(vol_ticks=1.5),
        [{"side": "BUY", "quantity": 1}],
    )

    assert filtered == []
    assert calls
    assert calls[0][1]["minEntryVolTicks"] == 0.8


def test_guardrails_allows_entry_in_window() -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            min_entry_vol_ticks=0.8,
        )
    )
    filtered = guardrails.filter_orders(
        strategy,
        _event(vol_ticks=1.5),
        [{"side": "BUY", "quantity": 1}],
    )
    assert len(filtered) == 1


def test_guardrails_blocks_data_quality_red() -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            block_on_data_quality_red=True,
        )
    )
    filtered = guardrails.filter_orders(
        strategy,
        _event(data_quality={"status": "RED"}),
        [{"side": "BUY", "quantity": 1}],
    )
    assert filtered == []


def test_guardrails_blocks_wide_spread_entry() -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            max_spread_ticks=1.0,
        )
    )
    filtered = guardrails.filter_orders(
        strategy,
        _event(spread=2.5, tick_size=1.0),
        [{"side": "BUY", "quantity": 1}],
    )
    assert filtered == []


def test_guardrails_blocks_thin_depth_entry() -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            min_total_depth=10.0,
        )
    )
    filtered = guardrails.filter_orders(
        strategy,
        _event(total_bid_size=3.0, total_ask_size=4.0),
        [{"side": "BUY", "quantity": 1}],
    )
    assert filtered == []


def test_guardrails_sets_cooldown_after_exit_and_resets_signals() -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            post_exit_cooldown_seconds=120.0,
        )
    )
    exit_orders = guardrails.filter_orders(
        strategy,
        _event(),
        [{"side": "SELL", "quantity": 1, "close_position": True}],
    )
    assert len(exit_orders) == 1
    assert strategy.reset_reasons == ["exit"]
    filtered = guardrails.filter_orders(
        strategy,
        _event(),
        [{"side": "BUY", "quantity": 1}],
    )
    assert filtered == []


def test_guardrails_manual_intervention_locks_and_resets() -> None:
    strategy = _DummyStrategy(name="dom-test")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-23:59",),
            manual_enabled=True,
            manual_cooldown_seconds=60.0,
        )
    )
    guardrails.on_manual_intervention_for_strategy(strategy, "manual_intervention")
    assert strategy.reset_reasons == ["manual_intervention"]
    filtered = guardrails.filter_orders(
        strategy,
        _event(),
        [{"side": "BUY", "quantity": 1}],
    )
    assert filtered == []


def test_guardrails_progress_no_progress_does_not_generate_exit_by_default() -> None:
    strategy = _DummyStrategy(name="dom-test")
    strategy.current_position = 1.0
    strategy.entry_price = 100.0
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=False,
            progress_enabled=True,
            progress_grace_seconds=0.0,
            progress_min_ticks=2.0,
            progress_max_hold_seconds=3600.0,
        )
    )
    orders = guardrails.filter_orders(
        strategy,
        _event(mid_price=100.1, tick_size=0.1),
        [],
    )
    assert orders == []


def test_guardrails_adaptive_sltp_does_not_generate_take_profit_exit_by_default() -> None:
    strategy = _DummyStrategy(name="dom-test")
    strategy.current_position = 1.0
    strategy.entry_price = 100.0
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=False,
            adaptive_sltp_enabled=True,
            adaptive_sltp_k_sl=2.0,
            adaptive_sltp_min_sl_ticks=1.0,
            adaptive_sltp_max_sl_ticks=10.0,
            adaptive_rr=2.0,
        )
    )
    # seed adaptive sl/tp on first event
    guardrails.filter_orders(
        strategy,
        _event(mid_price=100.0, vol_ticks=2.0, tick_size=1.0),
        [],
    )
    orders = guardrails.filter_orders(
        strategy,
        _event(mid_price=108.0, vol_ticks=2.0, tick_size=1.0),
        [],
    )
    assert orders == []


def test_guardrails_partial_tp_does_not_generate_order_by_default() -> None:
    strategy = _DummyStrategy(name="dom-test")
    strategy.current_position = 2.0
    strategy.entry_price = 100.0
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=False,
            adaptive_sltp_enabled=True,
            adaptive_sltp_k_sl=2.0,
            adaptive_sltp_min_sl_ticks=1.0,
            adaptive_sltp_max_sl_ticks=10.0,
            adaptive_rr=5.0,
            partial_tp_enabled=True,
            partial_tp_levels_r=(1.0, 2.0),
            partial_tp_fractions=(0.5, 0.5),
        )
    )
    guardrails.filter_orders(
        strategy,
        _event(mid_price=100.0, vol_ticks=2.0, tick_size=1.0),
        [],
    )
    orders = guardrails.filter_orders(
        strategy,
        _event(mid_price=104.0, vol_ticks=2.0, tick_size=1.0),
        [],
    )
    assert orders == []


def test_guardrails_describe_strategy_reports_outside_window_without_order_flow() -> None:
    strategy = _DummyStrategy(name="dom-test")
    now = datetime.now(timezone.utc)
    start = (now + timedelta(minutes=5)).strftime("%H:%M")
    end = (now + timedelta(minutes=6)).strftime("%H:%M")
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=(f"{start}-{end}",),
        )
    )

    snapshot = guardrails.describe_strategy(strategy)
    assert snapshot is not None
    assert snapshot["reason_code"] == "outside_allowed_window"
    assert snapshot["is_blocking"] is True
    assert snapshot["remaining_seconds"] is not None


def test_guardrails_skip_non_dom_strategy() -> None:
    strategy = _DummyStrategy(name="kline-test")
    strategy.data_feed_mode = "kline"
    guardrails = StrategyGuardrails(
        StrategyGuardrailsConfig(
            enabled=True,
            entry_enabled=True,
            entry_timezone="UTC",
            allowed_windows=("00:00-00:01",),
        )
    )

    filtered = guardrails.filter_orders(
        strategy,
        _event(vol_ticks=0.1, data_quality={"status": "RED"}),
        [{"side": "BUY", "quantity": 1}],
    )
    assert len(filtered) == 1
    assert guardrails.describe_strategy(strategy) is None
