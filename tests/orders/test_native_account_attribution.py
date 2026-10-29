from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock
import pytest
from src.orders.repository import OrderRepository
from src.orders.config import OrdersServiceSettings
from src.orders.service import OrderExecutionService, OrderSubmission, OrderExecutionError
from src.orders.models import OrderRecord, OrderSide, OrderType, PositionEffect

@pytest.mark.asyncio
async def test_legacy_accountless_orders_require_their_own_native_fill_account():
    repo=OrderRepository(lambda:None)
    repo._get_available_columns=AsyncMock(return_value={'status','symbol','account','id'})
    repo.fetch_all=AsyncMock(side_effect=[[
        {'id':1,'account':None,'symbol':'MNQ'}, {'id':2,'account':None,'symbol':'MNQ'},
        {'id':3,'account':None,'symbol':'MNQ'}], [
        {'order_id':1,'adapter_metadata':{'extensions':{'accounting':{'executionEvidence':{'account':'U1'}}}}},
        {'order_id':2,'adapter_metadata':{'extensions':{'accounting':{'executionEvidence':{'account':'DU1'}}}}}]])
    rows=await repo.list_filled_orders_for_attribution(symbol='MNQ',account='DU1')
    assert [(r.id,r.account) for r in rows] == [(2,'DU1')]

@pytest.mark.asyncio
@pytest.mark.parametrize('requested', [None,'DU1','U1'])
async def test_pending_record_pins_selected_native_account_before_ownership_preview(requested):
    repo=AsyncMock();repo.add_change_listener=Mock()
    repo.fetch_one.return_value={'broker_account_ref':'DU1'}
    repo.create.side_effect=lambda r:r
    service=OrderExecutionService(repository=repo,settings=OrdersServiceSettings())
    service._broker_manifest_cache={'profile_id':'paper-profile'}
    submission=OrderSubmission(symbol='MNQ',side=OrderSide.BUY,quantity=1,order_type=OrderType.MARKET,
        account=requested,position_effect=PositionEffect.OPEN)
    args=(submission,'entry','FUT','CME','DAY',datetime.now(timezone.utc),'ibkr_paper')
    if requested=='U1':
        with pytest.raises(OrderExecutionError,match='account_unconfirmed'):await service._create_pending_record(*args)
        repo.create.assert_not_called()
    else:
        record=await service._create_pending_record(*args)
        assert record.account==submission.account=='DU1'

def test_episode_filter_never_inherits_another_account_owner():
    service=OrderExecutionService(repository=AsyncMock(),settings=OrdersServiceSettings())
    close=OrderRecord(adapter_id='ibkr_paper',account='DU1',symbol='MNQ')
    records=[OrderRecord(id=1,adapter_id='ibkr_paper',account='U1'),
             OrderRecord(id=2,adapter_id='ibkr_paper',account=None),
             OrderRecord(id=3,adapter_id='ibkr_paper',account='DU1')]
    assert [r.id for r in service._current_position_attribution_records(close,records)]==[3]
