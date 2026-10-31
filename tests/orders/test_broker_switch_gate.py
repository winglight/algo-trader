"""Execution selection belongs to Runner; Orders propagates its business result."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.broker.errors import BrokerError
from src.orders.config import OrdersServiceSettings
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
