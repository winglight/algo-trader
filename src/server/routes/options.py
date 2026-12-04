"""Local options namespace through the existing authenticated Gateway."""

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse,JSONResponse,Response

from ati_shared_sdk.common.http_security import create_access_token, get_current_user
from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from src.server.license import get_license_manager, require_runtime_entitlement
from src.server.local_mcp_policy import AUTOMATION_PATH
from .cloud_gateway import cloud_context_headers_from_request, cloud_gateway_url_from_request

LOGGER = logging.getLogger(__name__)
LAB_RECOMMENDATION = "research/trading-prompt/recommend"

def _log_options_transport_failure(error, method, path):
    # Never log exception text, URL, query, body, headers, or arbitrary class names.
    # Error messages may contain credentials; command outcomes remain unknown.
    category = next((name for cls, name in (
        (TimeoutError, "deadline_exceeded"),
        (httpx.ConnectTimeout, "connect_timeout"),
        (httpx.ReadTimeout, "read_timeout"),
        (httpx.WriteTimeout, "write_timeout"),
        (httpx.PoolTimeout, "pool_timeout"),
        (httpx.ConnectError, "connect_error"),
        (httpx.ReadError, "read_error"),
        (httpx.WriteError, "write_error"),
        (httpx.RemoteProtocolError, "remote_protocol_error"),
        (httpx.LocalProtocolError, "local_protocol_error"),
    ) if isinstance(error, cls)), "http_error")
    operation = path if path in {
        "research/fixed-quotes", "direct/order-list/events", "research/history",
        "research/advice", "research/prices", "workbench/prices", "workbench/navigation", "direct/order-events",
        LAB_RECOMMENDATION,
    } else "other"
    safe_method = method if method in {"GET", "POST", "DELETE"} else "other"
    LOGGER.warning("Options gateway upstream transport failed category=%s method=%s operation=%s",
                   category, safe_method, operation)


def _options_transport_failure(error, method, path):
    _log_options_transport_failure(error, method, path)
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return HTTPException(504, detail={"code": "OPTIONS_REQUEST_TIMEOUT", "message": "期权请求超时，请查询当前操作状态后重试"})
    return HTTPException(503, detail={"code": "OPTIONS_UNAVAILABLE", "message": "期权服务暂不可用"})


@asynccontextmanager
async def options_proxy_lifespan(app):
    try:
        yield
    finally:
        client = getattr(app.state, "options_proxy_client", None)
        if client is not None:
            await client.aclose()
            app.state.options_proxy_client = None


router = APIRouter(tags=["options"])


def options_enabled():
    return os.environ.get('ATI_OPTIONS_ENABLED', 'true').strip().lower() == 'true'


@router.api_route("/options-api/v1/{path:path}", methods=["GET", "POST", "DELETE"])
async def proxy_options(path: str, request: Request, user=Depends(get_current_user)):
    if not options_enabled():
        raise HTTPException(410, detail={'code': 'OPTIONS_DISABLED', 'message': 'Options are disabled in this deployment.'})
    from ati_shared_sdk.common.options.product_policy import requires_product
    if path!='mcp':
        payload=None
        if request.method=='POST' and path.endswith(('/controls','/intents')):
            try:
                payload=await request.json()
            except ValueError:
                pass
        if requires_product(request.method,'/options-api/v1/'+path,payload):
            from src.server.optional_products import require_product
            await require_product(request,'options')
    started = time.perf_counter()
    read_only = request.method == 'GET'
    if path == 'mcp':
        from ati_shared_sdk.common.options.local_mcp import mcp_write_required
        if len(await request.body()) > 1024 * 1024:
            raise HTTPException(413, 'Request exceeds 1 MiB')
        try:
            read_only = not mcp_write_required(await request.json()) if request.method == 'POST' else True
        except ValueError:
            read_only = False
    elif request.method == 'DELETE':
        raise HTTPException(405, 'Method not allowed')
    require_runtime_entitlement(request, "local_trading.monitoring.enabled" if read_only
        else "local_trading.enabled", label="期权交易")
    if any(part in {".", ".."} for part in path.split("/")):
        raise HTTPException(404, "Not found")
    resolver = getattr(request.app.state, "options_service_resolver", None)
    if resolver is None:
        discovery = getattr(request.app.state, "service_discovery", None)
        if discovery is None:
            LOGGER.warning('Options proxy has no service discovery binding')
            raise HTTPException(503, detail={"code": "OPTIONS_UNAVAILABLE", "message": "期权服务尚未注册"})
        resolver = ServiceConfigResolver("options", discovery=discovery)
        request.app.state.options_service_resolver = resolver
    base = (await resolver.resolve()).base_url
    if not base:
        LOGGER.warning('Options endpoint absent from discovery (registry=%s, discovery=%s)',
            getattr(getattr(resolver, '_discovery', None), '_registry_key', None),
            type(getattr(resolver, '_discovery', None)).__name__)
        raise HTTPException(503, detail={"code": "OPTIONS_UNAVAILABLE", "message": "期权服务尚未注册"})
    headers = {key: value for key, value in request.headers.items() if key.lower() in
        {"authorization", "accept", "content-type", "idempotency-key", "last-event-id", "x-request-id"}}
    if "authorization" not in headers and request.cookies.get("access_token"):
        headers["authorization"] = "Bearer " + request.cookies["access_token"]
    delegated = getattr(request.state, 'local_mcp_oauth', None)
    if delegated is not None and request.url.path == AUTOMATION_PATH:
        headers['x-request-id'] = request.state.local_mcp_request_id
    browser_claims = getattr(request.state, "browser_access_claims", None)
    if delegated is not None:
        if path != 'mcp':
            raise HTTPException(401, 'MCP resource required')
        remaining = min(60, int(delegated['expires']) - int(time.time()))
        if remaining <= 0:
            raise HTTPException(401, 'Token expired')
        headers['authorization'] = 'Bearer ' + create_access_token(
            user.username, secret=request.app.state.settings.jwt_secret,
            expire_minutes=remaining / 60, roles=user.roles)
    if browser_claims:
        # Match the Strategy Spec proxy: the gateway validates the browser
        # session family before exchanging to the trusted service credential.
        # Whole-chain advice and the bounded AI call share one response stream.
        sse = "text/event-stream" in headers.get("accept", "").lower()
        streaming_read = sse and request.method == "GET"
        streaming_advice = sse and request.method == "POST" and path in {"research/advice", LAB_RECOMMENDATION}
        remaining = min(300 if streaming_read or streaming_advice else 60,
                        int(browser_claims["exp"]) - int(time.time()))
        if remaining <= 0:
            raise HTTPException(401, "Token expired")
        headers["authorization"] = "Bearer " + create_access_token(
            user.username, secret=request.app.state.settings.jwt_secret,
            expire_minutes=remaining / 60, roles=user.roles,
        )
    if path=='mcp' or path=='cloud-selections' or path.startswith('cloud-selections/') or (
            path.startswith('imports/') and path.endswith('/cloud-reference') and len(path.split('/')) == 3):
        # Reuse the SPEC Runtime bound-account forwarding contract. Browser
        # supplied private headers are excluded above and replaced here.
        if delegated is not None:
            # Identity and credentials are from the single revision checked by
            # OAuth admission. Never re-read a newly rebound owner here.
            capture = request.state.local_mcp_capture
            binding = capture['snapshot']
            context = capture['context']
            lease = binding.get('runtime_lease') or {}
            if context.get('enabled') and (
                    context.get('environment_id') != binding.get('environment_id')
                    or context.get('runtime_lease_id') != lease.get('cloud_lease_id')):
                raise HTTPException(403, 'Cloud binding changed')
            if context.get('enabled'):
                authorization = (context.get('headers') or {}).get('Authorization')
                if authorization:
                    headers['x-ati-cloud-authorization'] = authorization
                elif context.get('session_token'):
                    from ati_shared_sdk.common.license_state import default_cloud_session_cookie_name
                    headers['x-ati-cloud-session-token'] = context['session_token']
                    headers['x-ati-cloud-session-cookie-name'] = default_cloud_session_cookie_name()
            headers['x-ati-cloud-gateway-url'] = context['gateway_url']
        else:
            headers.update(cloud_context_headers_from_request(request))
            headers['x-ati-cloud-gateway-url']=cloud_gateway_url_from_request(request)
            binding = get_license_manager(request).load_state()
        lease = binding.get('runtime_lease') or {}
        for name, value in {'instance-id': binding.get('install_id'),
                'cloud-user-id': lease.get('user_id'), 'cloud-tenant-id': lease.get('tenant_id')}.items():
            if value:
                headers['x-ati-local-' + name] = str(value)
    content = await request.body()
    if len(content) > 1024 * 1024:
        raise HTTPException(413, "Request exceeds 1 MiB")
    # These commands perform several bounded native reads in sequence. Give
    # the service time to return its result instead of abandoning it halfway
    # through an Account/Market read. Quote freshness is checked by the owner.
    parts = path.split('/')
    native_command = request.method == 'POST' and (
        len(parts) == 3 and parts[0] == 'imports' and parts[2] == 'accept'
        or len(parts) >= 3 and parts[0] == 'baskets' and '/'.join(parts[2:]) in {
            'workspace/estimate', 'preferences', 'proposals', 'research-proposals',
            'server-research-proposals', 'plans/preview', 'plans/confirm'})
    native_preflight = request.method == 'GET' and len(parts) == 3 and parts[0] == 'baskets' and parts[2] == 'preflight'
    # Chain advice collects native market evidence before a bounded AI call.
    native_advice = request.method == 'POST' and path in {
        'research/advice', 'research/prices', 'workbench/copilot', 'workbench/prices'}
    native_preparation = request.method == 'POST' and path in {
        'workbench/scan', 'direct/preview', 'research/valuation', 'research/theoretical', LAB_RECOMMENDATION}
    native_trade_read = request.method == 'GET' and (
        len(parts) == 3 and parts[:2] == ['workbench', 'trades']
        or len(parts) == 4 and parts[:3] == ['direct', 'order-list', 'direct'])
    read_timeout = (150 if native_advice or path in {'mcp', 'performance/funnel/summarize'}
                    or path.endswith('/algorithm-recommendation')
                    else 90 if native_command or native_preflight or native_preparation or native_trade_read else 30)
    # Reuse connections and the TLS context. Creating a client on every request
    # blocks the event loop loading trust stores and discards HTTP keep-alive.
    # Identity and per-operation timeouts remain request-scoped, including SSE.
    client = getattr(request.app.state, "options_proxy_client", None)
    if client is None:
        client = httpx.AsyncClient(transport=getattr(request.app.state, "options_service_transport", None))
        request.app.state.options_proxy_client = client
    expects_events = "text/event-stream" in headers.get("accept", "").lower()
    timeout = httpx.Timeout(30, read=None if expects_events else read_timeout)
    forwarded = client.build_request(request.method, base.rstrip("/") + "/options-api/v1/" + path,
        params=request.query_params, headers=headers, content=content, timeout=timeout)
    # The pooled transport must never forward another request's upstream cookie.
    # Options identity is supplied explicitly in this request's Authorization.
    forwarded.headers.pop("cookie", None)
    upstream_started = time.perf_counter()
    try:
        async with asyncio.timeout(read_timeout if expects_events else None):
            upstream = await client.send(forwarded, stream=True)
    except (TimeoutError, httpx.HTTPError) as exc:
        raise _options_transport_failure(exc, request.method, path) from None
    if delegated is not None and path=='mcp' and request.method=='POST' and (await request.json()).get('method')=='tools/list' and upstream.status_code==200:
        from src.server.operation_registry import operations
        raw=bytearray()
        try:
            async for chunk in upstream.aiter_bytes():
                raw.extend(chunk)
                if len(raw)>4*1024*1024:
                    raise HTTPException(502,'Options catalog exceeds its bound')
            document=json.loads(raw)
            if isinstance(document.get('result',{}).get('tools'),list):
                approved = set(delegated.get('consentedOperationIds', ()))
                names = {name for name, contract in operations().items() if contract['id'] in approved}
                document['result']['tools'] = [item for item in document['result']['tools'] if item.get('name') in names]
            return JSONResponse(document,headers={'Cache-Control':'no-store'})
        except httpx.TransportError as exc:
            raise _options_transport_failure(exc, request.method, path) from None
        finally:
            await upstream.aclose()
    headers = {key: value for key, value in upstream.headers.items() if key.lower() in
        {"content-type", "content-disposition", "cache-control", "x-accel-buffering", "x-request-id",
         "x-options-as-of", "x-options-projection-revision", "x-options-row-count", "server-timing"}}
    timing = [headers.pop("server-timing", ""),
        f"options_upstream;dur={(time.perf_counter()-upstream_started)*1000:.1f}",
        f"options_gateway;dur={(time.perf_counter()-started)*1000:.1f}",
        f"license_read;dur={getattr(request.state, 'license_read_ms', 0):.1f}"]
    headers["Server-Timing"] = ", ".join(value for value in timing if value)
    if upstream.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
        try:
            # Confirm a finite response is complete before committing its status.
            async with asyncio.timeout(read_timeout if expects_events else None):
                body = await upstream.aread()
            return Response(body, status_code=upstream.status_code, headers=headers)
        except (TimeoutError, httpx.TransportError) as exc:
            raise _options_transport_failure(exc, request.method, path) from None
        finally:
            await upstream.aclose()

    async def response_body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        except httpx.TransportError as exc:
            _log_options_transport_failure(exc, request.method, path)
            # The peer already received the SSE headers. Let its reconnect
            # resume from the last complete frame, without replaying a request.
        finally:
            await upstream.aclose()

    return StreamingResponse(response_body(), status_code=upstream.status_code, headers=headers)


