import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerContractError, BrokerCapabilityError
from algo_trader_broker_sdk.options import OptionScope, BrokerOptionBinding, OptionBar, option_from_payload
from algo_trader_broker_sdk.options_calendar import OptionCalendar, OptionCalendarSource, OptionTradingSession
from algo_trader_broker_sdk.options_bars import *
from ati_shared_sdk.common.broker.option_bar_stream_client import open_bars
from ati_shared_sdk.common.options.errors import OptionDomainError

STAMP='2026-11-11T15:01:00Z'
ID='opt_'+'b'*64
SCOPE=OptionScope('options/1.0','a'*64,'ibkr_paper',2551,'fixture-account','paper')
BINDING=BrokerOptionBinding('ibkr_paper','0.4.0rc1','paper',SCOPE.account,ID,'123','ABC','SMART',STAMP,'v1')
REQ=OptionBarSubscription(**dataclass_to_payload(SCOPE),bindings=(BINDING,),feed='provider_native',timeframe='1Min',owner_id='owner',lease_seconds=30)
CAL=OptionCalendar(SCOPE,'2026-11-11','America/New_York','2026-11-11T15:00:00Z','2026-11-11T15:30:00Z','native-v1',
    (OptionCalendarSource('https://fixture.invalid/calendar','2026-11-11T15:00:00Z','2026-11-11T00:00:00Z','2026-11-12T00:00:00Z','r1'),),
    (OptionTradingSession(ID,'2026-11-11',True,'2026-11-11T14:30:00Z','2026-11-11T21:00:00Z',None,None,None,('NO_ENTRY_POLICY',)),))
UPDATE=OptionBarUpdate(SCOPE,BINDING,'provider_native','1Min',OptionBar(ID,'2026-11-11T15:00:00Z','1','2','1','2',7),'IBKR_HISTORICAL_UPDATE',STAMP,CAL,False)

def test_roundtrip_exact_contract_and_raw_ohlcv():
    assert option_from_payload(OptionBarSubscription,dataclass_to_payload(REQ)) == REQ
    assert validate_bar_update(REQ,option_from_payload(OptionBarUpdate,dataclass_to_payload(UPDATE))) == UPDATE
    assert UPDATE.bar.volume == 7 and UPDATE.bar.time=='2026-11-11T15:00:00Z'

@pytest.mark.parametrize('field,value',[('feed','OTHER'),('owner_id',''),('timeframe','5Sec'),('lease_seconds',0)])
def test_reject_invalid_subscription(field,value):
    if field=='feed':
        with pytest.raises(BrokerContractError): validate_bar_update(replace(REQ,feed=value),UPDATE)
    else:
        with pytest.raises(BrokerContractError): replace(REQ,**{field:value})

@pytest.mark.parametrize('binding',[replace(BINDING,broker_contract_id='999'),replace(BINDING,local_symbol='WRONG'),replace(BINDING,adapter_version='different')])
def test_full_binding_not_symbol_only(binding):
    with pytest.raises(BrokerContractError): validate_bar_update(replace(REQ,bindings=(binding,)),UPDATE)

def test_native_calendar_and_generation_fences():
    with pytest.raises(BrokerContractError): replace(UPDATE,scope=replace(SCOPE,expected_generation=2552))
    with pytest.raises(BrokerContractError): replace(UPDATE,received_at='2026-11-11T15:31:00Z')
    with pytest.raises(BrokerContractError): replace(UPDATE,bar=replace(UPDATE.bar,time='2026-11-10T15:00:00Z'))
    # Initial native snapshot can retain previous-day bars without creating them.
    assert replace(UPDATE,is_snapshot=True,bar=replace(UPDATE.bar,time='2026-11-10T15:00:00Z')).is_snapshot

def test_independent_capability_no_history_permission_inference():
    cap=OptionBarStreamCapability(SCOPE,'UNSUPPORTED',(),(),STAMP,'2026-11-11T15:02:00Z',('NO_NATIVE_BARS',))
    with pytest.raises(BrokerCapabilityError): cap.require_subscription(REQ,datetime(2026,11,11,15,1,tzinfo=timezone.utc))
    replace(cap,status='IMPLEMENTED',feeds=('provider_native',),timeframes=('1Min',)).require_subscription(REQ,datetime(2026,11,11,15,1,tzinfo=timezone.utc))
    with pytest.raises(BrokerContractError): replace(cap,status='IMPLEMENTED')

class Listener:
    def __init__(self, messages): self.messages=list(messages); self.closed=0
    def __aiter__(self): return self
    async def __anext__(self):
        if self.messages:return self.messages.pop(0)
        await asyncio.Future()
    async def aclose(self): self.closed+=1

class Client:
    def __init__(self,messages):
        self.calls=[];self.listener=Listener(messages)
        self._pubsub=SimpleNamespace(listen=AsyncMock(return_value=self.listener))
    async def _options_http(self,path,payload,expected_status=200):
        self.calls.append((path,payload))
        if path=='/bars/subscriptions':
            return dataclass_to_payload(OptionBarLease(SCOPE,'sub','channel','owner',(datetime.now(timezone.utc)+timedelta(seconds=30)).isoformat().replace('+00:00','Z')))
        if path.endswith('/heartbeat'):return dict(accepted=True,subscription_id='sub')
        return {'stopped':True}

def message(**changes):
    return dict(stream_id='sub',stream_type='option_bars',sequence=1,event_kind='data',payload=dataclass_to_payload(UPDATE),**changes)

def test_client_native_data_then_exact_release_no_history_reads():
    async def run():
        client=Client([message()]);stream=await open_bars(client,REQ)
        assert await anext(stream)==UPDATE
        await stream.aclose();await stream.aclose()
        assert [p for p,_ in client.calls]==['/bars/subscriptions','/bars/subscriptions/sub/heartbeat','/bars/subscriptions/sub/stop']
        assert client.listener.closed==1
        assert client.calls[-1][1]['owner_id']=='owner'
    asyncio.run(run())

@pytest.mark.parametrize('field,value',[('sequence',2),('stream_type','option_quotes'),('stream_id','other')])
def test_client_envelope_gap_closes_lease(field,value):
    async def run():
        payload=message();payload[field]=value
        client=Client([payload]);stream=await open_bars(client,REQ)
        with pytest.raises(OptionDomainError):await anext(stream)
        assert client.calls[-1][0].endswith('/stop') and client.listener.closed==1
    asyncio.run(run())

def test_listener_setup_failure_releases_owner():
    async def run():
        client=Client([]);client._pubsub.listen=AsyncMock(side_effect=RuntimeError('fixture'))
        with pytest.raises(RuntimeError):await open_bars(client,REQ)
        assert client.calls[-1][0].endswith('/stop')
    asyncio.run(run())

def test_cancel_pending_read_releases_owner():
    async def run():
        client=Client([]);stream=await open_bars(client,REQ)
        task=asyncio.create_task(anext(stream));await asyncio.sleep(0);task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert client.calls[-1][0].endswith('/stop') and client.listener.closed==1
    asyncio.run(run())

# HTTP parsing/authorization are existing shared helpers. This harness isolates
# the new route's native invocation, identity fence and exact-owner lifecycle.
def load_routes():
    import importlib.util, sys, types
    from pathlib import Path
    package=types.ModuleType('bar_route_fixture');package.__path__=[]
    sys.modules[package.__name__]=package
    helpers=types.ModuleType('bar_route_fixture.options_routes')
    def authorize(request, allowed):
        assert allowed==frozenset({'market'})
        if not request.authorized:raise PermissionError('fixture denied')
        return request.runtime
    async def parse(request, cls):return option_from_payload(cls,request.payload)
    helpers._authorize=authorize;helpers._parse=parse
    sys.modules[helpers.__name__]=helpers
    path=Path(__file__).parents[1]/'src/broker_runner/options_bar_stream_routes.py'
    if not path.exists():
        path=Path(__file__).parents[1]/'bug651-native/src/broker_runner/options_bar_stream_routes.py'
    spec=importlib.util.spec_from_file_location('bar_route_fixture.options_bar_stream_routes',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module

class Manager:
    publisher_available=True
    def __init__(self):self.iterator=None;self.metadata=None;self.stopped=[]
    async def start_stream(self,kind,iterator,**kwargs):
        assert kind=='option_bars' and kwargs['require_owner_activation'] is True
        assert kwargs['heartbeat_timeout_seconds']==30
        self.iterator=iterator;self.metadata=kwargs['metadata']
        return SimpleNamespace(stream_id='sub',channel='channel',owner_id=kwargs['owner_id'])
    def stream_metadata(self,identity):return self.metadata if identity=='sub' else None
    def heartbeat(self,identity,owner):return identity=='sub' and owner=='owner'
    async def stop_stream(self,identity):self.stopped.append(identity);return True

class Adapter:
    adapter_id='ibkr_paper'
    def __init__(self):self.starts=0;self.closed=0
    def bind_option_account(self,verified):pass
    async def option_bar_stream_capability(self,scope):
        now=datetime.now(timezone.utc)
        return OptionBarStreamCapability(scope,'IMPLEMENTED',('provider_native',),('1Min',),
            now.isoformat().replace('+00:00','Z'),(now+timedelta(seconds=30)).isoformat().replace('+00:00','Z'),())
    async def stream_option_bars(self,request):
        self.starts+=1
        try:
            yield UPDATE
            await asyncio.Future()
        finally:self.closed+=1

class Runtime:
    _nonce='connection1'
    def __init__(self,adapter):self.adapter=adapter;self.calls=0
    async def current_account(self,scope):assert scope==SCOPE;return self.adapter,None
    async def guard(self,scope):assert scope==SCOPE;self.calls+=1;return self.adapter,None

def request_for(adapter=None):
    manager=Manager();runtime=Runtime(adapter or Adapter())
    request=SimpleNamespace(authorized=True,runtime=runtime,payload=dataclass_to_payload(REQ),app=SimpleNamespace(state=SimpleNamespace(stream_manager=manager)))
    return request,manager,runtime

def test_runner_native_bar_push_and_owner_release():
    async def run():
        route=load_routes();request,manager,runtime=request_for()
        lease=await route.subscribe(request)
        assert lease['owner_id']=='owner' and runtime.adapter.starts==0
        assert await anext(manager.iterator)==UPDATE
        await manager.iterator.aclose();assert runtime.adapter.closed==1
        request.payload=dataclass_to_payload(OptionBarLeaseControl(**dataclass_to_payload(SCOPE),subscription_id='sub',owner_id='wrong'))
        with pytest.raises(OptionDomainError):await route.stop('sub',request)
        assert manager.stopped==[]
        request.payload['owner_id']='owner'
        assert await route.stop('sub',request)=={'stopped':True}
    asyncio.run(run())

def test_runner_rejects_old_extension_and_denied_auth_without_subscribe():
    async def run():
        route=load_routes();request,manager,runtime=request_for(SimpleNamespace(adapter_id='ibkr_paper',bind_option_account=lambda _:None))
        with pytest.raises(BrokerCapabilityError):await route.subscribe(request)
        assert manager.iterator is None
        request.authorized=False
        with pytest.raises(PermissionError):await route.subscribe(request)
    asyncio.run(run())

def test_runner_generation_fence_before_native_acquisition():
    async def run():
        route=load_routes();request,manager,runtime=request_for()
        await route.subscribe(request);runtime._nonce='connection2'
        with pytest.raises(OptionDomainError):await anext(manager.iterator)
        assert runtime.adapter.starts==0
    asyncio.run(run())

def test_runner_fences_generation_change_during_native_await():
    async def run():
        route=load_routes();request,manager,runtime=request_for()
        original=runtime.adapter.stream_option_bars
        async def switched(req):
            async for update in original(req):
                runtime._nonce='connection2'
                yield update
        runtime.adapter.stream_option_bars=switched
        await route.subscribe(request)
        with pytest.raises(OptionDomainError):await anext(manager.iterator)
    asyncio.run(run())

def test_runner_imports_with_old_broker_sdk_and_bar_action_is_explicit(monkeypatch):
    import builtins, importlib
    original_import=builtins.__import__
    original_module=importlib.import_module
    def old_import(name,*args,**kwargs):
        if name=='algo_trader_broker_sdk.options_bars':
            raise ModuleNotFoundError('fixture old broker SDK', name=name)
        return original_import(name,*args,**kwargs)
    def old_module(name,*args,**kwargs):
        if name=='algo_trader_broker_sdk.options_bars':
            raise ModuleNotFoundError('fixture old broker SDK', name=name)
        return original_module(name,*args,**kwargs)
    monkeypatch.setattr(builtins,'__import__',old_import)
    monkeypatch.setattr(importlib,'import_module',old_module)
    route=load_routes()  # Import itself must work, retaining explicit endpoints.
    assert route.router.routes and route.capability_router.routes
    async def run():
        request,manager,runtime=request_for()
        with pytest.raises(OptionDomainError) as caught:
            await route.subscribe(request)
        assert caught.value.code=='OPTION_BAR_STREAM_UNSUPPORTED'
        assert manager.iterator is None and runtime.adapter.starts==0
        request.payload=dataclass_to_payload(SCOPE)
        with pytest.raises(OptionDomainError) as caught:
            await route.capability(request)
        assert caught.value.code=='OPTION_BAR_STREAM_UNSUPPORTED'
    asyncio.run(run())

@pytest.mark.parametrize('missing',['fixture_nested_dependency',None])
def test_runner_does_not_hide_unrelated_import_failure(monkeypatch,missing):
    import importlib
    route=load_routes()
    def broken(name):
        if missing is None:raise ImportError('fixture broken module')
        raise ModuleNotFoundError('fixture missing nested dependency',name=missing)
    monkeypatch.setattr(importlib,'import_module',broken)
    with pytest.raises(ImportError) as caught:route._bar_contracts()
    assert not isinstance(caught.value,OptionDomainError)
