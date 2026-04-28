from __future__ import annotations

from src.risk.config import RiskEngineSettings
from src.risk.engine import PositionRiskContext, RiskEngine
from src.risk.models import RiskRule


def test_trail_atr_does_not_trigger_static_take_profit_for_short_position() -> None:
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

    assert events == []
