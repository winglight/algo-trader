from datetime import datetime, timedelta, timezone

import pytest

from src.orders.models import OrderSide
from src.risk import (
    LossLimit,
    OrderEvaluationContext,
    PositionLimit,
    PositionRiskContext,
    RiskActionType,
    RiskDecision,
    RiskEngine,
    RiskEngineSettings,
    RiskEventLevel,
    RiskRule,
    TrailingStopConfig,
)
from src.risk.engine import TRAILING_TRIGGER_TOLERANCE
from src.risk_service.state import PriceState


def test_order_blocked_by_position_limit() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="position-limit",
        symbol="ES",
        position_limit=PositionLimit(max_net=5, max_long=5),
    )
    engine.upsert_rule(rule)

    context = OrderEvaluationContext(
        symbol="ES",
        side=OrderSide.BUY,
        quantity=2,
        current_position=4,
    )
    decision = engine.evaluate_order(context)
    assert isinstance(decision, RiskDecision)
    assert not decision.permitted
    assert decision.events
    event = decision.events[0]
    assert event.rule_id == "position-limit"
    assert event.actions[0].action is RiskActionType.BLOCK_ORDER
    assert "exceeds" in event.message


def test_position_loss_limit_triggers_close() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="loss-limit",
        symbol="NQ",
        loss_limit=LossLimit(max_unrealized=250.0),
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="NQ",
        quantity=10,
        avg_cost=100.0,
        market_price=75.0,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.rule_id == "loss-limit"
    assert event.level is RiskEventLevel.CRITICAL
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert event.metrics["unrealized_pnl"] == pytest.approx(-250.0)


def test_stop_loss_prefers_live_bid_over_stale_close() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="stop-loss-bid",
        symbol="ES",
        stop_loss_price=95.0,
    )
    engine.upsert_rule(rule)

    price_state = PriceState(
        symbol="ES",
        bid=94.5,
        ask=94.75,
        last=None,
        close=110.0,
        mid_price=None,
    )
    market_price = price_state.best_price()
    assert market_price is not None
    assert market_price == pytest.approx(94.5)

    context = PositionRiskContext(
        symbol="ES",
        quantity=1,
        avg_cost=100.0,
        market_price=market_price,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.rule_id == "stop-loss-bid"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "stop-loss price" in event.message


def test_trailing_stop_generates_event_after_retrace() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=3.0),
        loss_limit=LossLimit(max_unrealized=500.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    warmup = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(warmup)
    higher = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=105.0,
    )
    engine.evaluate_position(higher)
    retrace = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=101.5,
    )
    events = engine.evaluate_position(retrace)
    assert events
    event = events[0]
    assert event.rule_id == "trail"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "trailing stop" in event.message
    assert event.metrics is not None
    assert event.metrics.get("trailing_stop_price") == pytest.approx(102.0)


def test_trailing_stop_triggers_at_tolerance_gap_long() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail-gap-long",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=2.0),
        loss_limit=LossLimit(max_unrealized=500.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    baseline = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(baseline)

    peak = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=110.0,
    )
    engine.evaluate_position(peak)

    state = engine._state[rule.rule_id]
    stop_price = state.trailing_stop_price
    assert stop_price is not None
    near_stop_price = stop_price + TRAILING_TRIGGER_TOLERANCE
    near_stop = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=near_stop_price,
    )
    events = engine.evaluate_position(near_stop)
    assert events
    event = events[0]
    assert event.rule_id == "trail-gap-long"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "trailing stop" in event.message
    assert event.metrics is not None
    assert event.metrics.get("trailing_stop_distance") == pytest.approx(
        TRAILING_TRIGGER_TOLERANCE
    )


def test_trailing_stop_triggers_on_cross_long() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail-cross-long",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=2.0),
        loss_limit=LossLimit(max_unrealized=500.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    baseline = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(baseline)

    peak = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=110.0,
    )
    engine.evaluate_position(peak)

    state = engine._state[rule.rule_id]
    stop_price = state.trailing_stop_price
    assert stop_price is not None
    cross_price = stop_price - (TRAILING_TRIGGER_TOLERANCE + 0.25)
    below_stop = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=cross_price,
    )
    events = engine.evaluate_position(below_stop)
    assert events
    event = events[0]
    assert event.rule_id == "trail-cross-long"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "trailing stop" in event.message


def test_trailing_stop_triggers_at_tolerance_gap_short() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail-gap-short",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=2.0),
        loss_limit=LossLimit(max_unrealized=500.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    baseline = PositionRiskContext(
        symbol="CL",
        quantity=-1,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(baseline)

    trough = PositionRiskContext(
        symbol="CL",
        quantity=-1,
        avg_cost=100.0,
        market_price=90.0,
    )
    engine.evaluate_position(trough)

    state = engine._state[rule.rule_id]
    stop_price = state.trailing_stop_price
    assert stop_price is not None
    near_stop_price = stop_price - TRAILING_TRIGGER_TOLERANCE
    near_stop = PositionRiskContext(
        symbol="CL",
        quantity=-1,
        avg_cost=100.0,
        market_price=near_stop_price,
    )
    events = engine.evaluate_position(near_stop)
    assert events
    event = events[0]
    assert event.rule_id == "trail-gap-short"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "trailing stop" in event.message
    assert event.metrics is not None
    assert event.metrics.get("trailing_stop_distance") == pytest.approx(
        TRAILING_TRIGGER_TOLERANCE
    )


def test_trailing_stop_ignores_price_between_levels() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail-between",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=2.0),
        loss_limit=LossLimit(max_unrealized=500.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    baseline = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(baseline)

    peak = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=110.0,
    )
    engine.evaluate_position(peak)

    state = engine._state[rule.rule_id]
    stop_price = state.trailing_stop_price
    take_profit = state.trailing_take_profit_price
    assert stop_price is not None
    assert take_profit is not None
    between_price = stop_price + (take_profit - stop_price) / 2
    between = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=between_price,
    )
    events = engine.evaluate_position(between)
    assert not events


def test_trailing_rule_emits_loss_limit_close() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="trail-loss",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=4.0),
        loss_limit=LossLimit(max_unrealized=150.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="CL",
        quantity=3,
        avg_cost=100.0,
        market_price=49.0,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.rule_id == "trail-loss"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "breaches limit" in event.message


def test_trailing_stop_percent_tracks_profit_for_longs() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail-percent",
        symbol="ES",
        trailing_stop=TrailingStopConfig(percent=0.25),
        loss_limit=LossLimit(max_unrealized=1000.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    baseline = PositionRiskContext(
        symbol="ES",
        quantity=2,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(baseline)

    rally = PositionRiskContext(
        symbol="ES",
        quantity=2,
        avg_cost=100.0,
        market_price=120.0,
    )
    engine.evaluate_position(rally)

    shallow_pullback = PositionRiskContext(
        symbol="ES",
        quantity=2,
        avg_cost=100.0,
        market_price=116.0,
    )
    assert not engine.evaluate_position(shallow_pullback)

    deep_pullback = PositionRiskContext(
        symbol="ES",
        quantity=2,
        avg_cost=100.0,
        market_price=114.0,
    )
    events = engine.evaluate_position(deep_pullback)
    assert events
    event = events[0]
    assert event.rule_id == "trail-percent"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "trailing stop" in event.message
    assert event.metrics is not None
    assert event.metrics.get("trailing_stop_price") == pytest.approx(115.0)


def test_trailing_state_tracks_long_stop_and_profit_levels() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail-long-state",
        symbol="GC",
        stop_loss_offset=5.0,
        take_profit_offset=10.0,
        trailing_stop=TrailingStopConfig(price_distance=2.0, percent=0.1),
        loss_limit=LossLimit(max_unrealized=1000.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    baseline = PositionRiskContext(
        symbol="GC",
        quantity=1,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(baseline)
    state = engine._state[rule.rule_id]
    assert state.stop_floor == pytest.approx(95.0)
    assert state.trailing_stop_price == pytest.approx(95.0)
    assert state.trailing_take_profit_price == pytest.approx(110.0)

    rally = PositionRiskContext(
        symbol="GC",
        quantity=1,
        avg_cost=100.0,
        market_price=112.0,
    )
    engine.evaluate_position(rally)
    assert state.trailing_stop_price == pytest.approx(107.0)
    assert state.trailing_take_profit_price == pytest.approx(122.0)

    pullback = PositionRiskContext(
        symbol="GC",
        quantity=1,
        avg_cost=100.0,
        market_price=109.0,
    )
    assert not engine.evaluate_position(pullback)
    assert state.trailing_stop_price == pytest.approx(107.0)
    assert state.stop_floor == pytest.approx(95.0)

    exit_ctx = PositionRiskContext(
        symbol="GC",
        quantity=1,
        avg_cost=100.0,
        market_price=107.0,
    )
    exit_events = engine.evaluate_position(exit_ctx)
    assert exit_events
    exit_event = exit_events[0]
    assert "trailing stop" in exit_event.message
    assert exit_event.metrics is not None
    assert exit_event.metrics.get("trailing_stop_price") == pytest.approx(107.0)


def test_trailing_state_tracks_short_stop_and_profit_levels() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="trail-short-state",
        symbol="SI",
        stop_loss_offset=4.0,
        take_profit_offset=9.0,
        trailing_stop=TrailingStopConfig(price_distance=1.5, percent=0.1),
        loss_limit=LossLimit(max_unrealized=1000.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    baseline = PositionRiskContext(
        symbol="SI",
        quantity=-2,
        avg_cost=100.0,
        market_price=100.0,
    )
    engine.evaluate_position(baseline)
    state = engine._state[rule.rule_id]
    assert state.stop_ceiling == pytest.approx(104.0)
    assert state.trailing_stop_price == pytest.approx(104.0)
    assert state.trailing_take_profit_price == pytest.approx(91.0)

    drop = PositionRiskContext(
        symbol="SI",
        quantity=-2,
        avg_cost=100.0,
        market_price=94.0,
    )
    engine.evaluate_position(drop)
    assert state.trailing_stop_price == pytest.approx(98.0)
    assert state.trailing_take_profit_price == pytest.approx(85.0)

    rebound = PositionRiskContext(
        symbol="SI",
        quantity=-2,
        avg_cost=100.0,
        market_price=99.0,
    )
    events = engine.evaluate_position(rebound)
    assert events
    event = events[0]
    assert "trailing stop" in event.message
    assert event.metrics is not None
    assert event.metrics.get("trailing_stop_price") == pytest.approx(98.0)


def test_trailing_stop_ignores_missing_thresholds() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="trail-missing",
        symbol="ZS",
        trailing_stop=TrailingStopConfig(percent=0.0),
        loss_limit=LossLimit(max_unrealized=500.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ZS",
        quantity=1,
        avg_cost=100.0,
        market_price=101.0,
    )
    assert engine.evaluate_position(context) == ()
    state = engine._state[rule.rule_id]
    assert state.trailing_stop_price is None
    assert state.trailing_take_profit_price is None


def test_trailing_rule_without_loss_limit_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="trail-misconfig",
        symbol="CL",
        trailing_stop=TrailingStopConfig(price_distance=2.0),
    )
    engine.upsert_rule(rule)

    caplog.set_level("WARNING")

    context = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=103.0,
    )
    events = engine.evaluate_position(context)
    assert events == ()
    assert any("loss_limit" in record.message for record in caplog.records)


def test_trailing_rule_respects_static_offsets() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="hybrid",
        symbol="MNQ",
        stop_loss_offset=20.0,
        take_profit_offset=40.0,
        trailing_stop=TrailingStopConfig(price_distance=200.0),
        loss_limit=LossLimit(max_unrealized=5000.0),
        rule_type="trailing",
    )
    engine.upsert_rule(rule)

    warmup = PositionRiskContext(
        symbol="MNQ",
        quantity=1,
        avg_cost=24910.0,
        market_price=25060.0,
    )
    engine.evaluate_position(warmup)

    retrace = PositionRiskContext(
        symbol="MNQ",
        quantity=1,
        avg_cost=24910.0,
        market_price=24870.0,
    )
    events = engine.evaluate_position(retrace)
    assert events
    event = events[0]
    assert event.rule_id == "hybrid"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "stop" in event.message.lower()


def test_atr_trailing_long_generates_close_event() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="atr-long",
        symbol="CL",
        rule_type="atr_trailing",
        trailing_stop=TrailingStopConfig(atr_multiplier=2.0),
    )
    engine.upsert_rule(rule)

    warmup = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=104.0,
        atr_value=4.0,
    )
    engine.evaluate_position(warmup)

    rally = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=110.0,
        atr_value=4.0,
    )
    engine.evaluate_position(rally)

    retrace = PositionRiskContext(
        symbol="CL",
        quantity=1,
        avg_cost=100.0,
        market_price=101.0,
        atr_value=4.0,
    )
    events = engine.evaluate_position(retrace)
    assert events
    event = events[0]
    assert event.rule_id == "atr-long"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert event.metrics is not None
    assert event.metrics.get("atr_multiplier") == pytest.approx(2.0)


def test_atr_trailing_short_generates_close_event() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="atr-short",
        symbol="ES",
        rule_type="atr_trailing",
        trailing_stop=TrailingStopConfig(atr_multiplier=1.5),
    )
    engine.upsert_rule(rule)

    warmup = PositionRiskContext(
        symbol="ES",
        quantity=-2,
        avg_cost=100.0,
        market_price=100.0,
        atr_value=3.0,
    )
    engine.evaluate_position(warmup)

    drop = PositionRiskContext(
        symbol="ES",
        quantity=-2,
        avg_cost=100.0,
        market_price=92.0,
        atr_value=3.0,
    )
    engine.evaluate_position(drop)

    rebound = PositionRiskContext(
        symbol="ES",
        quantity=-2,
        avg_cost=100.0,
        market_price=96.8,
        atr_value=3.0,
    )
    events = engine.evaluate_position(rebound)
    assert events
    event = events[0]
    assert event.rule_id == "atr-short"
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert event.metrics is not None
    assert event.metrics.get("atr_threshold") == pytest.approx(4.5)


def test_atr_trailing_falls_back_to_distance_without_atr() -> None:
    settings = RiskEngineSettings(trailing_cooldown_seconds=0)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        rule_id="atr-fallback",
        symbol="NQ",
        rule_type="atr_trailing",
        trailing_stop=TrailingStopConfig(price_distance=3.0, atr_multiplier=2.0),
    )
    engine.upsert_rule(rule)

    warmup = PositionRiskContext(
        symbol="NQ",
        quantity=1,
        avg_cost=100.0,
        market_price=105.0,
        atr_value=None,
    )
    engine.evaluate_position(warmup)

    retrace = PositionRiskContext(
        symbol="NQ",
        quantity=1,
        avg_cost=100.0,
        market_price=101.5,
        atr_value=None,
    )
    events = engine.evaluate_position(retrace)
    assert events
    event = events[0]
    assert "trailing stop" in event.message
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert event.metrics is not None
    assert event.metrics.get("trailing_stop_price") == pytest.approx(102.0)


def test_take_profit_uses_warning_level() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="tp",
        symbol="ES",
        take_profit_offset=5.0,
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ES",
        quantity=1,
        avg_cost=100.0,
        market_price=107.0,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.level is RiskEventLevel.WARNING
    assert "gained" in event.message
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION


def test_absolute_stop_loss_triggers_for_longs() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="abs-stop-long",
        symbol="ES",
        stop_loss_price=98.0,
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ES",
        quantity=1,
        avg_cost=100.0,
        market_price=97.5,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "stop-loss price" in event.message


def test_absolute_stop_loss_triggers_for_shorts() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="abs-stop-short",
        symbol="ES",
        stop_loss_price=105.0,
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ES",
        quantity=-2,
        avg_cost=100.0,
        market_price=105.5,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "stop-loss price" in event.message


def test_absolute_take_profit_triggers_warning_for_longs() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="abs-tp-long",
        symbol="ES",
        take_profit_price=110.0,
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ES",
        quantity=1,
        avg_cost=100.0,
        market_price=111.0,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.level is RiskEventLevel.WARNING
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "take-profit price" in event.message


def test_absolute_take_profit_triggers_warning_for_shorts() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="abs-tp-short",
        symbol="ES",
        take_profit_price=90.0,
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ES",
        quantity=-1,
        avg_cost=100.0,
        market_price=89.0,
    )
    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.level is RiskEventLevel.WARNING
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "take-profit price" in event.message


def test_time_span_limit_triggers_close_for_longs() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="time-long",
        symbol="ES",
        max_time_span=5,
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ES",
        quantity=2,
        avg_cost=100.0,
        market_price=101.0,
    )
    engine.evaluate_position(context)

    state = engine._state[rule.rule_id]
    state.last_position_timestamp = datetime.now(timezone.utc) - timedelta(minutes=6)
    state.last_position_quantity = context.quantity

    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "time limit" in event.message


def test_time_span_limit_triggers_close_for_shorts() -> None:
    engine = RiskEngine()
    rule = RiskRule(
        rule_id="time-short",
        symbol="NQ",
        max_time_span=10,
    )
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="NQ",
        quantity=-3,
        avg_cost=50.0,
        market_price=48.0,
    )
    engine.evaluate_position(context)

    state = engine._state[rule.rule_id]
    state.last_position_timestamp = datetime.now(timezone.utc) - timedelta(minutes=15)
    state.last_position_quantity = context.quantity

    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "time limit" in event.message
