"""The Options Gateway preserves identity, command keys and durable SSE IDs."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from src.server.routes.options import router, options_proxy_lifespan
from tests.license_redis import make_license_manager
from tests.product_fixture import authorize_products


def test_options_namespace_preserves_commands_events_and_entitlement(monkeypatch):
    monkeypatch.setattr("src.server.routes.options.cloud_context_headers_from_request", lambda request: {"x-ati-cloud-authorization":"Bearer bound-cloud-user"})
    monkeypatch.setattr("src.server.routes.options.cloud_gateway_url_from_request", lambda request: "http://cloud-gateway:8200")
    app, seen = FastAPI(lifespan=options_proxy_lifespan), []
    manager = make_license_manager("options-gateway")
    state = manager.load_state()
    state.update(license_state="active", activation_required=False,
        runtime_lease=dict(cloud_lease_id="options-fixture", user_id="member", tenant_id="tenant",
            entitlements={"local_trading.enabled": True, "local_trading.monitoring.enabled": True},
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            offline_hard_deadline_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()))
    authorize_products(manager,monkeypatch,state=state)
    app.state.license_manager = manager
    app.state.options_service_resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://options")))
    def upstream(request):
        seen.append(request)
        assert request.headers["authorization"] == "Bearer original-local-user"
        assert "cookie" not in request.headers
        if request.url.path.endswith("/cloud-reference"):
            assert request.headers["x-ati-cloud-authorization"] == "Bearer bound-cloud-user"
            assert request.headers["x-ati-cloud-gateway-url"] == "http://cloud-gateway:8200"
            assert request.headers['x-ati-local-instance-id'] == state['install_id']
            assert request.headers['x-ati-local-cloud-user-id'] == 'member'
            assert request.headers['x-ati-local-cloud-tenant-id'] == 'tenant'
        else:
            assert "x-ati-cloud-authorization" not in request.headers
        if request.url.path.endswith("/events"):
            assert request.headers["last-event-id"] == "7"
            return httpx.Response(200, content=b'id: 8\nevent: option_event\ndata: {"event_id":"retained"}\n\n',
                headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        if request.url.path.endswith('/export'):
            return httpx.Response(200, text='report_as_of,basket_id\n', headers={
                'Content-Type':'text/csv', 'Content-Disposition':'attachment; filename="options-baskets.csv"',
                'Cache-Control':'no-store', 'X-Options-As-Of':'2026-10-09T00:00:00Z',
                'X-Options-Projection-Revision':'8', 'X-Options-Row-Count':'0'})
        if request.method == "POST":
            assert request.headers["idempotency-key"] == "same-command"
            assert request.content == b'{"context":null,"envelope":{}}'
            return httpx.Response(202, json={"status": "RECEIVED"})
        return httpx.Response(200, json={"items": [], "next_cursor": None}, headers={"Set-Cookie":"upstream_identity=previous; Path=/"})
    app.state.options_service_transport = httpx.MockTransport(upstream)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser("member", (), datetime.now(timezone.utc), datetime.now(timezone.utc)+timedelta(hours=1))
    app.include_router(router)
    with TestClient(app) as client:
        headers={"Authorization": "Bearer original-local-user"}
        assert client.get("/options-api/v1/baskets?limit=50", headers=headers).json()["items"] == []
        assert seen[-1].url.query == b"limit=50"
        pooled=app.state.options_proxy_client
        assert not pooled.is_closed
        response=client.post("/options-api/v1/imports", headers={**headers,"Idempotency-Key":"same-command"},
            content=b'{"context":null,"envelope":{}}')
        assert response.status_code == 202
        response=client.get("/options-api/v1/events?follow=false",headers={**headers,"Accept":"text/event-stream","Last-Event-ID":"7"})
        assert response.status_code == 200 and "id: 8" in response.text
        assert response.headers["content-type"] == "text/event-stream"
        response=client.get('/options-api/v1/baskets/export?environment=PAPER',headers=headers)
        assert response.status_code == 200 and response.text == 'report_as_of,basket_id\n'
        assert response.headers['content-disposition'] == 'attachment; filename="options-baskets.csv"'
        assert response.headers['x-options-as-of'] == '2026-10-09T00:00:00Z'
        assert response.headers['x-options-row-count'] == '0' and response.headers['x-options-projection-revision'] == '8'
        assert client.get("/options-api/v1/imports/packet/cloud-reference",headers={**headers,
            "x-ati-cloud-authorization":"Bearer forged",'x-ati-local-instance-id':'forged',
            'x-ati-local-cloud-user-id':'forged','x-ati-local-cloud-tenant-id':'forged'}).status_code == 200
        state["runtime_lease"]["entitlements"]["local_trading.enabled"] = False
        manager.save_state(state)
        # Current Local availability is independent of an old Cloud lease.
        assert client.post("/options-api/v1/imports",headers={**headers,"Idempotency-Key":"same-command"},
            content=b'{"context":null,"envelope":{}}').status_code == 202
        assert len(seen) == 6
        assert app.state.options_proxy_client is pooled and not pooled.is_closed
        assert seen[2].extensions["timeout"]["read"] is None
        assert seen[0].extensions["timeout"]["read"] == 30
        state['runtime_lease']['entitlements']['local_trading.enabled']=True
        manager.save_state(state)
        # A native estimate includes sequential 30s service reads. The Gateway
        # must not cancel it at the first inner deadline or call it downtime.
        for path in ('baskets/b/workspace/estimate', 'baskets/b/proposals',
                     'baskets/b/plans/preview', 'imports/packet/accept'):
            response=client.post('/options-api/v1/'+path,
                headers={**headers,'Idempotency-Key':'same-command'},
                content=b'{"context":null,"envelope":{}}')
            assert response.status_code == 202
            assert seen[-1].extensions['timeout']['read'] == 90
        assert client.get('/options-api/v1/baskets/b/preflight',headers=headers).status_code == 200
        assert seen[-1].extensions['timeout']['read'] == 90
        def timeout(request):
            raise httpx.ReadTimeout('native operation exceeded its budget',request=request)
        timed_client = httpx.AsyncClient(transport=httpx.MockTransport(timeout))
        app.state.options_proxy_client = timed_client
        response=client.get('/options-api/v1/baskets',headers=headers)
        assert response.status_code == 504
        assert response.json()['detail']['code'] == 'OPTIONS_REQUEST_TIMEOUT'
        client.portal.call(timed_client.aclose)
        app.state.options_proxy_client = pooled
    assert pooled.is_closed and app.state.options_proxy_client is None


def test_chain_strategy_advice_has_time_for_market_data_and_ai(monkeypatch):
    app, seen = FastAPI(lifespan=options_proxy_lifespan), []
    manager=make_license_manager('chain-advice')
    authorize_products(manager,monkeypatch)
    app.state.license_manager=manager
    app.state.options_service_resolver = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://options')),
    )

    def upstream(request):
        seen.append(request)
        return httpx.Response(200, json={'execution_authority': False})

    app.state.options_service_transport = httpx.MockTransport(upstream)
    now = datetime.now(timezone.utc)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        'member', (), now, now + timedelta(hours=1),
    )
    app.include_router(router)
    with TestClient(app) as client:
        headers = {'Authorization': 'Bearer original-local-user'}
        response = client.post('/options-api/v1/research/advice', headers=headers, json={'provider': 'AI'})
        assert response.status_code == 200 and response.json()['execution_authority'] is False
        assert seen[-1].extensions['timeout']['read'] == 150
        for path in ('research/prices', 'workbench/prices', 'workbench/copilot'):
            assert client.post('/options-api/v1/'+path,headers=headers,json={}).status_code == 200
            assert seen[-1].extensions['timeout']['read'] == 150
        for path in ('workbench/scan', 'direct/preview', 'research/valuation', 'research/theoretical'):
            assert client.post('/options-api/v1/'+path,headers=headers,json={}).status_code == 200
            assert seen[-1].extensions['timeout']['read'] == 90
        for path in ('workbench/trades/order', 'direct/order-list/direct/order'):
            assert client.get('/options-api/v1/'+path,headers=headers).status_code == 200
            assert seen[-1].extensions['timeout']['read'] == 90
        assert client.get('/options-api/v1/baskets', headers=headers).status_code == 200
        assert seen[-1].extensions['timeout']['read'] == 30


def test_broken_options_body_keeps_stream_replay_and_returns_503_for_incomplete_json(monkeypatch):
    app = FastAPI(lifespan=options_proxy_lifespan)
    monkeypatch.setattr('src.server.routes.options.require_runtime_entitlement', lambda *args, **kwargs: None)
    app.state.license_manager = make_license_manager('options-broken-body')
    authorize_products(app.state.license_manager, monkeypatch)
    app.state.options_service_resolver = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://options')),
    )
    now = datetime.now(timezone.utc)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser('member', (), now, now + timedelta(hours=1))
    app.include_router(router)
    closed = []

    class BrokenBody(httpx.AsyncByteStream):
        def __init__(self, content):
            self.content = content

        async def __aiter__(self):
            yield self.content
            raise httpx.RemoteProtocolError('incomplete chunked read')

        async def aclose(self):
            closed.append(self.content)

    event = b'id: 8\ndata: {}\n\n'
    partial_json = b'{"partial":'

    def native(request):
        if request.url.path.endswith('/events'):
            assert request.headers['last-event-id'] == '7'
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, stream=BrokenBody(event))
        return httpx.Response(200, headers={'Content-Type': 'application/json'}, stream=BrokenBody(partial_json))

    app.state.options_service_transport = httpx.MockTransport(native)
    with TestClient(app) as client:
        events = client.get('/options-api/v1/direct/order-list/events',
                            headers={'Accept': 'text/event-stream', 'Last-Event-ID': '7'})
        assert events.status_code == 200 and events.content == event
        snapshot = client.get('/options-api/v1/workbench/navigation')
        assert snapshot.status_code == 503
        assert snapshot.json()['detail']['code'] == 'OPTIONS_UNAVAILABLE'
    assert closed == [event, partial_json]


def test_local_mcp_classifies_native_reads_and_writes_without_trusting_client_flags(monkeypatch):
    monkeypatch.setattr('src.server.routes.options.cloud_context_headers_from_request', lambda request: {
        'x-ati-cloud-session-token':'verified-bound-session'})
    monkeypatch.setattr('src.server.routes.options.cloud_gateway_url_from_request', lambda request: 'http://bound-gateway')
    app, seen = FastAPI(lifespan=options_proxy_lifespan), []
    admissions=[]
    monkeypatch.setattr('src.server.routes.options.require_runtime_entitlement',lambda request, entitlement, **kwargs: admissions.append(entitlement))
    manager = make_license_manager('options-mcp-gateway')
    state = manager.load_state()
    state.update(license_state='active',activation_required=False,runtime_lease=dict(
        cloud_lease_id='fixture',user_id='member',tenant_id='tenant',
        entitlements={'local_trading.enabled':False,'local_trading.monitoring.enabled':True},
        expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),
        offline_hard_deadline_at=(datetime.now(timezone.utc)+timedelta(hours=2)).isoformat()))
    manager.save_state(state)
    app.state.license_manager = manager
    app.state.options_service_resolver = SimpleNamespace(resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://options')))
    def upstream(request):
        seen.append(request)
        assert request.headers['x-ati-cloud-session-token'] == 'verified-bound-session'
        assert request.headers['x-ati-cloud-gateway-url'] == 'http://bound-gateway'
        assert request.headers['x-ati-local-instance-id'] == state['install_id']
        assert request.headers['x-ati-local-cloud-user-id'] == 'member'
        return httpx.Response(200,json={'jsonrpc':'2.0','id':1,'result':{}})
    app.state.options_service_transport = httpx.MockTransport(upstream)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser('member',(),datetime.now(timezone.utc),datetime.now(timezone.utc)+timedelta(hours=1))
    app.include_router(router)
    with TestClient(app) as client:
        for method,params in [('tools/list',{}),('tools/call',{'name':'local_options_preflight','arguments':{'basket_id':'b'}})]:
            response=client.post('/options-api/v1/mcp',headers={'Authorization':'Bearer member',
                'x-ati-cloud-session-token':'forged'},json={'jsonrpc':'2.0','id':1,'method':method,'params':params})
            assert response.status_code == 200
            assert seen[-1].extensions['timeout']['read'] == 150
            assert admissions[-1]=='local_trading.monitoring.enabled'
        for name in ('local_options_start','local_options_update_limits','unknown_tool'):
            response=client.post('/options-api/v1/mcp',json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                'params':{'name':name,'readOnly':True,'arguments':{}}})
            assert response.status_code == 200
            assert admissions[-1]=='local_trading.enabled'
        assert len(seen) == 5


def test_browser_option_read_stream_is_bounded_by_the_validated_login(monkeypatch):
    from ati_shared_sdk.common.http_security import verify_token

    app = FastAPI(lifespan=options_proxy_lifespan)
    monkeypatch.setattr('src.server.routes.options.require_runtime_entitlement', lambda *args, **kwargs: None)
    app.state.settings = SimpleNamespace(jwt_secret='synthetic-gateway-secret')
    app.state.options_service_resolver = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(base_url='http://options')))
    now = datetime.now(timezone.utc)
    expiries = []

    async def authenticated(request, call_next):
        request.state.browser_access_claims = {'exp': int(now.timestamp()) + (120 if 'short' in request.query_params else 600)}
        return await call_next(request)

    def upstream(request):
        token = request.headers['authorization'].split(' ',1)[1]
        claims = verify_token(token, app.state.settings.jwt_secret)
        expiries.append((claims['exp'], claims['iat']))
        return httpx.Response(200, content=b': keepalive\n\n', headers={'Content-Type':'text/event-stream'})

    app.middleware('http')(authenticated)
    app.state.options_service_transport = httpx.MockTransport(upstream)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser('member', (), now, now+timedelta(minutes=10))
    app.include_router(router)
    with TestClient(app) as client:
        path = '/options-api/v1/direct/order-list/events'
        assert client.get(path, headers={'Accept':'text/event-stream'}).status_code == 200
        assert 299 <= expiries[-1][0]-expiries[-1][1] <= 300
        assert client.get(path+'?short=true', headers={'Accept':'text/event-stream'}).status_code == 200
        assert expiries[-1][0] <= int(now.timestamp())+120
        assert client.get('/options-api/v1/direct/order-list').status_code == 200
        assert 59 <= expiries[-1][0]-expiries[-1][1] <= 60
