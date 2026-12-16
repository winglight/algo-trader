"""Optional Copilot proxy on the existing authenticated backend origin."""
import logging
import os
from asyncio import sleep, timeout
from datetime import datetime,timezone
from time import perf_counter
from urllib.parse import quote
import httpx
from fastapi import APIRouter,Depends,HTTPException,Request
from fastapi.responses import Response,StreamingResponse
from starlette.requests import ClientDisconnect
from ati_shared_sdk.common.http_security import AuthenticatedUser,create_access_token,get_current_user
from ati_shared_sdk.common.discovery import ServiceDiscoveryError
from ati_shared_sdk.shared.service_config import ServiceConfigResolver

router=APIRouter(tags=['copilot'])
LOGGER = logging.getLogger(__name__)
_STREAM_RECOVERY_STATUSES = {502, 503, 504}
_STREAM_CONNECT_FAILURES = (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError)
_STREAM_STARTUP_RETRY_DELAY_SECONDS = 0.35


def enabled():
    return os.environ.get('ATI_COPILOT_ENABLED','false').strip().lower()=='true'


@router.api_route('/copilot/{path:path}',methods=['GET','POST'])
@router.api_route('/api/copilot/{path:path}',methods=['GET','POST'],include_in_schema=False)
async def proxy(path:str,request:Request,user=Depends(get_current_user)):
    if not isinstance(getattr(request.state,'user',None),AuthenticatedUser):
        raise HTTPException(401,'Local login required')
    if path=='status' and request.method=='GET':
        return dict(enabled=enabled())
    if not enabled():
        raise HTTPException(410,detail={'code':'COPILOT_DISABLED'})
    if any(part in {'.','..'} for part in path.split('/')):
        raise HTTPException(404,'Not found')
    measure_sessions = request.method == 'GET' and path == 'sessions'
    started = perf_counter()
    resolver=getattr(request.app.state,'copilot_service_resolver',None)
    if resolver is None:
        discovery=getattr(request.app.state,'service_discovery',None)
        if discovery is None:
            raise HTTPException(503,detail={'code':'COPILOT_UNAVAILABLE'})
        resolver=ServiceConfigResolver('copilot',discovery=discovery)
        request.app.state.copilot_service_resolver=resolver
    try:
        base=(await resolver.resolve()).base_url
    except (ServiceDiscoveryError, httpx.TransportError) as exc:
        LOGGER.warning("Copilot discovery unavailable (%s)", type(exc).__name__)
        raise HTTPException(503,detail={'code':'COPILOT_UNAVAILABLE'}) from None
    if not base:
        LOGGER.warning("Copilot discovery returned no endpoint")
        raise HTTPException(503,detail={'code':'COPILOT_UNAVAILABLE'})
    discovered = perf_counter()
    remaining=int((user.expires_at-datetime.now(timezone.utc)).total_seconds())
    # SSE already rechecks the owner and expiry every heartbeat. Preserve the
    # caller's expiry for this stream instead of forcing a disconnect each minute.
    streaming=request.method=='GET' and path.startswith('sessions/') and path.endswith('/events')
    if not streaming:
        remaining=min(60,remaining)
    if remaining<=0:
        raise HTTPException(401,'Token expired')
    headers={'Authorization':'Bearer '+create_access_token(user.username,secret=request.app.state.settings.jwt_secret,
                                                         expire_minutes=remaining/60,roles=user.roles)}
    for key in ('accept','content-type','last-event-id'):
        if value:=request.headers.get(key):
            headers[key]=value
    if request_id := getattr(request.state, "request_id", None):
        headers["X-Request-ID"] = str(request_id)
    content=bytearray()
    try:
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content)>512*1024:
                raise HTTPException(413,'Request exceeds 512 KiB')
    except ClientDisconnect:
        # Never forward a request whose body was interrupted by the caller.
        return Response(status_code=499,headers={'Cache-Control':'no-store'})
    # The native event stream sends a heartbeat every 15 seconds. Bound the
    # header wait and a stalled heartbeat so the browser can reconnect.
    async def open_upstream(base_url):
        client = httpx.AsyncClient(
            base_url=base_url, timeout=httpx.Timeout(30, read=30 if streaming else None),
            trust_env=False, transport=getattr(request.app.state, 'copilot_transport', None),
        )
        try:
            outbound = client.build_request(
                request.method, '/copilot/'+quote(path, safe='/'), params=request.query_params,
                content=bytes(content), headers=headers,
            )
            return client, await client.send(outbound, stream=True)
        except BaseException:
            await client.aclose()
            raise

    async def open_fresh_stream():
        fresh = (await resolver.resolve(force=True)).base_url
        if not fresh:
            raise ServiceDiscoveryError("No Copilot endpoint after refresh")
        return await open_upstream(fresh)

    async def reopen_stream():
        async with timeout(3):
            try:
                client, response = await open_fresh_stream()
            except (ServiceDiscoveryError, *_STREAM_CONNECT_FAILURES):
                # A registry refresh can still see an instance between stopping
                # and becoming ready. Allow one delayed attempt in the same budget.
                pass
            else:
                if response.status_code not in _STREAM_RECOVERY_STATUSES:
                    return client, response
                try:
                    await response.aclose()
                finally:
                    await client.aclose()
            await sleep(_STREAM_STARTUP_RETRY_DELAY_SECONDS)
            return await open_fresh_stream()

    sending = perf_counter()
    try:
        try:
            client, response = await open_upstream(base)
        except _STREAM_CONNECT_FAILURES as exc:
            if not streaming:
                raise
            LOGGER.warning("Retrying Copilot event stream after upstream %s", type(exc).__name__)
            client, response = await reopen_stream()
        else:
            if streaming and response.status_code in _STREAM_RECOVERY_STATUSES:
                LOGGER.warning("Retrying Copilot event stream after upstream HTTP %s", response.status_code)
                try:
                    await response.aclose()
                finally:
                    await client.aclose()
                client, response = await reopen_stream()
        received_headers = perf_counter()
    except (ServiceDiscoveryError, httpx.HTTPError, TimeoutError) as exc:
        LOGGER.warning("Copilot upstream request unavailable before headers (%s)", type(exc).__name__)
        raise HTTPException(503,detail={'code':'COPILOT_UNAVAILABLE'}) from None
    if response.status_code==200 and 'text/event-stream' in response.headers.get('content-type',''):
        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            except httpx.TransportError:
                LOGGER.warning('Copilot upstream event stream disconnected')
            finally:
                await response.aclose()
                await client.aclose()
        return StreamingResponse(stream(),media_type='text/event-stream',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
    try:
        body=await response.aread()
        timing = response.headers.get('server-timing')
        if measure_sessions:
            completed = perf_counter()
            stages = (
                ('copilot_discovery', discovered - started),
                ('copilot_upstream_headers', received_headers - sending),
                ('copilot_upstream_body', completed - received_headers),
                ('copilot_proxy_total', completed - started),
            )
            proxy_timing = ', '.join(f'{name};dur={seconds * 1000:.2f}' for name, seconds in stages)
            timing = f'{timing}, {proxy_timing}' if timing else proxy_timing
        headers = {'content-type': response.headers.get('content-type', 'application/json'),
                   'Cache-Control': 'no-store'}
        if timing:
            headers['Server-Timing'] = timing
        return Response(body, status_code=response.status_code, headers=headers)
    except httpx.TransportError:
        # A failed body read is an unavailable response, never a partially
        # successful command. Close it below and leave recovery to the caller.
        raise HTTPException(503,detail={'code':'COPILOT_UNAVAILABLE'}) from None
    finally:
        await response.aclose()
        await client.aclose()
