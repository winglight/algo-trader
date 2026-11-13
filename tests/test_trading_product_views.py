"""Product boundaries must hold before pagination and on every browser update."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.account_api import AccountPositionsResponse
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from src.server.routes import account as account_routes
from src.server.trading_views import is_option_record, trading_event, trading_positions
from tests.orders.test_native_future_order_visibility import Repository, client


def test_order_product_filter_precedes_pagination_and_preserves_native_reads():
    repo = Repository()
    try:
        for name in ('asset_class', 'order_source'):
            repo.db.execute(f'ALTER TABLE orders ADD COLUMN {name} TEXT')
            repo.columns.add(name)
        # Stock and stock option share a symbol. Each independent discriminator
        # must exclude historical records even when the other fields are absent.
        for oid, sec_type, asset_class, source in (
            (701, ' opt ', None, None), (702, None, 'US_OPTION', None),
            (703, None, None, 'options'), (704, 'FOP', None, None),
        ):
            repo.db.execute("""INSERT INTO orders
                (id,symbol,sec_type,asset_class,order_source,status,created_at)
                VALUES (?,'QQQ',?,?,?,'PendingSubmit','2026-11-12 19:41:34')""",
                (oid, sec_type, asset_class, source))
        with client(repo) as api:
            for scope in ('all', 'active'):
                result = api.get('/orders', params={
                    'exclude_options': True, 'page_size': 1, 'scope': scope}).json()
                assert result['total'] == 2
                assert result['items'][0]['id'] == 536
                assert result['has_next'] is True
                result = api.get('/orders', params={
                    'exclude_options': True, 'symbol': 'QQQ'}).json()
                assert result['total'] == 0 and result['items'] == []
            assert api.get('/orders', params={'page_size': 1}).json()['total'] == 6
    finally:
        repo.db.close()


def test_position_projection_preserves_clocks_account_and_source_evidence():
    original = {'account': 'fixture', 'updated_at': '2026-11-12T19:41:34Z', 'count': 4,
                'positions': [{'symbol': 'QQQ', 'sec_type': 'STK'},
                              {'symbol': 'QQQ', 'sec_type': 'OPT'},
                              {'symbol': 'MNQ', 'sec_type': 'FOP'},
                              {'symbol': 'MNQ', 'sec_type': 'FUT'}]}
    projected = trading_positions(original)
    assert projected['positions'] == [original['positions'][0], original['positions'][3]]
    assert projected['count'] == 2 and original['count'] == 4
    assert projected['updated_at'] == original['updated_at']
    assert projected['account'] == original['account']
    event = {'type': 'event', 'event': 'positions.update', 'payload': original}
    assert trading_event(event)['payload'] == projected
    # An option-only snapshot must still clear an earlier position list.
    assert trading_positions({'positions': [original['positions'][1]], 'count': 1}) == {
        'positions': [], 'count': 0}


@pytest.mark.parametrize('payload', [
    {'sec_type': 'OPT'}, {'sec_type': 'fop'}, {'asset_class': 'US_OPTION'},
    {'order_source': 'options'}, {'adapter_metadata': {'extensions': {'options_v9': {}}}},
])
def test_option_order_events_cannot_repopulate_the_trading_list(payload):
    assert is_option_record(payload)
    for topic in ('orders.status', 'orders.fill'):
        assert trading_event({'event': topic, 'payload': payload}) is None
    stock = {'event': 'orders.fill', 'payload': {'symbol': 'QQQ', 'sec_type': 'STK'}}
    assert trading_event(stock) is stock


def test_positions_http_view_filters_without_modifying_native_account_snapshot(monkeypatch):
    now = datetime.now(timezone.utc)
    native = AccountPositionsResponse(account='fixture', updated_at=now, count=2, positions=[
        {'account': 'fixture', 'symbol': 'QQQ', 'sec_type': kind, 'position': 1, 'avg_cost': 1}
        for kind in ('STK', 'OPT')])
    account_client = SimpleNamespace(fetch_positions=AsyncMock(return_value=native))
    monkeypatch.setattr(account_routes, '_get_account_client', AsyncMock(return_value=(account_client, None)))
    app = FastAPI()
    app.include_router(account_routes.router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        username='fixture', roles=(), issued_at=now, expires_at=now + timedelta(minutes=5))
    with TestClient(app) as api:
        result = api.get('/account/positions')
    assert result.status_code == 200, result.text
    assert result.json()['count'] == 1
    assert result.json()['positions'][0]['sec_type'] == 'STK'
    assert native.count == 2 and len(native.positions) == 2


def test_initial_and_selected_order_pushes_enforce_product_scope():
    from tests.test_server_orders_query_stream import setup

    async def scenario():
        broadcaster, service, _ = setup()
        await broadcaster.publish_snapshot_to_client('initial')
        assert service.list_orders.call_args.args[0]['exclude_options'] is True
        broadcaster.set_client_query('selected', {'scope': 'active'})
        await broadcaster.publish_snapshot_to_client('selected')
        assert service.list_orders.call_args.args[0]['exclude_options'] is True

    asyncio.run(scenario())


def test_websocket_send_filters_positions_for_both_direct_and_broadcast_paths(monkeypatch):
    import src.server.websocket as websocket_module

    async def scenario():
        hub = websocket_module.WebSocketHub()
        socket = SimpleNamespace(send_json=AsyncMock())
        hub._clients['fixture'] = socket
        hub._subscriptions['positions.update'].add('fixture')
        monkeypatch.setattr(websocket_module, 'guard_browser_websocket', AsyncMock(return_value=True))
        payload = {'count': 2, 'positions': [{'sec_type': 'STK'}, {'sec_type': 'OPT'}]}
        await hub.send_direct('fixture', {'event': 'positions.update', 'payload': payload})
        await hub.broadcast('positions.update', payload)
        for call in socket.send_json.call_args_list:
            assert call.args[0]['payload'] == {'count': 1, 'positions': [{'sec_type': 'STK'}]}
        assert socket.send_json.await_count == 2
        await hub.send_direct('fixture', {'event': 'orders.fill', 'payload': {'order_source': 'options'}})
        assert socket.send_json.await_count == 2

    asyncio.run(scenario())
