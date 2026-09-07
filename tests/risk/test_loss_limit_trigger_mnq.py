import pytest

from src.risk.engine import RiskEngine, PositionRiskContext
from src.risk.config import RiskEngineSettings
from src.risk.models import RiskRule, LossLimit, RiskActionType


def test_unrealized_loss_limit_close_position_mnq_contract():
    settings = RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True)
    engine = RiskEngine(settings=settings)

    rule = RiskRule(id="mnq-loss", symbol="MNQ", loss_limit=LossLimit(max_unrealized=100.0))
    engine.upsert_rule(rule)

    # MNQ 合约亏损 120（单位与乘数在 RiskService 侧计算；此处直接提供 unrealized_pnl）
    context = PositionRiskContext(
        symbol="MNQZ25",
        quantity=1.0,
        avg_cost=100.0,
        market_price=50.0,
        unrealized_pnl=-120.0,
    )

    events = list(engine.evaluate_position(context))
    assert any(any(a.action is RiskActionType.CLOSE_POSITION for a in e.actions) for e in events)


def test_strategy_exit_ignores_inverted_take_profit_price_for_long() -> None:
    settings = RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        id="mes-strategy-exit",
        symbol="MES",
        rule_type="strategy_exit",
        take_profit_price=6686.0,
        notes='exit_config: {"exit_mode":"fixed_rr"}',
    )
    engine.upsert_rule(rule)
    context = PositionRiskContext(
        symbol="MESM26",
        quantity=2.0,
        avg_cost=6764.0,
        market_price=6753.75,
        unrealized_pnl=-20.5,
    )

    events = list(engine.evaluate_position(context))

    assert events == []


def test_strategy_exit_ignores_inverted_stop_loss_price_for_long() -> None:
    settings = RiskEngineSettings(match_by_root_symbol=True, support_wildcard=True)
    engine = RiskEngine(settings=settings)
    rule = RiskRule(
        id="mnq-strategy-exit",
        symbol="MNQ",
        rule_type="strategy_exit",
        stop_loss_price=101.0,
        notes='exit_config: {"exit_mode":"fixed_price","stop_loss_mode":"fixed_price"}',
    )
    engine.upsert_rule(rule)
    context = PositionRiskContext(
        symbol="MNQ",
        quantity=1.0,
        avg_cost=100.0,
        market_price=101.0,
        unrealized_pnl=1.0,
    )

    events = list(engine.evaluate_position(context))

    assert events == []
