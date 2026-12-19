"""Order history query and response shared by Orders and the gateway."""

from typing import Literal

from pydantic import BaseModel

from ati_shared_sdk.common.orders_api import OrderListResponse

OrderListSortField = Literal[
    "id", "order_age", "symbol", "status", "filled_quantity", "price",
    "order_type", "pnl", "commission", "action", "executed_at", "strategy", "created_at",
]
OrderListSortDirection = Literal["asc", "desc"]


class OrderListSubtotal(BaseModel):
    """Sum of available amounts across matching rows, before pagination."""

    pnl: float | None = None
    commission: float | None = None


class OrderHistoryResponse(OrderListResponse):
    subtotal: OrderListSubtotal | None = None
