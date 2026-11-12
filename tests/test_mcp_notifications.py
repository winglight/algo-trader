"""Real grant validation and existing push hub drive MCP notifications."""
import asyncio
import json
import pytest
from starlette.requests import Request
from src.server import mcp_notifications
from src.server.local_mcp_oauth import authenticate
from src.server.websocket import WebSocketHub
from tests.test_local_automation import app,client,hub,delegated
from tests.test_local_mcp_oauth import ORIGIN,OAUTH_PATH


def test_push_rechecks_grant_and_cleans_up_on_disconnect(client,hub):
    client_id,tokens=delegated(client)
    hub.state.websocket_hub=WebSocketHub()
    async def check():
        scope=dict(type='http',app=hub,state={},method='GET',path='/automation/mcp',scheme='https',server=('trading.example.test',443),query_string=b'',root_path='',headers=[(b'host',b'trading.example.test'),(b'accept',b'text/event-stream'),(b'authorization',('Bearer '+tokens['access_token']).encode())])
        request=Request(scope)
        assert await authenticate(request,tokens['access_token']) is None
        response=await mcp_notifications.stream(request)
        iterator=response.body_iterator
        first=await asyncio.wait_for(anext(iterator),2)
        assert json.loads(first.split('data: ',1)[1])=={'jsonrpc':'2.0','method':'notifications/tools/list_changed'}
        pending=asyncio.create_task(anext(iterator))
        await hub.state.websocket_hub.broadcast('services.status',{})
        assert 'notifications/tools/list_changed' in await asyncio.wait_for(pending,2)
        # Revocation is checked before the next pushed invalidation.
        revoked=await asyncio.to_thread(client.post,OAUTH_PATH+'/revoke',data={'token':tokens['access_token'],'client_id':client_id})
        assert revoked.status_code==200
        # The HTTP revocation and generator use separate test event loops;
        # emit the same committed hint in this iterator's loop.
        await hub.state.websocket_hub.broadcast('automation.catalog.changed',{})
        with pytest.raises(StopAsyncIteration):await asyncio.wait_for(anext(iterator),2)
        assert not hub.state.websocket_hub._broadcast_listeners
    asyncio.run(check())


def test_notification_capability_and_origin_validation(client,hub):
    hub.state.websocket_hub=WebSocketHub()
    _,tokens=delegated(client)
    headers={'Authorization':'Bearer '+tokens['access_token']}
    payload={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-03-26'}}
    response=client.post('/automation/mcp',json=payload,headers=headers)
    assert response.json()['result']['capabilities']['tools']['listChanged'] is True
    payload['params']['protocolVersion']='2024-11-05'
    assert client.post('/automation/mcp',json=payload,headers=headers).json()['result']['capabilities']['tools']['listChanged'] is False
    denied=client.post('/automation/mcp',json=payload,headers={**headers,'Origin':'https://untrusted.example'})
    assert denied.status_code==403
    assert client.get('/automation/mcp',headers={**headers,'Accept':'application/json'}).status_code==406
    assert client.delete('/automation/mcp',headers=headers).status_code==204
