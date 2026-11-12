import asyncio
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
import httpx
from fastapi import FastAPI
from ati_shared_sdk.common.http_security import AuthenticatedUser,verify_token
from src.server.routes.copilot import router


def test_proxy_exchanges_identity_and_keeps_optional_service_independent(monkeypatch):
    monkeypatch.setenv('ATI_COPILOT_ENABLED','true')
    app=FastAPI()
    app.state.settings=SimpleNamespace(jwt_secret='fixture-secret')
    now=datetime.now(timezone.utc)
    @app.middleware('http')
    async def identity(request,call_next):
        request.state.user=AuthenticatedUser('fixture-user',('user',),now,now+timedelta(minutes=5))
        return await call_next(request)
    class Resolver:
        async def resolve(self):return SimpleNamespace(base_url='http://native-copilot')
    app.state.copilot_service_resolver=Resolver()
    seen=[]
    def native(request):
        seen.append(request)
        claims=verify_token(request.headers['authorization'].split(' ',1)[1],'fixture-secret')
        assert claims['sub']=='fixture-user'
        assert request.headers['authorization']!='Bearer browser-input'
        assert 'x-ati-cloud-authorization' not in request.headers
        assert request.url.path=='/copilot/sessions/resolve'
        return httpx.Response(200,json={'id':'actual-fixture-session'})
    app.state.copilot_transport=httpx.MockTransport(native)
    app.include_router(router)
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://backend') as client:
            response=await client.post('/api/copilot/sessions/resolve',json={'scope':{'domain':'fixture'}},headers={'Authorization':'Bearer browser-input','x-ati-cloud-authorization':'must-not-forward'})
            assert response.status_code==200,response.text
            assert response.json()['id']=='actual-fixture-session'
            assert len(seen)==1
            monkeypatch.setenv('ATI_COPILOT_ENABLED','false')
            assert (await client.post('/copilot/sessions/resolve',json={})).status_code==410
            assert (await client.get('/copilot/status')).json()=={'enabled':False}
            assert len(seen)==1
    asyncio.run(check())
