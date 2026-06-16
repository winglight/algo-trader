from __future__ import annotations

from src.risk.config import RiskEngineSettings
from src.risk.engine import PositionRiskContext, RiskEngine
from src.risk.models import RiskActionType, RiskRule


def test_trail_atr_triggers_take_profit_for_short_position() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mnq:trail-atr",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"atr",'
            '"take_profit_mode":"atr","trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    engine.upsert_rule(rule)
    context = PositionRiskContext(
        symbol="MNQM26",
        quantity=-2.0,
        avg_cost=27460.125,
        market_price=27430.75,
        daily_atr=14.5,
    )

    events = list(engine.evaluate_position(context))

    assert any(any(action.action is RiskActionType.CLOSE_POSITION for action in event.actions) for event in events)
    assert any("take-profit threshold" in event.message for event in events)


def test_trail_atr_triggers_initial_stop_loss_for_long_position() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mes:trail-atr-stop",
        symbol="MES",
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"atr",'
            '"take_profit_mode":"atr","trailing_enabled":true,"trailing_offset":2.0}'
        ),
    )
    engine.upsert_rule(rule)
    context = PositionRiskContext(
        symbol="MESM26",
        quantity=1.0,
        avg_cost=5000.0,
        market_price=4994.0,
        daily_atr=2.0,
    )

    events = list(engine.evaluate_position(context))

    assert any(any(action.action is RiskActionType.CLOSE_POSITION for action in event.actions) for event in events)
    assert any("stop threshold" in event.message for event in events)


def test_trail_atr_stop_uses_stop_loss_offset_as_atr_multiplier() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mnq:trail-atr-stop-source",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"atr",'
            '"take_profit_mode":"atr","stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    engine.upsert_rule(rule)
    context = PositionRiskContext(
        symbol="MNQM26",
        quantity=1.0,
        avg_cost=100.0,
        market_price=89.0,
        daily_atr=2.0,
    )

    events = list(engine.evaluate_position(context))

    assert any(
        any(action.action is RiskActionType.CLOSE_POSITION for action in event.actions)
        for event in events
    )
    assert any("ATR trailing stop 98.00" in event.message for event in events)


def test_trail_atr_falls_back_to_static_stop_when_atr_is_missing() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mes:trail-atr-fallback",
        symbol="MES",
        rule_type="strategy_exit",
        stop_loss_offset=1.75,
        take_profit_offset=3.75,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"offset",'
            '"take_profit_mode":"rr","stop_loss_offset":1.75,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":2.0}'
        ),
    )
    engine.upsert_rule(rule)
    context = PositionRiskContext(
        symbol="MESM26",
        quantity=1.0,
        avg_cost=7251.75,
        market_price=7248.0,
    )

    events = list(engine.evaluate_position(context))

    assert any(any(action.action is RiskActionType.CLOSE_POSITION for action in event.actions) for event in events)
    assert any("stop threshold" in event.message for event in events)


def test_trail_atr_long_stop_does_not_loosen_on_retrace_and_take_profit_tracks_price() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mnq:trail-atr-retrace",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"atr",'
            '"take_profit_mode":"atr","stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    engine.upsert_rule(rule)

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=1.0,
            avg_cost=100.0,
            market_price=105.0,
            daily_atr=2.0,
        )
    )
    advanced_state = engine.snapshot_rule_state(rule.id)

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=1.0,
            avg_cost=100.0,
            market_price=104.0,
            daily_atr=2.0,
        )
    )
    retraced_state = engine.snapshot_rule_state(rule.id)

    assert advanced_state["trailing_stop_price"] == 103.0
    assert retraced_state["trailing_stop_price"] == 103.0
    assert advanced_state["trailing_take_profit_price"] == 109.0
    assert retraced_state["trailing_take_profit_price"] == 108.0


def test_trail_atr_long_stop_does_not_loosen_when_atr_expands() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mnq:trail-atr-wider-vol",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"atr",'
            '"take_profit_mode":"atr","stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    engine.upsert_rule(rule)

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=1.0,
            avg_cost=100.0,
            market_price=110.0,
            daily_atr=2.0,
        )
    )
    initial_state = engine.snapshot_rule_state(rule.id)

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=1.0,
            avg_cost=100.0,
            market_price=109.0,
            daily_atr=8.0,
        )
    )
    wider_atr_state = engine.snapshot_rule_state(rule.id)

    assert initial_state["trailing_stop_price"] == 108.0
    assert wider_atr_state["trailing_stop_price"] == 108.0


def test_trail_atr_short_stop_does_not_loosen_when_atr_expands() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mnq:trail-atr-short-wider-vol",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"atr",'
            '"take_profit_mode":"atr","stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    engine.upsert_rule(rule)

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=90.0,
            daily_atr=2.0,
        )
    )
    initial_state = engine.snapshot_rule_state(rule.id)

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=-1.0,
            avg_cost=100.0,
            market_price=91.0,
            daily_atr=8.0,
        )
    )
    wider_atr_state = engine.snapshot_rule_state(rule.id)

    assert initial_state["trailing_stop_price"] == 92.0
    assert wider_atr_state["trailing_stop_price"] == 92.0


def test_trail_atr_resets_runtime_state_when_same_side_position_reopens_with_new_cost() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mnq:trail-atr-reopen",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","stop_loss_mode":"atr",'
            '"take_profit_mode":"atr","stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    engine.upsert_rule(rule)

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=1.0,
            avg_cost=100.0,
            market_price=105.0,
            daily_atr=2.0,
        )
    )

    engine.evaluate_position(
        PositionRiskContext(
            symbol="MNQM26",
            quantity=1.0,
            avg_cost=120.0,
            market_price=121.0,
            daily_atr=2.0,
        )
    )
    state = engine.snapshot_rule_state(rule.id)

    assert state["peak_price"] == 121.0
    assert state["trailing_stop_price"] == 119.0
    assert state["trailing_take_profit_price"] == 125.0


def test_static_exit_ignores_stale_fixed_prices_for_short_atr_rule() -> None:
    engine = RiskEngine(settings=RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True))
    rule = RiskRule(
        id="mnq:stale-fixed-prices",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_price=90.0,
        take_profit_price=95.0,
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"atr","stop_loss_mode":"atr","take_profit_mode":"atr",'
            '"stop_loss_price":90.0,"take_profit_price":95.0,'
            '"stop_loss_offset":1.0,"take_profit_offset":2.0}'
        ),
    )
    engine.upsert_rule(rule)
    context = PositionRiskContext(
        symbol="MNQM26",
        quantity=-1.0,
        avg_cost=100.0,
        market_price=94.0,
        daily_atr=10.0,
    )

    events = list(engine.evaluate_position(context))

    assert events == []
