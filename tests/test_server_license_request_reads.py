"""Synchronous license I/O must not serialize unrelated async HTTP requests."""
import asyncio
from copy import deepcopy
from threading import Event, get_ident
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, Request

from src.server.license import get_license_snapshot, load_request_license_snapshot, require_runtime_entitlement
from src.server.middleware import MembershipAccessMiddleware, LocalFeatureEntitlementMiddleware


def test_one_current_snapshot_per_request_and_revocation_on_next_request():
    async def scenario():
        state={'activation_required':False,'runtime_lease':{'entitlements':{'local_trading.monitoring.enabled':True,'local_trading.spec_runtime.enabled':True}}}
        calls=[]
        def snapshot():
            calls.append(get_ident())
            return deepcopy(state)
        app=FastAPI();app.state.license_manager=SimpleNamespace(snapshot=snapshot)
        app.add_middleware(MembershipAccessMiddleware);app.add_middleware(LocalFeatureEntitlementMiddleware)
        @app.get('/spec/read')
        async def read(request:Request):
            await load_request_license_snapshot(request)
            require_runtime_entitlement(request,'local_trading.monitoring.enabled')
            value=get_license_snapshot(request);value['runtime_lease']['entitlements'].clear()
            assert get_license_snapshot(request)['runtime_lease']['entitlements']
            return {'ok':True}
        main_thread=get_ident()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://local') as client:
            assert (await client.get('/spec/read')).status_code==200
            assert len(calls)==1 and calls[0]!=main_thread
            state['runtime_lease']['entitlements']['local_trading.spec_runtime.enabled']=False
            assert (await client.get('/spec/read')).status_code==403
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
        app.add_middleware(MembershipAccessMiddleware)
        @app.get('/protected')
        async def protected():return {'ok':True}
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


def test_snapshot_failure_cannot_bypass_membership_gate():
    async def scenario():
        def unavailable():raise RuntimeError('license unavailable')
        app=FastAPI();app.state.license_manager=SimpleNamespace(snapshot=unavailable)
        app.add_middleware(MembershipAccessMiddleware)
        @app.get('/protected')
        async def protected():return {'ok':True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app,raise_app_exceptions=False),base_url='http://local') as client:
            assert (await client.get('/protected')).status_code==500
    asyncio.run(scenario())
