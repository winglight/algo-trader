from src.orders.models import OrderRecord, OrderSource
from src.orders.service import OrderExecutionService


def _build_service() -> OrderExecutionService:
    return OrderExecutionService.__new__(OrderExecutionService)


def test_risk_exit_uses_ee_and_risk_reason_labels() -> None:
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

    payload = service._resolve_order_display_payload(order)

    assert payload["display_source_label"] == "EE"
    assert payload["display_action_label"] == "退出-止盈"


def test_strategy_intent_exit_uses_ee_with_strategy_name() -> None:
    service = _build_service()
    order = OrderRecord(
        order_source=OrderSource.RISK,
        strategy="3",
        strategy_name="Mrs",
        rule_id="intent_3_MNQ",
        notes="exit_signal:intent_3_MNQ | Strategy intent requested exit",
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

    payload = service._resolve_order_display_payload(order)

    assert payload["display_source_label"] == "EE-Mrs"
    assert payload["display_action_label"] == "平仓"


def test_strategy_intent_exit_prefers_attributed_entry_strategy_for_display_label() -> None:
    service = _build_service()
    order = OrderRecord(
        order_source=OrderSource.RISK,
        strategy="22",
        strategy_name="Combined RSI Pivot Reversal MNQ 5m",
        entry_strategy_ids=["26"],
        entry_strategy_names=["Trend Coded Signal"],
        rule_id="intent:22:MNQ",
        notes="Strategy intent requested exit",
        raw_payload={
            "exit_id": "exit-2",
            "metadata": {
                "execution_kind": "exit",
                "close_position": True,
                "reason_code": "intent:22:MNQ",
                "reason": "Strategy intent requested exit",
            },
        },
    )

    payload = service._resolve_order_display_payload(order)

    assert payload["display_source_label"] == "EE-Trend Coded Signal"
    assert payload["display_action_label"] == "平仓"


def test_stop_loss_trigger_is_not_misclassified_by_exit_config_take_profit_fields() -> None:
    service = _build_service()
    order = OrderRecord(
        order_source=OrderSource.RISK,
        rule_id="Exit Rule: Trail Atr",
        notes=(
            'Exit Rule: Trail Atr | exit_config: {"take_profit_mode":"atr","stop_loss_mode":"atr"}'
            " | Price 27524.25 fell 1.19 below stop threshold 27525.44 | strategy_exit_stop_loss"
        ),
        raw_payload={
            "exit_id": "exit-3",
            "metadata": {
                "execution_kind": "exit",
                "close_position": True,
            },
        },
    )

    payload = service._resolve_order_display_payload(order)

    assert payload["display_action_label"] == "退出-止损"


def test_studio_runtime_orders_are_treated_as_strategy_orders() -> None:
    service = _build_service()

    assert service._normalise_runtime_order_source("studio") is OrderSource.STRATEGY
