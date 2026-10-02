"""Strategy analytics facade that reads Orders through its HTTP interface."""
from datetime import datetime
from typing import Callable
from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient, OrdersClientUnavailable
from ati_shared_sdk.common.strategy_performance import FillEvent, FillQueryResult, OrderPageResult, StrategyPerformanceQuery


def _timestamp(value):
    return datetime.fromisoformat(value) if value else None


class StrategyPerformanceRepository:
    def __init__(self, orders_client: AsyncOrdersClient | Callable[[], AsyncOrdersClient | None]) -> None:
        self._client = orders_client

    async def _query(self, operation, strategy_id, **kwargs):
        query = StrategyPerformanceQuery(operation=operation, strategy_id=strategy_id, **kwargs)
        client = self._client() if callable(self._client) else self._client
        if client is None:
            raise OrdersClientUnavailable("Orders service client is not configured")
        return await client.query_strategy_performance(query.model_dump(mode="json"))

    async def fetch_fills(self, strategy_id, *, start=None) -> FillQueryResult:
        payload = await self._query("fills", strategy_id, start=start)
        fills = [FillEvent(**{**row, "timestamp": _timestamp(row["timestamp"])}) for row in payload["fills"]]
        return FillQueryResult(fills, _timestamp(payload.get("last_fill_at")))

    async def fetch_orders_page(self, strategy_id, *, start=None, end=None, page=1, page_size=50, filled_only=True) -> OrderPageResult:
        payload = await self._query("orders_page", strategy_id, start=start, end=end, page=page, page_size=page_size, filled_only=filled_only)
        return OrderPageResult(payload["items"], payload["total"], payload["page"], payload["page_size"], _timestamp(payload.get("last_fill_at")))

    async def latest_fill_timestamp(self, strategy_id, *, start=None):
        payload = await self._query("latest_fill", strategy_id, start=start)
        return _timestamp(payload.get("timestamp"))

    async def latest_order_activity(self, strategy_id, *, start=None, end=None):
        payload = await self._query("latest_activity", strategy_id, start=start, end=end)
        return _timestamp(payload.get("timestamp"))
