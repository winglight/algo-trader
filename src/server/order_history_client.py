from collections.abc import Mapping
from typing import Any

from ati_shared_sdk.common.orders_api import OrderListResponse, OrderServiceClient
from src.orders.order_list_contract import OrderHistoryResponse


class GatewayOrderServiceClient(OrderServiceClient):
    """Keep the Trading System's order history subtotal in the gateway response."""

    async def list_orders(self, params: Mapping[str, Any]) -> OrderListResponse:
        if not params.get("sort_by"):
            return await super().list_orders(params)
        payload = await self._request("GET", "/orders", params=dict(params))
        return OrderHistoryResponse.model_validate(payload)
