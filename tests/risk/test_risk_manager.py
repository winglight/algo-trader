from __future__ import annotations

from dataclasses import dataclass

import pytest

from src.orders import OrderSide
from src.risk import (
    OrderEvaluationContext,
    PositionLimit,
    RiskManager,
    RiskManagerSettings,
    RiskOrderRequest,
    RiskRule,
    TrailingStopConfig,
)
from src.risk.engine import PositionRiskContext


@dataclass
class _CapturingExecutor:
    accepted: list[RiskOrderRequest]
    reject_after: int | None = None

    def __init__(self, *, reject_after: int | None = None) -> None:
        self.accepted = []
        self.reject_after = reject_after

    def submit_order(self, order: RiskOrderRequest) -> bool:
        if self.reject_after is not None and len(self.accepted) >= self.reject_after:
            return False
        self.accepted.append(order)
        return True


def _create_manager() -> RiskManager:
    manager = RiskManager()
    manager.engine.upsert_rule(
        RiskRule(
            rule_id="limit",
            symbol="ES",
            position_limit=PositionLimit(max_net=1.0),
        )
    )
    return manager


def test_leverage_overrides_and_defaults() -> None:
    manager = RiskManager()
    assert manager.get_leverage("ESU4") == pytest.approx(20.0)
    assert manager.get_leverage("MESM4") == pytest.approx(10.0)

    manager.update_leverage_overrides({"ES": 18.0, "MNQ": 12.0})
    assert manager.get_leverage("ESZ4") == pytest.approx(18.0)
    assert manager.get_leverage("MNQH4") == pytest.approx(12.0)


def test_risk_engine_events_enqueue_orders() -> None:
    manager = _create_manager()
    context = PositionRiskContext(
        symbol="ES",
        quantity=5.0,
        avg_cost=4200.0,
        market_price=4210.0,
    )

    events = manager.evaluate_positions([context])
    assert events, "position limit should emit at least one event"
    pending = manager.list_pending_orders()
    assert len(pending) == 1
    assert pending[0].side is OrderSide.SELL

    executor = _CapturingExecutor()
    processed = manager.process_order_queue(executor)
    assert len(processed) == 1
    assert not manager.queue_size()
    assert executor.accepted[0].reason == pending[0].reason


def test_atr_trailing_generates_close_event() -> None:
    settings = RiskManagerSettings()
    manager = RiskManager(settings=settings)
    manager.engine.upsert_rule(
        RiskRule(
            rule_id="atr-es",
            symbol="ES",
            rule_type="atr_trailing",
            trailing_stop=TrailingStopConfig(atr_multiplier=2.0),
        )
    )

    long_context = PositionRiskContext(
        symbol="ES",
        quantity=2.0,
        avg_cost=100.0,
        market_price=110.0,
        atr_value=4.0,
    )

    manager.evaluate_positions([long_context], atr_values={"ES": 4.0})
    # price falls enough to trigger trailing stop (peak 110 -> stop at 102)
    trigger_context = PositionRiskContext(
        symbol="ES",
        quantity=2.0,
        avg_cost=100.0,
        market_price=100.0,
        atr_value=4.0,
    )
    events = manager.evaluate_positions([trigger_context], atr_values={"ES": 4.0})
    assert any(event.rule_id == "atr-es" for event in events)
    pending = manager.list_pending_orders()
    assert len(pending) == 1
    assert pending[0].side is OrderSide.SELL
    assert pending[0].quantity == pytest.approx(2.0)


def test_circuit_breaker_blocks_orders() -> None:
    manager = RiskManager()
    manager.start_new_session(100_000.0)
    manager.record_trade_result(-1.5)
    manager.record_trade_result(-1.6)
    assert manager.circuit_breaker_active
    assert manager.queue_size() == 0

    decision = manager.evaluate_order(
        OrderEvaluationContext(symbol="ES", side=OrderSide.BUY, quantity=1.0)
    )
    assert not decision.permitted
    assert manager.circuit_breaker_reason

    order = RiskOrderRequest(
        symbol="ES",
        side=OrderSide.SELL,
        quantity=1.0,
        reason="test",
    )
    assert not manager.enqueue_order(order)

