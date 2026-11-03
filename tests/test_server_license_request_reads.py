"""Synchronous license I/O must not serialize unrelated async HTTP requests."""
import asyncio
from copy import deepcopy
from threading import Event, get_ident
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, Request

from src.server.license import get_license_snapshot, load_request_license_snapshot, require_runtime_entitlement


def test_cloud_snapshot_is_request_scoped_without_becoming_local_permission():
    async def scenario():
        state={'activation_required':False,'runtime_lease':{'entitlements':{'local_trading.monitoring.enabled':True,'local_trading.spec_runtime.enabled':True}}}
        calls=[]
        def snapshot():
            calls.append(get_ident())
            return deepcopy(state)
        app=FastAPI();app.state.license_manager=SimpleNamespace(snapshot=snapshot)
        @app.get('/spec/read')
        async def read(request:Request):
            await load_request_license_snapshot(request, request.app.state.license_manager)
            require_runtime_entitlement(request,'local_trading.monitoring.enabled')
            value=get_license_snapshot(request);value['runtime_lease']['entitlements'].clear()
            assert get_license_snapshot(request)['runtime_lease']['entitlements']
            return {'ok':True}
        main_thread=get_ident()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://local') as client:
            assert (await client.get('/spec/read')).status_code==200
            assert len(calls)==1 and calls[0]!=main_thread
            state['runtime_lease']['entitlements']['local_trading.spec_runtime.enabled']=False
            assert (await client.get('/spec/read')).status_code==200
            assert len(calls)==2,'No authorization snapshot survives into another request'
    asyncio.run(scenario())


def test_blocked_snapshot_does_not_block_the_event_loop():
    async def scenario():
        entered,release=Event(),Event()
        def snapshot():
            entered.set()
            assert release.wait(3)
            return {'activation_required':False}
        app=FastAPI();app.state.license_manager=SimpleNamespace(snapshot=snapshot)
        @app.get('/protected')
        async def protected(request:Request):
            await load_request_license_snapshot(request, request.app.state.license_manager)
            return {'ok':True}
        @app.get('/healthz')
        async def health():return {'ok':True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://local') as client:
            pending=asyncio.create_task(client.get('/protected'))
            try:
                assert await asyncio.to_thread(entered.wait,1)
                async with asyncio.timeout(.5):
                    assert (await client.get('/healthz')).status_code==200
            finally:
                release.set()
                assert (await pending).status_code==200
    asyncio.run(scenario())


def test_local_availability_does_not_query_an_unavailable_cloud_snapshot():
    from src.server.license import require_service_license
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        license_manager=SimpleNamespace(snapshot=lambda: (_ for _ in ()).throw(RuntimeError('offline'))))))
    require_service_license(request, 'orders')
    require_runtime_entitlement(request, 'local_trading.enabled')
