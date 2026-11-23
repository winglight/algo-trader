from src.orders.models import OrderRecord, OrderSource, PositionEffect
from src.orders.display_semantics import resolve_exit_reason_semantic, resolve_order_display_notes
from ati_shared_sdk.common.orders import OrderSide
from src.orders.service import OrderExecutionService


def _build_service() -> OrderExecutionService:
    return OrderExecutionService.__new__(OrderExecutionService)


def test_historical_manual_short_take_profit_note_shows_the_actual_crossing():
    notes = ("Strategy EE manual-target requested EXIT_POSITION: take_profit_reference_price. "
             "SHORT market price 25894.75 >= target threshold 25934; breach 0 points; runtime context: quantity=1")
    assert resolve_order_display_notes(notes) == (
        "Strategy EE manual-target requested EXIT_POSITION: take_profit_reference_price. "
        "SHORT market price 25894.75 <= take profit threshold 25934; breach 39.25 points; runtime context: quantity=1"
    )


def test_profitable_no_overnight_exit_preserves_actual_session_reason():
    order = OrderRecord(symbol="MNQ", side=OrderSide.BUY, position_effect=PositionEffect.CLOSE,
        rule_id="spec-ee:strategy:no_overnight_positions", fill_price=28417.5,
        raw_payload={"metadata": {"position": -1, "avg_cost": 28428.25}})
    assert resolve_exit_reason_semantic(order) == "session_close"


def test_metadata_exit_is_treated_as_exit_order() -> None:
    service = _build_service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        order_source=OrderSource.RISK,
        rule_id="TP",
        notes="exit_signal:TP",
        raw_payload={
            "exit_id": "exit-1",
            "metadata": {
                "execution_kind": "exit",
                "close_position": True,
                "reason_code": "TP",
            },
        },
    )

    assert service._order_is_exit_submission(order) is True


def test_position_effect_open_overrides_exit_like_metadata() -> None:
    service = _build_service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.OPEN,
        raw_payload={
            "exit_id": "exit-2",
            "metadata": {
                "execution_kind": "exit",
                "close_position": True,
                "reason_code": "intent_3_MNQ",
                "reason": "Strategy intent requested exit",
            },
        },
    )

    assert service._order_is_exit_submission(order) is False


def test_reduce_position_effect_is_treated_as_exit_order() -> None:
    service = _build_service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.REDUCE,
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is True


def test_position_effect_open_is_not_exit_order() -> None:
    service = _build_service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.OPEN,
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is False


def test_studio_runtime_orders_are_treated_as_strategy_orders() -> None:
    service = _build_service()

    assert service._normalise_runtime_order_source("studio") is OrderSource.STRATEGY


def test_position_effect_drives_exit_semantics_without_display_label() -> None:
    service = _build_service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.CLOSE,
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is True


def test_position_effect_close_drives_exit_semantics_without_display_label() -> None:
    service = _build_service()
    order = OrderRecord(
        adapter_id="ibkr_paper",
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.CLOSE,
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is True


def test_profitable_stop_crossed_exit_is_displayed_as_take_profit() -> None:
    order = OrderRecord(
        adapter_id="ibkr_paper",
        order_source=OrderSource.RISK,
        side=OrderSide.SELL,
        position_effect=PositionEffect.CLOSE,
        position_side="Long",
        fill_price=30693.0,
        avg_fill_price=30693.0,
        raw_payload={
            "metadata": {
                "close_position": True,
                "current_position": 1.0,
                "avg_cost": 30628.56,
                "entry_price_hint": 30628.56,
                "target_price": 30695.75,
            }
        },
        notes=(
            "Strategy EE strategy_ee requested EXIT_POSITION: current_stop_crossed. "
            "LONG market price 30694.25 <= target threshold 30695.75"
        ),
    )

    assert resolve_exit_reason_semantic(order) == "take_profit"
