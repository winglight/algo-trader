import asyncio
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
