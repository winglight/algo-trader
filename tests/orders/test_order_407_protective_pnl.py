"""BUG-407: native protection retains the current opening through frozen fills.

Amounts use read-only order-detail evidence; the stale inventory is synthetic.
No production history is rewritten by this regression.
"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderSource, OrderStatus, PositionEffect
from src.orders.service import OrderExecutionService
from src.orders.performance_service import PerformanceService
from src.orders.order_performance import project_order_pnl
from tests.orders.performance_fixtures import FactsRepository, execution
from tests.risk_service.test_protective_order_lifecycle import service_and_context, build, BUILDERS


@pytest.mark.asyncio
@pytest.mark.parametrize('builder', BUILDERS)
@pytest.mark.parametrize('entry_id,close_id,entry_price,exit_price,hour,expected', [
    (431, 432, 29465, 29425.5, 16, -80.22),
    (435, 436, 29506.25, 29465, 18, -83.72),
])
async def test_current_protective_episode_flows_to_canonical_pnl(
    builder, entry_id, close_id, entry_price, exit_price, hour, expected
):
    opened = datetime(2026, 10, 26, hour, 5, 4, tzinfo=timezone.utc)
    closed = datetime(2026, 10, 26, hour, 55, tzinfo=timezone.utc)
    risk, context = service_and_context(opened_at=opened)
    submission = build(risk, context, builder)

    def entry(identifier, at, owner, price):
        return OrderRecord(id=identifier, adapter_id='ibkr_paper', symbol='MNQ',
            sec_type='FUT', local_symbol='MNQZ6', contract_fingerprint='conid:815824267',
            side=OrderSide.BUY, quantity=1, filled_quantity=1, status=OrderStatus.FILLED,
            executed_at=at, avg_fill_price=price, commission=.61,
            position_effect=PositionEffect.OPEN, metrics_owner_id=owner, strategy=owner)

    repository = AsyncMock()
    repository.add_change_listener = Mock()
    repository.list_filled_orders_for_attribution.return_value = [
        entry(162, datetime(2026, 9, 15, tzinfo=timezone.utc), 'spec-deployment:9', 30000),
        entry(entry_id, opened, 'spec-deployment:44', entry_price),
    ]
    orders = OrderExecutionService(repository=repository, settings=OrdersServiceSettings())
    order = OrderRecord(adapter_id='ibkr_paper', symbol='MNQ', sec_type='FUT',
        local_symbol='MNQZ6', contract_fingerprint='conid:815824267',
        side=submission.side, quantity=submission.quantity, status=OrderStatus.SUBMITTED,
        order_timestamp=closed, order_source=OrderSource.RISK,
        position_effect=PositionEffect.CLOSE, metrics_owner_id=submission.metrics_owner_id,
        deployment_id=44, raw_payload=submission.raw_payload)
    attribution = await orders._preview_exit_trade_attribution(order)
    assert attribution is not None
    assert [link.order_id for link in attribution.entry_links] == [str(entry_id)]
    orders._apply_trade_attribution_owner(order, attribution)
    order.entry_order_links = [link.as_dict() for link in attribution.entry_links]
    rows = [execution('entry', entry_id, 'BUY', 1, entry_price, 'spec-deployment:44', .61),
            execution('exit', close_id, 'SELL', 1, exit_price, 'spec-deployment:44', .61)]
    for row, when in zip(rows, (opened, closed)):
        row.update(symbol='MNQ', sec_type='FUT', instrument_id='conid:815824267',
                   fill_time=when, execution_multiplier=1)
        row['fill_metadata']['extensions']['accounting']['executionEvidence'] = {
            'contractMultiplier': '2'}
    rows[1]['fill_metadata'] = orders._freeze_fill_ownership(rows[1]['fill_metadata'], order)
    ownership = rows[1]['fill_metadata']['extensions']['accounting']['ownership']
    assert ownership['ownerId'] == 'spec-deployment:44'
    assert ownership['entryLinks'][0]['order_id'] == str(entry_id)
    ledger = await PerformanceService(FactsRepository(rows)).ledger()
    assert project_order_pnl(ledger.snapshot(reporting_policy='paper_matched_only'),
                             {str(close_id)})['pnl'] == pytest.approx(expected)
