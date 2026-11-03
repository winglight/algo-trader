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
    parent.raw_payload={'position_effect':'OPEN','positionEffect':'OPEN','intent_type':'ENTRY',
                        'metadata':{'positionEffect':'OPEN','intentType':'ENTRY','reduce_only':False}}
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
    from src.orders.display_semantics import resolve_executed_position_effect
    assert resolve_executed_position_effect(child) is PositionEffect.CLOSE
    assert child.raw_payload['position_effect'] == child.raw_payload['metadata']['position_effect'] == 'CLOSE'
    assert child.raw_payload['intent_type'] == child.raw_payload['metadata']['intentType'] == 'EXIT'
    assert child.raw_payload['metadata']['reduce_only'] is True
    assert parent.raw_payload['position_effect'] == 'OPEN'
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


def historical_fixture():
    from copy import deepcopy
    from datetime import datetime, timezone
    from ati_shared_sdk.common.trade_update import TradeUpdate
    service,parent,_,children=recovery_fixture()
    parent.id=524;parent.adapter_order_id='173648';parent.client_order_id='db3fd6e2-a7ae-4a36-be90-8752fd81babd'
    parent.side=OrderSide.SELL;parent.contract_fingerprint='conid:815824267'
    parent.raw_payload={'metadata':{'entryProtection':{'distancePoints':105.24929497196426},'ibOpenClose':'O'}}
    ref='fprot-'+sha256(parent.client_order_id.encode()).hexdigest()[:40]
    assert ref=='fprot-2534769f851949b303ad1aade7d154198af3946a'
    service._repository.find_native_future_protection_parent=AsyncMock(return_value=parent)
    contract={'conId':815824267,'symbol':'MNQ','secType':'FUT','localSymbol':'MNQZ6','multiplier':'2','currency':'USD'}
    when=datetime(2026,10,29,15,33,28,tzinfo=timezone.utc)
    completed=TradeUpdate(adapter_id='ibkr_paper',adapter_order_id=None,adapter_order_ref='1426890514',
        client_order_id=ref,status='Filled',event_time=when,message={
        'source':'poll.completed_orders','contract':deepcopy(contract),
        'order':{'orderId':0,'parentId':0,'permId':1426890514,'orderRef':ref,'account':parent.account,
                 'orderType':'STP','openClose':'C','action':'BUY','totalQuantity':'0.0','auxPrice':29664.75},
        'status':{'status':'Filled','parentId':0,'completedStatus':'Filled Size: 1'}})
    execution=TradeUpdate(adapter_id='ibkr_paper',adapter_order_id='173649',adapter_order_ref='1426890514',
        adapter_execution_id='native-stop-close',status=None,event_time=when,last_fill_quantity=1,
        last_fill_price=29664,message={'source':'poll.executions','contract':deepcopy(contract),
        'execution':{'orderId':173649,'permId':1426890514,'orderRef':ref,'execId':'native-stop-close',
                     'acctNumber':parent.account,'side':'BOT','shares':1,'cumQty':1,'price':29664,'time':when.isoformat()},
        'commissionReport':{'execId':'native-stop-close','commission':0.61,'currency':'USD'}})
    return service,parent,completed,execution,children


@pytest.mark.parametrize('execution_first',[False,True])
@pytest.mark.asyncio
async def test_completed_zero_ids_and_quantity_join_actual_execution_under_exact_parent(execution_first):
    service,parent,completed,execution,children=historical_fixture()
    first,second=(execution,completed) if execution_first else (completed,execution)
    assert await recover_native_protection(service,first) is None
    service._repository.create.assert_not_awaited()
    child=await recover_native_protection(service,second)
    assert child is children[0]
    assert child.adapter_order_id=='173649' and child.adapter_order_ref=='1426890514'
    assert child.parent_order_id=='524' and child.account==parent.account
    assert child.quantity==1 and child.stop_price==29664.75 and child.side is OrderSide.BUY
    assert child.raw_payload['metadata']['ibOpenClose']=='C'
    assert child.order_timestamp==execution.event_time and child.metrics_owner_id=='spec-deployment:6'
    assert child.entry_order_links==[{'order_id':'524','quantity':1,'strategy_id':'spec-deployment:6'}]
    assert child.raw_payload['nativeProtectionEvidence']['order']['totalQuantity']=='0.0'
    assert child.raw_payload['nativeProtectionEvidence']['execution']['price']==29664
    service._repository.find_native_future_protection_parent.assert_awaited_once_with(
        account=parent.account,contract_fingerprint='conid:815824267',client_order_ref=completed.client_order_id)
    # Replayed confirmations find the same child and do not create another order.
    assert await recover_native_protection(service,second) is child
    service._repository.create.assert_awaited_once()
    assert '1426890514' in service._replay_cached_updates.await_args.args[1]


@pytest.mark.parametrize('change',[
    'account','contract','ref','perm','side','shares','cumulative','execution_id',
    'admission','parent_closed','unowned','nonterminal','type','open_close','quantity','stop','api_conflict','price',
])
@pytest.mark.asyncio
async def test_historical_recovery_never_guesses_from_incomplete_or_conflicting_evidence(change):
    service,parent,completed,execution,children=historical_fixture()
    if change=='account':execution.message['execution']['acctNumber']='DU_OTHER'
    elif change=='contract':execution.message['contract']['conId']=999
    elif change=='ref':execution.message['execution']['orderRef']='fprot-other'
    elif change=='perm':execution.message['execution']['permId']=1426890515;execution.adapter_order_ref='1426890515'
    elif change=='side':execution.message['execution']['side']='SLD'
    elif change=='shares':execution.message['execution']['shares']=2
    elif change=='cumulative':execution.message['execution']['cumQty']=2
    elif change=='execution_id':execution.message['execution']['execId']=''
    elif change=='admission':parent.raw_payload={}
    elif change=='parent_closed':parent.position_effect=PositionEffect.CLOSE
    elif change=='unowned':parent.metrics_owner_id=None
    elif change=='nonterminal':completed.status='PreSubmitted'
    elif change=='type':completed.message['order']['orderType']='MKT'
    elif change=='open_close':completed.message['order']['openClose']='O'
    elif change=='quantity':completed.message['order']['totalQuantity']=2
    elif change=='stop':completed.message['order']['auxPrice']=float('nan')
    elif change=='api_conflict':completed.message['order']['orderId']=173650
    elif change=='price':execution.message['execution']['price']=float('nan')
    assert await recover_native_protection(service,completed) is None
    assert await recover_native_protection(service,execution) is None
    assert not children


@pytest.mark.asyncio
async def test_execution_only_native_stop_is_identified_and_never_enters_fuzzy_matching():
    from src.orders.future_protection import native_protection_ref
    from src.orders.service import OrderExecutionService
    from src.orders.config import OrdersServiceSettings
    service,parent,completed,execution,children=historical_fixture()
    repo=AsyncMock()
    repo.add_change_listener=lambda _:None
    repo.get_by_adapter_order_ref.return_value=None
    repo.get_by_adapter_order_id.return_value=None
    repo.get_fill_by_adapter_execution_id.return_value=None
    actual=OrderExecutionService(repository=repo,settings=OrdersServiceSettings())
    actual._match_order_by_context=AsyncMock()
    assert native_protection_ref(execution)==completed.client_order_id
    assert await actual._locate_order(execution) is None
    actual._match_order_by_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovered_child_actual_fill_enters_existing_pipeline_with_native_multiplier_and_ownership():
    from src.orders.service import OrderExecutionService
    from src.orders.config import OrdersServiceSettings
    service,parent,completed,execution,children=historical_fixture()
    await recover_native_protection(service,completed)
    child=await recover_native_protection(service,execution)
    fills={}
    async def insert(fill):
        if fill.adapter_execution_id in fills:return fills[fill.adapter_execution_id],False
        fills[fill.adapter_execution_id]=fill;return fill,True
    repo=N(get_fill_by_adapter_execution_id=AsyncMock(side_effect=lambda adapter,ident:fills.get(ident)),
           insert_fill=AsyncMock(side_effect=insert))
    actual=OrderExecutionService(repository=repo,settings=OrdersServiceSettings(enable_child_fill_orders=False))
    actual._refresh_order_metrics=AsyncMock()
    # Completed status is not an execution and cannot manufacture a fill.
    assert (await actual._record_order_fill(child,completed))[0] is False
    assert not fills
    assert (await actual._record_order_fill(child,execution))[0] is True
    assert (await actual._record_order_fill(child,execution))[0] is False
    assert len(fills)==1
    fill=fills['native-stop-close']
    assert fill.order_id==child.id and fill.price==29664 and fill.quantity==1
    assert fill.fill_time==execution.event_time and fill.commission==0.61
    accounting=fill.adapter_metadata['extensions']['accounting']
    assert accounting['executionEvidence']['contractMultiplier']=='2'
    assert accounting['ownership']['ownerId']=='spec-deployment:6'
    assert accounting['ownership']['entryLinks'][0]['order_id']=='524'
