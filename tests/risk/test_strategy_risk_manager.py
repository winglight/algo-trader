from __future__ import annotations

import asyncio

import pytest

from src.orders.models import OrderSide
from src.risk.strategy_manager import (
    ACCOUNT_POSITION_UNAVAILABLE_CODE,
    StrategyOrderRequest,
    StrategyRiskConfig,
    StrategyRiskTierConfig,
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
    assert "breaches unrealized loss limit" in violation.message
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


def test_blocks_additional_exposure_even_with_timeout() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=606, max_unrealized_loss=60.0, stop_timeout=5.0)
    )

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

    assert not decision.permitted
    violation = next(
        violation for violation in decision.violations if violation.code == "max_unrealized_loss"
    )
    assert "breaches unrealized loss limit" in violation.message
    evaluation = _get_evaluation(decision, "max_unrealized_loss")
    assert not evaluation.passed
    assert evaluation.details is not None
    assert evaluation.details.get("block_new_exposure") is True


def test_blocks_additional_exposure_after_timeout_elapsed() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=707, max_unrealized_loss=60.0, stop_timeout=1.0)
    )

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
    assert "breaches unrealized loss limit" in violation.message
    evaluation = _get_evaluation(decision, "max_unrealized_loss")
    assert not evaluation.passed


def test_loss_duration_breach_blocks_orders() -> None:
    manager = StrategyRiskManager()
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=818, max_unrealized_loss=None, stop_timeout=90.0)
    )

    decision = manager.assess_order(
        818,
        _build_request(
            current_position=1.0,
            side=OrderSide.BUY,
            quantity=1.0,
            loss_duration=120.0,
            unrealized_pnl=-10.0,
        ),
    )

    assert not decision.permitted
    violation = next(
        violation for violation in decision.violations if violation.code == "loss_duration"
    )
    assert "exceeds loss duration limit" in violation.message
    evaluation = _get_evaluation(decision, "loss_duration")
    assert not evaluation.passed
    assert evaluation.threshold == pytest.approx(90.0)


def test_triggers_loss_stop_for_loss_threshold() -> None:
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

        assert handler.calls == [(808, "ES", "loss_breach")]

    asyncio.run(_run())


def test_triggers_loss_stop_on_unrealized_breach_even_if_combined_recovers() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=1213, max_unrealized_loss=200.0)
        )

        await manager.record_execution(
            1213,
            symbol="ES",
            net_position=1.0,
            realized_pnl=50.0,
            unrealized_pnl=-210.0,
        )

        assert handler.calls == [(1213, "ES", "loss_breach")]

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
            unrealized_pnl=-45.0,
        )

        await manager.record_execution(
            909,
            symbol="ES",
            net_position=1.5,
            realized_pnl=-10.0,
            unrealized_pnl=-5.0,
        )

        assert handler.calls == [(909, "ES", "loss_breach")]

    asyncio.run(_run())


def test_triggers_duration_stop_when_limit_exceeded() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=910, max_unrealized_loss=None, stop_timeout=0.05)
        )

        await manager.record_execution(
            910,
            symbol="ES",
            net_position=1.0,
            realized_pnl=-5.0,
            unrealized_pnl=-5.0,
            loss_duration=0.1,
        )

        assert handler.calls == [(
            910,
            "ES",
            "loss_duration_breach",
        )]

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


def test_record_execution_does_not_trigger_max_position_stop_when_disabled() -> None:
    async def _run() -> None:
        manager = StrategyRiskManager()
        handler = StubStopHandler()
        manager.set_stop_handler(handler)
        manager.register_strategy(
            StrategyRiskConfig(strategy_id=1212, max_position=3.0)
        )

        await manager.record_execution(1212, symbol="ES", net_position=3.5)

        state = manager._state.get(1212)
        assert state is not None
        assert state.position_stop_requested is False
        assert handler.calls == []

        await manager.record_execution(1212, symbol="ES", net_position=4.0)

        assert handler.calls == []

        await manager.record_execution(1212, symbol="ES", net_position=2.0)

        state = manager._state.get(1212)
        assert state is not None
        assert state.position_stop_requested is False

        await manager.record_execution(1212, symbol="ES", net_position=-3.2)

        assert handler.calls == []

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


@pytest.mark.asyncio
async def test_suspend_resume_blocks_stop_scheduling() -> None:
    manager = StrategyRiskManager()
    handler = StubStopHandler()
    manager.set_stop_handler(handler)
    strategy_id = "suspendable"
    manager.register_strategy(
        StrategyRiskConfig(strategy_id=strategy_id, max_unrealized_loss=50.0)
    )

    await manager.record_execution(
        strategy_id,
        symbol="ES",
        net_position=1.0,
        unrealized_pnl=-75.0,
    )

    assert handler.calls == [(strategy_id, "ES", "loss_breach")]


def test_tier_progression_enforces_limits() -> None:
    manager = StrategyRiskManager()
    strategy_id = "tiered"
    manager.register_strategy(
        StrategyRiskConfig(
            strategy_id=strategy_id,
            tiers=(
                StrategyRiskTierConfig(
                    name="tier1", position_cap=1.5, lot_size=1.0, atr_target=1.25
                ),
                StrategyRiskTierConfig(
                    name="tier2", position_cap=3.0, lot_size=1.5, atr_target=2.5
                ),
            ),
        )
    )

    lot_decision = manager.assess_order(
        strategy_id,
        _build_request(quantity=1.2, current_position=0.0),
    )
    assert not lot_decision.permitted
    assert any(violation.code == "max_trade_quantity" for violation in lot_decision.violations)

    locked_decision = manager.assess_order(
        strategy_id,
        _build_request(current_position=1.5, quantity=1.0, side=OrderSide.BUY),
    )
    assert not locked_decision.permitted
    assert any(violation.code == "tier_locked" for violation in locked_decision.violations)

    manager.declare_tier_progression(strategy_id)

    unlocked_decision = manager.assess_order(
        strategy_id,
        _build_request(current_position=1.5, quantity=1.0, side=OrderSide.BUY),
    )
    assert unlocked_decision.permitted

    manager.reset_tier_progression(strategy_id)

    reset_decision = manager.assess_order(
        strategy_id,
        _build_request(current_position=1.5, quantity=1.0, side=OrderSide.BUY),
    )
    assert not reset_decision.permitted
    assert any(violation.code == "tier_locked" for violation in reset_decision.violations)


@pytest.mark.asyncio
async def test_tier_exit_targets_schedule_per_tier() -> None:
    manager = StrategyRiskManager()
    handler = StubStopHandler()
    manager.set_stop_handler(handler)
    strategy_id = "tiered_async"
    config = StrategyRiskConfig(
        strategy_id=strategy_id,
        tiers=(
            StrategyRiskTierConfig(
                name="tier1", position_cap=1.5, lot_size=1.0, atr_target=1.0
            ),
            StrategyRiskTierConfig(
                name="tier2", position_cap=3.0, lot_size=1.5, atr_target=2.0
            ),
        ),
    )
    manager.register_strategy(config)

    await manager.record_execution(
        strategy_id,
        symbol="ES",
        net_position=1.0,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
    )

    assert handler.calls == [(strategy_id, "ES", "tier_exit_target_tier1")]
    state = manager.current_state(strategy_id)
    assert state is not None
    assert state["tier_exit_targets"] == {0: pytest.approx(1.0)}

    handler.calls.clear()
    manager.declare_tier_progression(strategy_id)

    await manager.record_execution(
        strategy_id,
        symbol="ES",
        net_position=2.5,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
    )

    assert handler.calls == [(strategy_id, "ES", "tier_exit_target_tier2")]
    state = manager.current_state(strategy_id)
    assert state is not None
    assert state["tier_exit_targets"] == {0: pytest.approx(1.0), 1: pytest.approx(2.0)}


def test_tier_config_validation() -> None:
    base = StrategyRiskTierConfig(name="alpha", position_cap=1.0, lot_size=0.5)
    secondary = StrategyRiskTierConfig(name="beta", position_cap=2.0, lot_size=1.0)
    config = StrategyRiskConfig(strategy_id="validate", tiers=(secondary, base))

    assert config.tiers[0].name == "alpha"
    assert config.tiers[0].position_cap == pytest.approx(1.0)
    assert config.tiers[1].position_cap == pytest.approx(2.0)
    assert config.max_position == pytest.approx(2.0)

    with pytest.raises(ValueError):
        StrategyRiskTierConfig(name=None, position_cap=0.0)


@pytest.mark.asyncio
async def test_configure_strategies_preserves_suspension() -> None:
    manager = StrategyRiskManager()
    handler = StubStopHandler()
    manager.set_stop_handler(handler)
    strategy_id = "configurable"
    config = StrategyRiskConfig(strategy_id=strategy_id, max_unrealized_loss=50.0)
    manager.register_strategy(config)

    await manager.suspend_strategy(strategy_id)

    assert manager._state[strategy_id].suspended is True

    manager.configure_strategies(
        [StrategyRiskConfig(strategy_id=strategy_id, max_unrealized_loss=50.0)]
    )

    assert manager._state[strategy_id].suspended is True

    await manager.record_execution(
        strategy_id,
        symbol="ES",
        net_position=1.0,
        unrealized_pnl=-75.0,
    )

    assert handler.calls == []

    await manager.resume_strategy(strategy_id)

    await manager.record_execution(
        strategy_id,
        symbol="ES",
        net_position=1.0,
        unrealized_pnl=-80.0,
    )

    assert handler.calls == [(strategy_id, "ES", "loss_breach")]
