from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest

from src.orders.models import OrderSide
from src.risk.strategy_manager import (
    ACCOUNT_POSITION_UNAVAILABLE_CODE,
    StrategyOrderRequest,
    StrategyRiskConfig,
    StrategyRiskEvaluationResult,
    StrategyRiskDecision,
    StrategyRiskManager,
)
from src.strategy.types import StrategyIdentifier


class StubStopHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[StrategyIdentifier, str, str]] = []

    async def trigger_stop(
        self, strategy_id: StrategyIdentifier, symbol: str, reason: str
    ) -> None:
        self.calls.append((strategy_id, symbol, reason))


def _build_request(**kwargs) -> StrategyOrderRequest:
    defaults: dict[str, object] = {
        "symbol": "ES",
        "side": OrderSide.BUY,
        "quantity": 1.0,
        "current_position": 0.0,
        "realized_pnl": 0.0,
        "unrealized_pnl": 0.0,
        "floating_loss": None,
        "loss_duration": None,
        "position_source": None,
    }
    defaults.update(kwargs)
    return StrategyOrderRequest(**defaults)  # type: ignore[arg-type]


def _get_evaluation(
    decision: StrategyRiskDecision, code: str
) -> StrategyRiskEvaluationResult:
    return next(result for result in decision.evaluations if result.code == code)


def test_rejects_orders_when_account_position_unavailable() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(StrategyRiskConfig(strategy_id=111, max_position=5.0))

    decision = manager.assess_order(
        111,
        _build_request(position_source="unavailable", quantity=1.0),
    )

    assert not decision.permitted
    violation = next(
        violation
        for violation in decision.violations
        if violation.code == ACCOUNT_POSITION_UNAVAILABLE_CODE
    )
    assert "Account position unavailable" in violation.message
    evaluation = _get_evaluation(decision, ACCOUNT_POSITION_UNAVAILABLE_CODE)
    assert not evaluation.passed
    assert evaluation.details is not None
    assert evaluation.details.get("position_source") == "unavailable"
    assert evaluation.details.get("symbol") == "ES"


def test_rejects_orders_exceeding_position_limit() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(StrategyRiskConfig(strategy_id=101, max_position=2.0))

    decision = manager.assess_order(
        101,
        _build_request(
            quantity=3.0,
            current_position=1.0,
            position_source="account_snapshot",
        ),
    )

    assert isinstance(decision, StrategyRiskDecision)
    assert not decision.permitted
    assert any(violation.code == "max_position" for violation in decision.violations)
    evaluation = _get_evaluation(decision, "max_position")
    assert not evaluation.passed
    assert evaluation.current_value == pytest.approx(4.0)
    assert evaluation.threshold == pytest.approx(2.0)
    assert evaluation.details is not None
    assert evaluation.details.get("current_position") == pytest.approx(1.0)
    assert evaluation.details.get("position_source") == "account_snapshot"


def test_blocks_add_on_orders_when_disabled() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=202, max_position=5.0, allow_add_ons=False)
    )

    decision = manager.assess_order(
        202,
        _build_request(current_position=1.5, quantity=0.5, side=OrderSide.BUY),
    )

    assert not decision.permitted
    assert any(violation.code == "add_on_blocked" for violation in decision.violations)
    evaluation = _get_evaluation(decision, "add_on_guard")
    assert not evaluation.passed
    assert evaluation.details is not None
    assert evaluation.details.get("allow_add_ons") is False


def test_enforces_daily_loss_limit() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=303, max_unrealized_loss=100.0)
    )

    decision = manager.assess_order(
        303,
        _build_request(unrealized_pnl=-120.0, floating_loss=-120.0),
    )

    assert not decision.permitted
    violation = next(
        violation for violation in decision.violations if violation.code == "max_unrealized_loss"
    )
    assert "Unrealized loss -120.00" in violation.message
    assert "loss_timer_remaining 0.00s" in violation.message
    evaluation = _get_evaluation(decision, "max_unrealized_loss")
    assert not evaluation.passed
    assert evaluation.current_value == pytest.approx(-120.0)
    assert evaluation.threshold == pytest.approx(-100.0)
    assert evaluation.details is not None
    assert evaluation.details.get("unrealized_loss") == pytest.approx(-120.0)


def test_allows_position_reduction_after_loss_breach() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=404, max_unrealized_loss=75.0)
    )

    decision = manager.assess_order(
        404,
        _build_request(
            current_position=5.0,
            side=OrderSide.SELL,
            quantity=2.5,
            unrealized_pnl=-80.0,
            floating_loss=-80.0,
        ),
    )

    assert decision.permitted
    assert all(violation.code != "max_unrealized_loss" for violation in decision.violations)
    evaluation = _get_evaluation(decision, "max_unrealized_loss")
    assert evaluation.passed
    assert "breach active" in evaluation.message


def test_blocks_additional_exposure_after_loss_breach() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=505, max_unrealized_loss=60.0)
    )

    decision = manager.assess_order(
        505,
        _build_request(
            current_position=-3.0,
            side=OrderSide.SELL,
            quantity=2.0,
            unrealized_pnl=-70.0,
            floating_loss=-70.0,
        ),
    )

    assert not decision.permitted
    assert any(violation.code == "max_unrealized_loss" for violation in decision.violations)
    evaluation = _get_evaluation(decision, "max_unrealized_loss")
    assert not evaluation.passed
    assert evaluation.details is not None
    assert evaluation.details.get("block_new_exposure") is True


def test_allows_additional_exposure_before_timeout_elapsed() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=606, max_unrealized_loss=60.0, stop_timeout=5.0)
    )

    state = manager._state.get(606)
    assert state is not None
    state.loss_breach_started_at = datetime.now(timezone.utc)

    decision = manager.assess_order(
        606,
        _build_request(
            current_position=-3.0,
            side=OrderSide.SELL,
            quantity=2.0,
            unrealized_pnl=-70.0,
            floating_loss=-70.0,
        ),
    )

    assert decision.permitted
    evaluation = _get_evaluation(decision, "max_unrealized_loss")
    assert evaluation.passed
    assert "grace period" in evaluation.message
    assert evaluation.details is not None
    assert evaluation.details.get("block_new_exposure") is False


def test_blocks_additional_exposure_after_timeout_elapsed() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=707, max_unrealized_loss=60.0, stop_timeout=1.0)
    )

    state = manager._state.get(707)
    assert state is not None
    state.loss_breach_started_at = datetime.now(timezone.utc) - timedelta(seconds=2.0)

    decision = manager.assess_order(
        707,
        _build_request(
            current_position=-3.0,
            side=OrderSide.SELL,
            quantity=2.0,
            unrealized_pnl=-70.0,
            floating_loss=-70.0,
        ),
    )

    assert not decision.permitted
    violation = next(
        violation for violation in decision.violations if violation.code == "max_unrealized_loss"
    )
    assert "loss_timer_remaining 0.00s" in violation.message
    evaluation = _get_evaluation(decision, "max_unrealized_loss")
    assert not evaluation.passed
    assert evaluation.details is not None
    assert evaluation.details.get("loss_timer_remaining") == pytest.approx(0.0, rel=1e-6)


def test_record_execution_uses_loss_duration_for_timeout(caplog: pytest.LogCaptureFixture) -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=818, max_unrealized_loss=50.0, stop_timeout=1.5)
        )
        caplog.set_level(logging.WARNING, logger="src.risk.strategy_manager")

        await manager.record_execution(
            818,
            symbol="ES",
            net_position=1.0,
            realized_pnl=-10.0,
            unrealized_pnl=-55.0,
            loss_duration=2.0,
        )

        decision = manager.assess_order(
            818,
            _build_request(
                current_position=1.0,
                side=OrderSide.BUY,
                quantity=1.0,
                realized_pnl=-10.0,
                unrealized_pnl=-55.0,
                floating_loss=-55.0,
            ),
        )

        assert not decision.permitted
        warnings = [
            record
            for record in caplog.records
            if record.levelno >= logging.WARNING
            and "loss breach persisted" in record.getMessage()
        ]
        assert warnings

    asyncio.run(_run())


def test_triggers_loss_stop_after_timeout() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=808, max_unrealized_loss=50.0, stop_timeout=0.05)
        )

        await manager.record_execution(
            808,
            symbol="ES",
            net_position=1.0,
            realized_pnl=-30.0,
            unrealized_pnl=-55.0,
        )

        await asyncio.sleep(0.02)
        assert handler.calls == []

        await asyncio.sleep(0.05)
        assert handler.calls == [(808, "ES", "loss_breach")]

    asyncio.run(_run())


def test_cancels_loss_stop_when_recovered() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=909, max_unrealized_loss=40.0, stop_timeout=0.05)
        )

        await manager.record_execution(
            909,
            symbol="ES",
            net_position=1.5,
            realized_pnl=-25.0,
            unrealized_pnl=-20.0,
        )

        await asyncio.sleep(0.02)

        await manager.record_execution(
            909,
            symbol="ES",
            net_position=1.5,
            realized_pnl=-10.0,
            unrealized_pnl=-5.0,
        )

        await asyncio.sleep(0.06)

        assert handler.calls == []

    asyncio.run(_run())


def test_triggers_loss_stop_once_until_flat() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=707, max_unrealized_loss=50.0)
        )

        await manager.record_execution(
            707,
            symbol="ES",
            net_position=2.0,
            realized_pnl=-30.0,
            unrealized_pnl=-60.0,
        )
        assert handler.calls == [(707, "ES", "loss_breach")]

        await manager.record_execution(
            707,
            symbol="ES",
            net_position=2.0,
            realized_pnl=-35.0,
            unrealized_pnl=-65.0,
        )
        assert handler.calls == [(707, "ES", "loss_breach")]

        await manager.record_execution(707, symbol="ES", net_position=0.0)

        await manager.record_execution(
            707,
            symbol="ES",
            net_position=-1.5,
            realized_pnl=-40.0,
            unrealized_pnl=-55.0,
        )
        assert handler.calls == [
            (707, "ES", "loss_breach"),
            (707, "ES", "loss_breach"),
        ]

    asyncio.run(_run())


def test_record_execution_triggers_max_position_stop_once() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=1212, max_position=3.0)
        )

        await manager.record_execution(1212, symbol="ES", net_position=3.5)

        assert handler.calls == [(1212, "ES", "max_position_breach")]
        state = manager._state.get(1212)
        assert state is not None
        assert state.position_stop_requested is True

        await manager.record_execution(1212, symbol="ES", net_position=4.0)

        assert handler.calls == [(1212, "ES", "max_position_breach")]

        await manager.record_execution(1212, symbol="ES", net_position=2.0)

        state = manager._state.get(1212)
        assert state is not None
        assert state.position_stop_requested is False

        await manager.record_execution(1212, symbol="ES", net_position=-3.2)

        assert handler.calls == [
            (1212, "ES", "max_position_breach"),
            (1212, "ES", "max_position_breach"),
        ]

    asyncio.run(_run())


def test_assess_order_triggers_loss_stop_without_execution() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=1110, max_unrealized_loss=50.0)
        )

        decision = manager.assess_order(
            1110,
            _build_request(
                current_position=1.0,
                unrealized_pnl=-60.0,
                floating_loss=-60.0,
            ),
        )

        assert not decision.permitted

        await asyncio.sleep(0)

        assert handler.calls == [(1110, "ES", "loss_breach")]

        state = manager._state.get(1110)
        assert state is not None
        assert state.loss_stop_requested is True
        assert state.loss_breach_started_at is not None

    asyncio.run(_run())

