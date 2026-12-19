from collections.abc import Mapping
from typing import Any

from ati_shared_sdk.common.orders_api import (
    OrderListResponse, OrderRecordPayload, OrderServiceClient, OrderServiceResponseError,
)
from src.orders.order_list_contract import OrderHistoryResponse


class GatewayOrderServiceClient(OrderServiceClient):
    """Keep the Trading System's order history subtotal in the gateway response."""

    async def list_orders(self, params: Mapping[str, Any]) -> OrderListResponse:
        sorted_history = bool(params.get("sort_by"))
        if not sorted_history and params.get("view") != "workspace":
            return await super().list_orders(params)
        # The read itself reports if Orders is unavailable. A separate
        # preflight doubles requests on a cold connection and can fail first.
        payload = await self._request("GET", "/orders", params=dict(params), ensure_ready=False)
        response_model = OrderHistoryResponse if sorted_history else OrderListResponse
        return response_model.model_validate(payload)

    async def get_order(self, order_id: int) -> OrderRecordPayload:
        payload = await self._request("GET", f"/orders/{order_id}", params={"pnl_view": "order"}, ensure_ready=False)
        record = payload.get("order") if isinstance(payload, Mapping) else None
        if not isinstance(record, Mapping):
            raise OrderServiceResponseError(502, "Orders service returned an unexpected payload")
        return OrderRecordPayload.model_validate(record)
