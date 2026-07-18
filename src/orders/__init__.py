"""Orders service domain models, execution, and persistence helpers."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from ati_shared_sdk.common.orders import OrderSide
from .models import OrderQuery, OrderRecord, OrderSource, OrderStatus, OrderType

__all__ = [
    "OrdersServiceSettings",
    "OrdersServiceResources",
    "load_orders_settings",
    "OrderRepository",
    "OrderQuery",
    "OrderRecord",
    "OrderSide",
    "OrderSource",
    "OrderStatus",
    "OrderType",
    "BulkCancelResult",
    "OrderExecutionError",
    "OrderNotFoundError",
    "OrderExecutionService",
    "OrderSubmission",
    "TradeUpdate",
    "create_app",
]

_LAZY_IMPORTS = {
    "OrdersServiceSettings": ("src.orders.config", "OrdersServiceSettings"),
    "OrdersServiceResources": ("src.orders.resources", "OrdersServiceResources"),
    "load_orders_settings": ("src.orders.config", "load_orders_settings"),
    "OrderRepository": ("src.orders.repository", "OrderRepository"),
    "BulkCancelResult": ("src.orders.service", "BulkCancelResult"),
    "OrderExecutionError": ("src.orders.service", "OrderExecutionError"),
    "OrderExecutionService": ("src.orders.service", "OrderExecutionService"),
    "OrderNotFoundError": ("src.orders.service", "OrderNotFoundError"),
    "OrderSubmission": ("src.orders.service", "OrderSubmission"),
    "TradeUpdate": ("ati_shared_sdk.common.trade_update", "TradeUpdate"),
    "create_app": ("src.orders.application", "create_app"),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        module_name, attribute = _LAZY_IMPORTS[name]
        module = import_module(module_name)
        value = getattr(module, attribute)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:  # pragma: no cover - convenience method
    return sorted(set(__all__ + list(globals())))
