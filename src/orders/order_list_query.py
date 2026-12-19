"""Sort and total the authoritative order-list projection before pagination."""

from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from src.orders.order_list_contract import OrderListSortDirection, OrderListSortField
from src.orders.display_semantics import resolve_executed_position_effect, resolve_exit_reason_semantic
from src.orders.models import OrderRecord


def _timestamp(value: datetime | str | None) -> float | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def order_history_values(order: OrderRecord, sort_by: OrderListSortField | None) -> dict[str, Any]:
    """Expose only the small set of fields used before pagination."""
    effect = resolve_executed_position_effect(order) or order.position_effect
    return {
        "id": order.id,
        "status": order.status.value,
        "executed_at": _timestamp(order.executed_at),
        "created_at": _timestamp(order.created_at),
        "symbol": order.symbol,
        "side": order.side.value if order.side else None,
        "filled_quantity": order.filled_quantity,
        "quantity": order.quantity,
        "order_type": order.order_type.value if order.order_type else None,
        "price": order.price,
        "limit_price": order.limit_price,
        "stop_price": order.stop_price,
        "fill_price": order.fill_price,
        "avg_fill_price": order.avg_fill_price,
        "commission": order.commission,
        "position_effect": getattr(effect, "value", effect),
        "exit_reason_semantic": resolve_exit_reason_semantic(order) if sort_by == "action" else None,
        "order_source": order.order_source.value if order.order_source else None,
        "source": order.source,
        "strategy": order.strategy,
        "strategy_name": order.strategy_name,
    }


def _commission(order: Mapping[str, Any]) -> Decimal | None:
    value = order.get("commission")
    return -abs(Decimal(str(value))) if value is not None else None


def _text(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip().casefold()
    return None


def _sort_value(order: Mapping[str, Any], field: OrderListSortField) -> Any:
    if field in {"created_at", "order_age"}:
        return order.get("created_at")
    if field == "executed_at":
        return order.get("executed_at") if order.get("filled_quantity") or order.get("status") == "Filled" else None
    if field == "symbol":
        return (_text(order.get("symbol")) or "", _text(order.get("side")) or "")
    if field == "filled_quantity":
        return (order.get("filled_quantity") or 0, order.get("quantity") or 0)
    if field == "price":
        return next((order[key] for key in ("avg_fill_price", "fill_price", "limit_price", "stop_price", "price")
                     if order.get(key) is not None), None)
    if field == "commission":
        return _commission(order)
    if field == "strategy":
        if str(order.get("strategy") or "").startswith("copilot-plan:"):
            return "copilot"
        return _text(order.get("strategy_name"), order.get("strategy"), order.get("order_source"), order.get("source"))
    if field == "action":
        return (_text(order.get("position_effect")) or "",
                _text(order.get("exit_reason_semantic"), order.get("execution_kind")) or "")
    return order.get(field)


def sort_order_list(
    orders: list[dict[str, Any]], field: OrderListSortField, direction: OrderListSortDirection,
) -> list[dict[str, Any]]:
    # Keep absent values at the end in both directions and order equal values
    # by descending ID so page boundaries are stable.
    values = [(order, _sort_value(order, field)) for order in orders]
    with_value = [(order, value) for order, value in values if value is not None]
    without_value = [order for order, value in values if value is None]
    with_value.sort(key=lambda item: item[0]["id"], reverse=True)
    with_value.sort(key=lambda item: item[1], reverse=(direction == "desc") != (field == "order_age"))
    without_value.sort(key=lambda order: order["id"], reverse=True)
    return [order for order, _ in with_value] + without_value


def order_list_subtotal(orders: list[dict[str, Any]]) -> dict[str, float | None]:
    pnl = [Decimal(str(order["pnl"])) for order in orders if order.get("pnl") is not None]
    commission = [amount for order in orders if (amount := _commission(order)) is not None]
    return {
        "pnl": float(sum(pnl)) if pnl else None,
        "commission": float(sum(commission)) if commission else None,
    }
