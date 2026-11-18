"""Offline BUG-869 TTL regressions; no generation or trading requests."""
import asyncio
import re
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
import httpx
import pytest
from fastapi import FastAPI
from ati_shared_sdk.common.http_security import AuthenticatedUser,verify_token
from src.server.routes.copilot import router


@pytest.mark.parametrize('prefix',['/copilot','/api/copilot'])
@pytest.mark.parametrize('lifetime',[30,300])
@pytest.mark.parametrize('events',[False,True])
def test_proxy_stream_preserves_but_never_extends_browser_expiry(monkeypatch,prefix,lifetime,events):
    monkeypatch.setenv('ATI_COPILOT_ENABLED','true')
    app=FastAPI()
    app.state.settings=SimpleNamespace(jwt_secret='offline-fixture-secret')
    now=datetime.now(timezone.utc)
    expiry=now+timedelta(seconds=lifetime)
    @app.middleware('http')
    async def identity(request,call_next):
        request.state.user=AuthenticatedUser('offline-user',('reader',),now,expiry)
        return await call_next(request)
    class Resolver:
        async def resolve(self):return SimpleNamespace(base_url='http://offline-copilot.invalid')
    app.state.copilot_service_resolver=Resolver()
    seen=[]
    def native(request):
        seen.append(request)
        claims=verify_token(request.headers['authorization'].split(' ',1)[1],'offline-fixture-secret')
        assert claims['sub']=='offline-user'
        assert claims['roles']==['reader']
        assert claims['exp']<=int(expiry.timestamp())
        if events and lifetime==300:
            assert claims['exp']>int(now.timestamp())+240
        elif not events:
            assert claims['exp']<=int(datetime.now(timezone.utc).timestamp())+60
        assert request.headers['authorization']!='Bearer browser-fixture'
        return httpx.Response(200,json={'items':[]},headers={'Server-Timing':'copilot_query;dur=1.00'})
    app.state.copilot_transport=httpx.MockTransport(native)
    app.include_router(router)
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://offline-backend') as client:
            suffix='/sessions/offline-fixture/events' if events else '/sessions'
            result=await client.get(prefix+suffix,headers={'Authorization':'Bearer browser-fixture'})
            assert result.status_code==200
            assert len(seen)==1
            timing = result.headers['server-timing']
            if events:
                assert timing == 'copilot_query;dur=1.00'
            else:
                assert timing.startswith('copilot_query;dur=1.00, ')
                stages = dict(re.findall(r'(copilot_[a-z_]+);dur=([0-9.]+)', timing))
                assert set(stages) == {'copilot_query', 'copilot_discovery', 'copilot_upstream_headers',
                                       'copilot_upstream_body', 'copilot_proxy_total'}
                total = float(stages['copilot_proxy_total'])
                assert total >= max(float(stages[k]) for k in stages if k != 'copilot_query')
    asyncio.run(check())
