from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.orders import OrderSide,PositionEffect
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.future_protection import register_native_protection
from tests.orders.test_status_event_dedupe import _build_record


@pytest.mark.asyncio
async def test_native_protection_is_registered_once_under_the_exact_parent_account_and_owner():
    parent=_build_record();parent.symbol='MNQ';parent.account='DU_TEST';parent.adapter_order_id='201'
    parent.client_order_id='entry';parent.metrics_owner_id='spec-deployment:44';parent.deployment_id=44
    async def create(child):child.id=102;return child
    async def replay(child,ids):return child
    repo=N(get_by_identifiers=AsyncMock(return_value=None),create=AsyncMock(side_effect=create))
    service=N(_repository=repo,_replay_cached_updates=AsyncMock(side_effect=replay))
    result=N(adapter_metadata={'extensions':{'nativeFuturesProtection':{
        'parentAdapterOrderId':'201','adapterOrderId':'202','stopPrice':'29960'}}})
    child=await register_native_protection(service,parent,result)
    assert child.parent_order_id=='101' and child.source=='native_future_protection'
    assert child.side==OrderSide.SELL and child.reduce_only and child.position_effect==PositionEffect.CLOSE
    assert child.metrics_owner_id==parent.metrics_owner_id and child.account=='DU_TEST'
    repo.get_by_identifiers.return_value=child
    assert await register_native_protection(service,parent,result) is child
    repo.create.assert_awaited_once()
    child.account='DU_OTHER'
    with pytest.raises(OptionDomainError,match='FUTURE_PROTECTION_CONFLICT'):
        await register_native_protection(service,parent,result)
