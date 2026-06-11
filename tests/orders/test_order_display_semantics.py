from src.orders.models import OrderRecord, OrderSource, PositionEffect
from src.orders.service import OrderExecutionService


def _build_service() -> OrderExecutionService:
    return OrderExecutionService.__new__(OrderExecutionService)


def test_metadata_exit_is_treated_as_exit_order() -> None:
    service = _build_service()
    order = OrderRecord(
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
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.REDUCE,
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is True


def test_ib_open_close_open_is_not_exit_order() -> None:
    service = _build_service()
    order = OrderRecord(
        order_source=OrderSource.RISK,
        ib_open_close="O",
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is False


def test_studio_runtime_orders_are_treated_as_strategy_orders() -> None:
    service = _build_service()

    assert service._normalise_runtime_order_source("studio") is OrderSource.STRATEGY


def test_position_effect_drives_exit_semantics_without_display_label() -> None:
    service = _build_service()
    order = OrderRecord(
        order_source=OrderSource.RISK,
        position_effect=PositionEffect.CLOSE,
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is True


def test_ib_open_close_drives_exit_semantics_without_display_label() -> None:
    service = _build_service()
    order = OrderRecord(
        order_source=OrderSource.RISK,
        ib_open_close="C",
        raw_payload={},
    )

    assert service._order_is_exit_submission(order) is True
