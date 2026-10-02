from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI

from src.orders.routes.orders import router
from src.strategy.performance_repository import StrategyPerformanceRepository
from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient


class FakeOrders:
    async def _build_filters(self, query):
        return "", []

    async def fetch_all(self, sql, params):
        if "COUNT(*)" in sql:
            return [{"total": 1}]
        return [{"id": 1, "symbol": "MES", "side": "BUY", "action": "BUY", "status": "Filled",
                 "strategy": "7", "metrics_owner_id": "7", "order_source": "strategy",
                 "quantity": 1, "filled_quantity": 1, "fill_price": 5000,
                 "avg_fill_price": 5000, "executed_at": "2026-10-01 12:00:00",
                 "created_at": "2026-10-01 12:00:00", "updated_at": "2026-10-01 12:00:00"}]


@pytest.mark.asyncio
async def test_strategy_performance_facade_reads_orders_via_http():
    app = FastAPI()
    app.include_router(router)
    app.state.order_repository = FakeOrders()
    @app.get("/healthz")
    def health():
        return {"status": "ok"}
    client = AsyncOrdersClient("http://orders", transport=httpx.ASGITransport(app=app), max_retries=0)
    facade = StrategyPerformanceRepository(client)
    try:
        fills = await facade.fetch_fills("7")
        assert len(fills.fills) == 1
        assert fills.fills[0].price == 5000
        assert fills.fills[0].strategy_id == "7"
        expected = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        assert fills.last_fill_at == expected
        page = await facade.fetch_orders_page("7", page_size=10)
        assert page.total == 1
        assert page.items[0]["symbol"] == "MES"
        assert await facade.latest_fill_timestamp("7") == expected
        assert await facade.latest_order_activity("7") == expected
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as raw:
            invalid = await raw.post("/orders/strategy-performance/query", json={"operation": "delete", "strategy_id": "7"})
            assert invalid.status_code == 422
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_facade_resolves_client_after_service_discovery_binds_it():
    from ati_shared_sdk.common.strategy_orders_api import OrdersClientUnavailable
    client = None
    facade = StrategyPerformanceRepository(lambda: client)
    with pytest.raises(OrdersClientUnavailable):
        await facade.latest_fill_timestamp("7")
    class BoundClient:
        async def query_strategy_performance(self, query):
            assert query["strategy_id"] == "7"
            return {"timestamp": "2026-10-01T12:00:00+00:00"}
    client = BoundClient()
    assert await facade.latest_fill_timestamp("7") == datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
