import asyncio
import time
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from src.server.orders_stream import OrdersSnapshotBroadcaster
from src.orders.order_list_contract import OrderListSubtotal


def setup():
    async def read(params):
        row = {'id': f"{params.get('scope', 'all')}-{params['page']}", 'pnl': 0,
               'pnl_source': 'canonical_ledger', 'pnl_quality': 'AVAILABLE', 'commission': 0}
        return N(items=[N(model_dump=lambda **kwargs: row)], total=120,
                 page=params['page'], page_size=params['page_size'], has_next=True)
    client = N(list_orders=AsyncMock(side_effect=read))
    hub = N(has_subscribers=lambda topic: True, broadcast=AsyncMock(), send_direct=AsyncMock(),
            add_disconnect_listener=lambda callback: None)
    broadcaster = OrdersSnapshotBroadcaster(object(), hub, client, min_refresh_interval=0)
    return broadcaster, client, hub


@pytest.mark.asyncio
async def test_selected_page_filters_and_zero_ledger_are_pushed_on_source_change():
    broadcaster, client, hub = setup()
    broadcaster.set_client_query('one', {'scope': 'active', 'symbol': 'MNQ',
        'strategy': 'spec-deployment:6', 'page': 2, 'page_size': 40, 'query_id': 'selected'})
    await broadcaster.publish_snapshot_to_client('one')
    query = client.list_orders.call_args.args[0]
    assert query['scope'] == 'active' and query['page'] == 2 and query['page_size'] == 40
    assert query['symbol'] == 'MNQ' and query['strategy'] == 'spec-deployment:6'
    target, event = hub.send_direct.call_args.args
    assert target == 'one' and event['payload']['orders'][0]['id'] == 'active-2'
    assert event['payload']['orders'][0]['commission'] == 0
    assert event['payload']['metadata']['client_query'] == 'selected'
    await broadcaster._publish_snapshot({})
    assert hub.send_direct.await_count == 2


@pytest.mark.asyncio
async def test_quiet_page_does_not_query_or_refresh_itself():
    broadcaster, client, hub = setup()
    broadcaster.set_client_query('one', {'query_id': 'page'})
    task = asyncio.create_task(broadcaster._refresh_loop())
    await asyncio.sleep(0.02)
    client.list_orders.assert_not_awaited()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_orders_rebinding_recovers_failed_snapshot_without_a_new_order_event():
    broadcaster, client, hub = setup()
    _, recovered, _ = setup()
    client.list_orders.side_effect = ConnectionError('Orders is starting')
    broadcaster.set_client_query('one', {'scope': 'active', 'page': 2, 'query_id': 'selected'})
    with pytest.raises(ConnectionError):
        await broadcaster.publish_snapshot_to_client('one')
    hub.send_direct.assert_not_awaited()

    await broadcaster.rebind_orders_client(recovered)
    assert broadcaster._refresh_trigger.is_set()
    await broadcaster._publish_snapshot({})

    assert recovered.list_orders.await_count == 2
    _, event = hub.send_direct.call_args.args
    assert event['payload']['orders'][0]['id'] == 'active-2'
    assert event['payload']['metadata']['client_query'] == 'selected'


@pytest.mark.asyncio
async def test_order_event_received_during_backoff_is_not_discarded():
    broadcaster, client, hub = setup()
    broadcaster._suppress_until = time.monotonic() + 0.02

    await broadcaster._publish_snapshot({})

    client.list_orders.assert_awaited_once()
    hub.broadcast.assert_awaited_once()


@pytest.mark.asyncio
async def test_equivalent_client_queries_share_one_read_per_source_event_and_disconnect_cleans_up():
    broadcaster, client, hub = setup()
    for name in ('one', 'two'):
        broadcaster.set_client_query(name, {'scope': 'active', 'query_id': name})
    await broadcaster._publish_snapshot({})
    assert client.list_orders.await_count == 2  # default legacy page plus one selected query
    assert hub.send_direct.await_count == 2
    broadcaster.remove_client_query('one')
    hub.send_direct.reset_mock()
    await broadcaster._publish_snapshot({})
    assert hub.send_direct.call_args.args[0] == 'two'
    assert hub.send_direct.await_count == 1


@pytest.mark.asyncio
async def test_inflight_old_query_is_discarded_after_page_changes():
    broadcaster, client, hub = setup()
    started, finish = asyncio.Event(), asyncio.Event()
    async def read(params):
        started.set()
        await finish.wait()
        return N(items=[], total=0, page=1, page_size=50, has_next=False)
    client.list_orders.side_effect = read
    broadcaster.set_client_query('one', {'scope': 'active', 'query_id': 'old'})
    task = asyncio.create_task(broadcaster.publish_snapshot_to_client('one'))
    await started.wait()
    broadcaster.set_client_query('one', {'scope': 'pnl', 'query_id': 'new'})
    finish.set()
    await task
    hub.send_direct.assert_not_awaited()


@pytest.mark.parametrize('query', [{'page_size': 501}, {'page': 0}, {'scope': 'invalid'},
    {'account': 'not-a-business-parameter'}, {'status': ['NotAStatus']}])
def test_query_contract_rejects_unsupported_fields_and_invalid_filters(query):
    broadcaster, _, _ = setup()
    with pytest.raises(ValidationError):
        broadcaster.set_client_query('one', query)
    assert 'one' not in broadcaster._client_queries


@pytest.mark.asyncio
async def test_current_strategy_query_keeps_exact_deployment_scope_on_push():
    broadcaster, client, hub = setup()
    broadcaster.set_client_query('strategy', {'deployment_id': 25, 'status': ['Submitted'], 'query_id': 'strategy-25'})
    await broadcaster._publish_snapshot({})
    assert any(call.args[0].get('deployment_id') == 25 for call in client.list_orders.await_args_list)
    event = hub.send_direct.call_args.args[1]
    assert event['payload']['metadata']['client_query'] == 'strategy-25'


@pytest.mark.asyncio
async def test_sorted_query_stream_keeps_sort_and_subtotal():
    broadcaster, client, hub = setup()
    fixture_read = client.list_orders.side_effect

    async def read(params):
        result = await fixture_read(params)
        result.subtotal = OrderListSubtotal(pnl=0, commission=-6.10)
        return result

    client.list_orders.side_effect = read
    broadcaster.set_client_query('history', {'sort_by': 'pnl', 'sort_direction': 'asc', 'query_id': 'pnl-asc'})
    await broadcaster.publish_snapshot_to_client('history')
    params = client.list_orders.call_args.args[0]
    assert (params['sort_by'], params['sort_direction']) == ('pnl', 'asc')
    assert hub.send_direct.call_args.args[1]['payload']['subtotal'] == {'pnl': 0, 'commission': -6.10}
