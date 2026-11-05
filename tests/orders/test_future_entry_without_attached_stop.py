from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderSide, OrderType, PositionEffect
from src.orders.service import OrderExecutionService, OrderSubmission


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy_metadata', [{}, {'entryProtection': {'distancePoints': 110.4}}])
@pytest.mark.parametrize('side', [OrderSide.BUY, OrderSide.SELL])
async def test_mnq_entry_sends_only_the_requested_order_without_protection_requirement(legacy_metadata, side):
    service = OrderExecutionService(SimpleNamespace(), OrdersServiceSettings())
    runner = SimpleNamespace(place_future_order=AsyncMock(return_value='entry-receipt'))
    service._ensure_ib_client = AsyncMock(return_value=runner)
    submission = OrderSubmission(symbol='MNQ', side=side, quantity=1,
        order_type=OrderType.MARKET, sec_type='FUT', position_effect=PositionEffect.OPEN,
        metrics_owner_id='spec-deployment:6', raw_payload={'metadata': legacy_metadata})
    started = time()
    result = await service._submit_to_ib(submission=submission, sec_type='FUT',
        exchange='CME', currency='USD', tif='DAY')
    assert result == 'entry-receipt'
    runner.place_future_order.assert_awaited_once()
    request = runner.place_future_order.call_args.args[0]
    assert request.order_type == 'MKT' and request.stop_price is None
    assert request.adapter_parameters['executionPurpose'] == 'LEDGER_TRADING'
    assert started + 15 <= request.adapter_parameters['futureSendDeadlineEpochSeconds'] <= time() + 15
