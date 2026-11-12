"""Stateless MCP tool-change hints driven by existing committed backend pushes.

No tool results are stored here. Reconnect always sends an invalidation hint so
clients perform one fresh tools/list. The grant is rechecked at every hint and
its original access-token deadline; disconnecting never cancels native work.
"""
import asyncio
import json
import time
from starlette.requests import Request
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

TOPICS=frozenset({'license.snapshot','services.status','ai.provider.changed','automation.catalog.changed'})


def supported(request):
    hub=getattr(request.app.state,'websocket_hub',None)
    return hub is not None and hasattr(hub,'add_broadcast_listener')


async def stream(request):
    grant=getattr(request.state,'local_mcp_oauth',None)
    if not grant:
        raise HTTPException(401,'Delegated OAuth required')
    if request.headers.get('MCP-Protocol-Version','2025-03-26')=='2024-11-05':
        raise HTTPException(405,'Legacy HTTP+SSE is not implemented',headers={'Allow':'POST'})
    if 'text/event-stream' not in request.headers.get('accept',''):
        raise HTTPException(406,'Accept text/event-stream is required')
    if not supported(request):
        raise HTTPException(405,'Notification transport is unavailable',headers={'Allow':'POST'})
    hub=request.app.state.websocket_hub
    token=request.headers.get('authorization','').split(' ',1)[-1]
    async def events():
        queue=asyncio.Queue(maxsize=1)
        def changed(topic,payload):
            if topic in TOPICS and queue.empty():
                queue.put_nowait(True)
        hub.add_broadcast_listener(changed)
        try:
            # Subscribe before the initial hint, covering transitions in flight.
            queue.put_nowait(True)
            while True:
                remaining=grant['expires']-time.time()
                if remaining<=0:
                    return
                try:
                    await asyncio.wait_for(queue.get(),min(15,remaining))
                except asyncio.TimeoutError:
                    yield ': keepalive\n\n'
                    continue
                # A request-scoped license capture must not outlive the request
                # admission. Every new push observes revocations and rebinding.
                fresh=Request({**request.scope,'state':{}})
                from .local_mcp_oauth import authenticate
                if await authenticate(fresh,token) is not None:
                    return
                message=dict(jsonrpc='2.0',method='notifications/tools/list_changed')
                yield 'event: message\ndata: '+json.dumps(message,separators=(',',':'))+'\n\n'
        finally:
            hub.remove_broadcast_listener(changed)
    return StreamingResponse(events(),media_type='text/event-stream',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
