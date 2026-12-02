import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.server.watchlist_stream import WatchlistStream, TOPIC, stream_for_app

@pytest.mark.asyncio
async def test_mutation_complete_snapshot_scoped_and_delete_empty():
    stream = WatchlistStream()
    hub = SimpleNamespace(broadcast_to_user=AsyncMock())
    for groups in [[{'id': 1, 'items': []}], []]:
        result = await stream.execute(AsyncMock(return_value={'groups': groups}),
                                      username='alice', hub=hub, publish=True)
        assert result['groups'] == groups
        hub.broadcast_to_user.assert_awaited_with(TOPIC, result, username='alice')
    assert result['watchlistVersion']['sequence'] == 2

@pytest.mark.asyncio
async def test_failed_crud_no_publish_or_version():
    stream = WatchlistStream()
    hub = SimpleNamespace(broadcast_to_user=AsyncMock())
    with pytest.raises(RuntimeError):
        await stream.execute(AsyncMock(side_effect=RuntimeError('write failed')),
                             username='alice', hub=hub, publish=True)
    hub.broadcast_to_user.assert_not_awaited()
    assert stream.sequence == 0

@pytest.mark.asyncio
async def test_missing_identity_denied_before_source_read():
    stream = WatchlistStream()
    read = AsyncMock(return_value={'groups': []})
    with pytest.raises(ValueError):
        await stream.execute(read, username='')
    read.assert_not_awaited()

@pytest.mark.asyncio
async def test_reconnect_reads_fresh_full_snapshot_and_gap_safe():
    stream = WatchlistStream()
    first = await stream.execute(AsyncMock(return_value={'groups': []}), username='alice')
    await stream.execute(AsyncMock(return_value={'groups': [{'id': 1}]}), username='alice', publish=True)
    final = await stream.execute(AsyncMock(return_value={'groups': [{'id': 2}]}), username='alice')
    assert final['groups'] == [{'id': 2}]
    assert final['watchlistVersion']['sequence'] == first['watchlistVersion']['sequence'] + 2
    assert final['watchlistVersion']['epoch'] == first['watchlistVersion']['epoch']

@pytest.mark.asyncio
async def test_socket_failure_does_not_fail_committed_http():
    stream = WatchlistStream()
    hub = SimpleNamespace(broadcast_to_user=AsyncMock(side_effect=RuntimeError('gone')))
    assert (await stream.execute(AsyncMock(return_value={'groups': []}), username='alice', hub=hub, publish=True))['groups'] == []

@pytest.mark.asyncio
async def test_reads_and_mutations_are_serialized():
    stream = WatchlistStream()
    entered = asyncio.Event()
    release = asyncio.Event()
    async def write():
        entered.set()
        await release.wait()
        return {'groups': [{'id': 1}]}
    task = asyncio.create_task(stream.execute(write, username='alice'))
    await entered.wait()
    read = AsyncMock(return_value={'groups': [{'id': 1}]})
    read_task = asyncio.create_task(stream.execute(read, username='alice'))
    await asyncio.sleep(0)
    read.assert_not_awaited()
    release.set()
    a,b = await asyncio.gather(task, read_task)
    assert a['watchlistVersion']['sequence'] < b['watchlistVersion']['sequence']

def test_app_lifetime_epoch():
    app=SimpleNamespace(state=SimpleNamespace())
    assert stream_for_app(app) is stream_for_app(app)
    assert WatchlistStream().epoch != WatchlistStream().epoch

@pytest.mark.asyncio
async def test_actual_hub_two_tabs_never_other_user(monkeypatch):
    import src.server.websocket as transport
    monkeypatch.setattr(transport, 'guard_browser_websocket', AsyncMock(return_value=True))
    hub = transport.WebSocketHub(allowed_topics=[TOPIC])
    sockets = {}
    for client, username in [('tab1', 'alice'), ('tab2', 'alice'), ('other', 'bob'), ('anonymous', '')]:
        socket = SimpleNamespace(send_json=AsyncMock())
        sockets[client] = socket
        await hub.register_client(client, socket, user={'username': username})
        await hub.subscribe(client, [TOPIC])
    await WatchlistStream().execute(AsyncMock(return_value={'groups': []}), username='alice', hub=hub, publish=True)
    sockets['tab1'].send_json.assert_awaited_once()
    sockets['tab2'].send_json.assert_awaited_once()
    sockets['other'].send_json.assert_not_awaited()
    sockets['anonymous'].send_json.assert_not_awaited()

@pytest.mark.asyncio
async def test_actual_crud_route_success_and_failure(monkeypatch):
    import src.server.routes.account as route
    from fastapi import HTTPException
    from ati_shared_sdk.common.account_api import AccountServiceUnavailable
    hub = SimpleNamespace(broadcast_to_user=AsyncMock())
    app = SimpleNamespace(state=SimpleNamespace(websocket_hub=hub))
    request = SimpleNamespace(app=app)
    client = SimpleNamespace(request_watchlist=AsyncMock(return_value={'groups': []}))
    monkeypatch.setattr(route, '_get_account_client', AsyncMock(return_value=(client, None)))
    user = SimpleNamespace(username='alice')
    result = await route.delete_account_watchlist_group(123, request, user)
    client.request_watchlist.assert_awaited_with('DELETE', '/account/watchlist/groups/123', body=None)
    hub.broadcast_to_user.assert_awaited_once_with(TOPIC, result, username='alice')
    client.request_watchlist.side_effect=AccountServiceUnavailable('offline')
    with pytest.raises(HTTPException) as error:
        await route.delete_account_watchlist_group(123, request, user)
    assert error.value.status_code == 503
    assert hub.broadcast_to_user.await_count == 1


@pytest.mark.asyncio
async def test_move_returns_only_receipt_before_snapshot_and_socket_delivery(monkeypatch):
    from fastapi import FastAPI
    import src.server.routes.account as route
    import src.account.routes.account as account_route

    repository = SimpleNamespace(move_item=AsyncMock())
    account = FastAPI()
    account.state.watchlist_repository = repository
    account.include_router(account_route.router)
    account_request = SimpleNamespace(app=account)
    snapshot_started = asyncio.Event()
    unblock_snapshot = asyncio.Event()
    rows = [{'id': 42, 'items': []}]

    async def downstream(method, path, *, body=None):
        if method == 'POST':
            return await account_route.move_account_watchlist_item(
                account_route.WatchlistMoveRequest(**body), account_request,
            )
        snapshot_started.set()
        await unblock_snapshot.wait()
        return {'groups': rows}

    hub = SimpleNamespace(broadcast_to_user=AsyncMock())
    gateway = FastAPI()
    gateway.state.websocket_hub = hub
    gateway.include_router(route.router)
    gateway.dependency_overrides[route.get_current_user] = lambda: SimpleNamespace(username='alice')
    client = SimpleNamespace(request_watchlist=AsyncMock(side_effect=downstream))
    monkeypatch.setattr(route, '_get_account_client', AsyncMock(return_value=(client, None)))
    body = json.dumps({'item_id': 7, 'target_group_id': 42, 'target_index': 3}).encode()
    messages = []

    async def receive():
        return {'type': 'http.request', 'body': body}

    async def send(message):
        messages.append(message)

    request = asyncio.create_task(gateway({
        'type': 'http', 'method': 'POST', 'path': '/account/watchlist/items/move',
        'query_string': b'', 'headers': [(b'content-type', b'application/json')],
    }, receive, send))
    try:
        await asyncio.wait_for(snapshot_started.wait(), 1)
        assert messages[0]['status'] == 200
        assert json.loads(messages[1]['body']) == {'success': True}
        repository.move_item.assert_awaited_once_with(item_id=7, target_group_id=42, target_index=3)
        hub.broadcast_to_user.assert_not_awaited()
    finally:
        unblock_snapshot.set()
        await request
    topic, payload = hub.broadcast_to_user.call_args.args
    assert topic == TOPIC and payload['groups'] == rows
    assert hub.broadcast_to_user.call_args.kwargs == {'username': 'alice'}


@pytest.mark.asyncio
async def test_subscribe_snapshot_reads_authoritative_data_after_missed_frame(monkeypatch):
    import src.server.routes.account as route
    from src.server.watchlist_stream import push_watchlist_snapshot
    hub=SimpleNamespace(send_direct=AsyncMock(), broadcast_to_user=AsyncMock())
    app=SimpleNamespace(state=SimpleNamespace(websocket_hub=hub))
    client=SimpleNamespace(request_watchlist=AsyncMock(return_value={'groups': [{'id': 42, 'items': []}]}))
    monkeypatch.setattr(route, '_get_account_client', AsyncMock(return_value=(client, None)))
    await push_watchlist_snapshot(app, hub, 'alice-tab', username='alice')
    client.request_watchlist.assert_awaited_with('GET', '/account/watchlist', body=None)
    first=hub.send_direct.call_args.args[1]['payload']
    client.request_watchlist.return_value={'groups': []}
    await push_watchlist_snapshot(app, hub, 'alice-tab', username='alice')
    final=hub.send_direct.call_args.args[1]['payload']
    assert final['groups'] == []
    assert final['watchlistVersion']['sequence'] > first['watchlistVersion']['sequence']
    hub.broadcast_to_user.assert_not_awaited()

@pytest.mark.asyncio
async def test_subscribe_failure_is_error_not_fake_empty_snapshot(monkeypatch):
    import src.server.routes.account as route
    from src.server.watchlist_stream import push_watchlist_snapshot
    monkeypatch.setattr(route, '_get_account_client', AsyncMock(return_value=(None,'unavailable')))
    hub=SimpleNamespace(send_direct=AsyncMock())
    await push_watchlist_snapshot(SimpleNamespace(state=SimpleNamespace()), hub, 'a', username='alice')
    assert hub.send_direct.call_args.args[1]['type'] == 'error'
    assert 'payload' not in hub.send_direct.call_args.args[1]
