"""Execution selection belongs to Runner; Orders propagates its business result."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.broker.errors import BrokerError
from src.orders.config import OrdersServiceSettings
from src.orders.routes.orders import router
from src.orders.service import OrderExecutionService

@pytest.mark.asyncio
async def test_orders_preserves_runner_rejection_without_reading_connection_metadata():
    broker=SimpleNamespace(check_trading_gate=AsyncMock(side_effect=BrokerError('Configured loss protection is active',code='risk_global_halt')))
    repository=SimpleNamespace(fetch_one=AsyncMock(side_effect=AssertionError('No broker/account lookup in Orders')))
    service=OrderExecutionService(repository,OrdersServiceSettings(),ib_client_factory=lambda:broker)
    with pytest.raises(BrokerError,match='loss protection') as result:
        await service._enforce_global_risk_gate()
    assert result.value.code=='risk_global_halt'
    broker.check_trading_gate.assert_awaited_once_with()
    repository.fetch_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_broker_connection_failure_at_final_gate_returns_503_before_dispatch():
    broker = SimpleNamespace(
        get_manifest=AsyncMock(return_value={}),
        check_trading_gate=AsyncMock(side_effect=httpx.ConnectError("All connection attempts failed")),
    )
    repository = SimpleNamespace(get_by_command_id=AsyncMock(return_value=None))
    service = OrderExecutionService(repository, OrdersServiceSettings(), ib_client_factory=lambda: broker)
    service._create_pending_record = AsyncMock()
    service._submit_to_ib = AsyncMock()
    app = FastAPI()
    app.state.order_service = service
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
        result = await client.post("/orders/intent", json={
            "intentId": "fixture-preflight", "symbol": "QQQ", "side": "sell", "quantity": 100,
            "orderType": "market", "ts": "2026-12-04T15:05:12Z", "source": "studio",
            "metadata": {"currentPosition": 0},
        })

    assert result.status_code == 503
    assert result.json() == {"detail": {
        "code": "broker_preflight_unavailable",
        "message": "Broker execution service is unavailable. The order was not sent.",
    }}
    broker.check_trading_gate.assert_awaited_once_with()
    service._create_pending_record.assert_not_awaited()
    service._submit_to_ib.assert_not_awaited()
    assert service.active_submissions == 0
