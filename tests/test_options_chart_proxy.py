"""Run the real Gateway helper with HTTP MockTransport and real SDK DTO/JWT.

Only app license/session/feature dependencies are replaced. No options business
source or full Gateway startup is needed for this private HTTP contract.
"""
import ast
import asyncio
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from ati_shared_sdk.common.http_security import verify_token
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage

SECRET='fixture-signing-key-for-private-test-only'
TARGET=ExecutionTarget(account_id='fixture-account',broker='IBKR',environment='PAPER',profile_id='fixture-profile',expected_generation=7)


def wire(value):return value.isoformat().replace('+00:00','Z')


@pytest.fixture
def proxy(monkeypatch):
    state=SimpleNamespace(enabled=True,allowed=True,valid=True,requests=[],guard_calls=0,entitlements=[])
    license_module=types.ModuleType('src.server.license')
    def entitlement(request, name, **kwargs):
        state.entitlements.append(name)
        if not state.allowed:raise PermissionError('fixture denied')
    license_module.require_runtime_entitlement=entitlement
    monkeypatch.setitem(sys.modules,'src.server.license',license_module)
    package=types.ModuleType('chart_proxy_fixture');package.__path__=[]
    options=types.ModuleType('chart_proxy_fixture.options');options.options_enabled=lambda:state.enabled
    monkeypatch.setitem(sys.modules,'chart_proxy_fixture',package)
    monkeypatch.setitem(sys.modules,'chart_proxy_fixture.options',options)
    async def guard(websocket,force=False):
        assert force
        state.guard_calls+=1
        return state.valid
    path=Path(__file__).parents[1]/'src/server/routes/websocket.py'
    node=next(n for n in ast.parse(path.read_text()).body if isinstance(n,ast.AsyncFunctionDef) and n.name=='_read_options_chart')
    ns=dict(__package__='chart_proxy_fixture',datetime=datetime,timezone=timezone,httpx=httpx,guard_browser_websocket=guard)
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),ns)
    state.call=ns['_read_options_chart']
    return state


def environment(proxy, *, response_change=None):
    now=datetime.now(timezone.utc)
    metadata=dict(username='fixture-user',roles=['observer'],expires_at=wire(now+timedelta(minutes=5)))
    async def handler(request):
        proxy.requests.append(request)
        if response_change is not None:
            changed=response_change(request)
            if changed is not None:return changed
        if request.url.path.endswith('/chart-context'):
            return httpx.Response(200,json={'context':TARGET.model_dump(mode='json')})
        body=json.loads(request.content)
        return httpx.Response(200,json=dict(context=body['expected_context'],underlying=body['underlying'],timeframe=body['timeframe'],
            time_from=body['time_from'],time_to=body['time_to'],source='IBKR:native_stock_market',observed_at=body['time_to'],coverage='PARTIAL',display_only=True,
            bars=[dict(time=body['time_from'],open='1',high='2',low='1',close='2',volume='13')]))
    client=httpx.AsyncClient(transport=httpx.MockTransport(handler),cookies={'other_user_cookie':'must-not-forward'},headers={'authorization':'Bearer wrong-default-token'})
    app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(jwt_secret=SECRET),options_proxy_client=client,
        options_service_resolver=SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='https://options.fixture')))))
    ws=SimpleNamespace(app=app)
    args=dict(mode='history',record=SimpleNamespace(symbol='SPY'),start=now-timedelta(minutes=5),end=now,expected_context=TARGET.model_dump(mode='json'))
    return ws,metadata,args,client


def test_actual_helper_history_post_body_identity_and_no_cookie(proxy):
    async def run():
        ws,meta,args,client=environment(proxy)
        async with client:
            page=await proxy.call(ws,meta,**args)
        assert type(page) is UnderlyingHistoryPage and page.bars[0].volume=='13'
        assert len(proxy.requests)==1
        request=proxy.requests[0]
        assert request.method=='POST' and request.url.path=='/options-api/v1/research/underlying-catchup'
        assert not request.url.query and 'cookie' not in request.headers
        body=json.loads(request.content)
        assert type(body['expected_context']) is dict and body['expected_context']==args['expected_context']
        assert body['time_from']==wire(args['start']) and body['time_to']==wire(args['end'])
        assert 'fixture-account' not in str(request.url)
        claims=verify_token(request.headers['authorization'].removeprefix('Bearer '),SECRET)
        assert claims['sub']==meta['username'] and claims['roles']==meta['roles']
        assert 0 < claims['exp']-datetime.now(timezone.utc).timestamp() <= 60
        assert proxy.guard_calls==2
        assert proxy.entitlements==['local_trading.monitoring.enabled']*2
    asyncio.run(run())


def test_actual_helper_initial_context_get_without_history(proxy):
    async def run():
        ws,meta,args,client=environment(proxy)
        async with client:result=await proxy.call(ws,meta,mode='context',record=args['record'])
        assert result==TARGET.model_dump(mode='json')
        assert len(proxy.requests)==1 and proxy.requests[0].method=='GET'
        assert proxy.requests[0].url.path.endswith('/chart-context')
        assert not proxy.requests[0].url.query and not proxy.requests[0].content
        assert 'cookie' not in proxy.requests[0].headers
    asyncio.run(run())


@pytest.mark.parametrize('reason',['expired','revoked','disabled','entitlement'])
def test_denied_before_read_never_sends_request(proxy,reason):
    async def run():
        ws,meta,args,client=environment(proxy)
        if reason=='expired':meta['expires_at']=wire(datetime.now(timezone.utc)-timedelta(seconds=1))
        elif reason=='revoked':proxy.valid=False
        elif reason=='disabled':proxy.enabled=False
        else:proxy.allowed=False
        async with client:
            with pytest.raises((ValueError,PermissionError)):await proxy.call(ws,meta,**args)
        assert proxy.requests==[]
    asyncio.run(run())


@pytest.mark.parametrize('reason',['revoked','entitlement','context'])
def test_native_read_cannot_escape_recheck_or_changed_context(proxy,reason):
    def change(request):
        if reason=='revoked':proxy.valid=False
        elif reason=='entitlement':proxy.allowed=False
        else:
            body=json.loads(request.content)
            context=dict(body['expected_context'],expected_generation=8)
            return httpx.Response(200,json=dict(context=context,underlying='SPY',timeframe='1Min',time_from=body['time_from'],time_to=body['time_to'],
                source='IBKR:native_stock_market',observed_at=body['time_to'],coverage='PARTIAL',bars=[]))
    async def run():
        ws,meta,args,client=environment(proxy,response_change=change)
        async with client:
            with pytest.raises((ValueError,PermissionError)):await proxy.call(ws,meta,**args)
        assert len(proxy.requests)==1
    asyncio.run(run())
