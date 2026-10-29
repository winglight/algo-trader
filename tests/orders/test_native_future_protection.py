from types import SimpleNamespace as N
import asyncio
from hashlib import sha256
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.orders import OrderSide,PositionEffect
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.future_protection import register_native_protection,recover_native_protection
from tests.orders.test_status_event_dedupe import _build_record


@pytest.mark.asyncio
async def test_native_protection_is_registered_once_under_the_exact_parent_account_and_owner():
    parent=_build_record();parent.symbol='MNQ';parent.account='DU_TEST';parent.adapter_order_id='201'
    parent.client_order_id='entry';parent.metrics_owner_id='spec-deployment:44';parent.deployment_id=44
    async def create(child):child.id=102;return child
    async def replay(child,ids):return child
    repo=N(get_by_identifiers=AsyncMock(return_value=None),create=AsyncMock(side_effect=create))
    service=N(_repository=repo,_replay_cached_updates=AsyncMock(side_effect=replay),
              _native_future_protection_lock=asyncio.Lock())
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


def recovery_fixture():
    parent=_build_record();parent.symbol='MNQ';parent.sec_type='FUT';parent.account='DU_TEST'
    parent.adapter_order_id='201';parent.client_order_id='entry';parent.quantity=1
    parent.metrics_owner_id='spec-deployment:6';parent.deployment_id=6
    parent.contract_fingerprint='conid:123';parent.position_effect=PositionEffect.OPEN
    parent.side=OrderSide.BUY
    children=[]
    async def find(**keys):
        if keys.get('adapter_order_id')=='201':return parent
        return children[0] if children else None
    async def create(child):
        await asyncio.sleep(0)
        child.id=102;children.append(child);return child
    async def replay(child,ids):return child
    repo=N(get_by_identifiers=AsyncMock(side_effect=find),create=AsyncMock(side_effect=create))
    service=N(_repository=repo,_replay_cached_updates=AsyncMock(side_effect=replay),
              _native_future_protection_lock=asyncio.Lock())
    # Native trade snapshots used status.parentId and top-level client_order_id
    # before the explicit order-parent fields were added.
    update=N(adapter_id='ibkr_paper',adapter_order_id='202',status='PreSubmitted',
        client_order_id='fprot-'+sha256(b'entry').hexdigest()[:40],message={
        'order':{'orderId':202,'permId':1202,'account':'DU_TEST','orderType':'STP',
                 'openClose':'C','action':'SELL','totalQuantity':1,'auxPrice':29960},
        'status':{'status':'PreSubmitted','parentId':201},
        'contract':{'conId':123,'symbol':'MNQ','secType':'FUT'}})
    return service,parent,update,children


@pytest.mark.asyncio
async def test_late_native_confirmation_recovers_child_without_submission_response_and_dedupes_races():
    service,parent,update,children=recovery_fixture()
    results=await asyncio.gather(*(recover_native_protection(service,update) for _ in range(3)))
    assert len(children)==1 and all(child is children[0] for child in results)
    child=children[0]
    assert child.parent_order_id==str(parent.id) and child.account==parent.account
    assert child.metrics_owner_id=='spec-deployment:6' and child.stop_price==29960
    assert child.reduce_only and child.position_effect is PositionEffect.CLOSE
    service._repository.create.assert_awaited_once()


@pytest.mark.parametrize('change',[
    'wrong_account','wrong_contract','wrong_side','wrong_quantity','wrong_reference',
    'wrong_parent','missing_permid','pending_child','wrong_type','wrong_stop','closed_parent',
])
@pytest.mark.asyncio
async def test_late_child_recovery_requires_exact_native_proof(change):
    service,parent,update,children=recovery_fixture();order=update.message['order']
    if change=='wrong_account':order['account']='DU_OTHER'
    elif change=='wrong_contract':update.message['contract']['conId']=456
    elif change=='wrong_side':order['action']='BUY'
    elif change=='wrong_quantity':order['totalQuantity']=2
    elif change=='wrong_reference':update.client_order_id='fprot-unrelated'
    elif change=='wrong_parent':update.message['status']['parentId']=0
    elif change=='missing_permid':order['permId']=0
    elif change=='pending_child':update.status='PendingSubmit'
    elif change=='wrong_type':order['orderType']='MKT'
    elif change=='wrong_stop':order['auxPrice']=float('nan')
    elif change=='closed_parent':parent.position_effect=PositionEffect.CLOSE
    assert await recover_native_protection(service,update) is None
    assert not children;service._repository.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_child_before_parent_identifier_can_be_matched_after_parent_commit():
    service,parent,update,children=recovery_fixture()
    find=service._repository.get_by_identifiers.side_effect
    service._repository.get_by_identifiers.side_effect=None
    service._repository.get_by_identifiers.return_value=None
    assert await recover_native_protection(service,update) is None
    service._repository.get_by_identifiers.side_effect=find
    assert await recover_native_protection(service,update) is children[0]
