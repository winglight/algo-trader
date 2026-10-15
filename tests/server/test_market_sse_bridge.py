import asyncio
from collections import Counter
from unittest.mock import AsyncMock
from types import SimpleNamespace as N

import pytest
import httpx
import json
from src.server.market_stream import MarketSubscriptionStreamManager,_StreamHandle
from src.server.market_data import MarketDataServiceError,MarketDataServiceClient
from tests.orders.test_options_journal_push import until


def manager(client):
    hub = N(broadcast=AsyncMock())
    actor = MarketSubscriptionStreamManager(hub,N(),client,poll_interval=.01)
    handle = _StreamHandle(subscription_id='SPY',symbol='SPY',timeframe=None,
        enable_dom=False,enable_ticker=False,enable_latest_price=True,enable_bars=False,
        topic_counts=Counter({'market.price.latest':1}))
    actor._handles['SPY'] = handle
    return actor,handle,hub


@pytest.mark.asyncio
async def test_gateway_forwards_sse_and_never_calls_periodic_snapshot_endpoints():
    queue = asyncio.Queue()
    opens = []
    async def stream(identity):
        opens.append(identity)
        while True:
            yield await queue.get()
    client = N(stream_subscription_snapshots=stream,fetch_latest_price=AsyncMock(side_effect=AssertionError('Polling forbidden')))
    actor,handle,hub = manager(client)
    task = actor._start_stream_task(handle)
    handle.task = task
    try:
        await until(lambda:len(opens)==1)
        await asyncio.sleep(.06)
        hub.broadcast.assert_not_awaited()
        queue.put_nowait(dict(status='active',snapshots={'market.price.latest':dict(price=500,timestamp='native-source')}))
        await until(lambda:hub.broadcast.await_count == 1)
        assert hub.broadcast.await_args.args[1]['timestamp'] == 'native-source'
        await asyncio.sleep(.04)
        assert len(opens)==1
        client.fetch_latest_price.assert_not_awaited()
        await actor.stop_streams(['SPY'])
        await asyncio.gather(task,return_exceptions=True)
        assert task.cancelled()
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_business_sse_failure_waits_for_actual_source_recovery():
    opens = []
    async def stream(identity):
        opens.append(identity)
        raise MarketDataServiceError('upstream not ready')
        yield {}
    actor,handle,_ = manager(N(stream_subscription_snapshots=stream))
    handle.task = actor._start_stream_task(handle)
    await handle.task
    await asyncio.sleep(.05)
    assert len(opens)==1
    await actor.resume_sources()
    await handle.task
    assert len(opens)==2
    await actor.close()


@pytest.mark.asyncio
async def test_http_stream_client_keeps_source_timestamp_and_has_no_idle_read_timeout():
    requests = []
    class Frames(httpx.AsyncByteStream):
        async def __aiter__(self):
            for packet in (dict(subscription_id='SPY',status='active',snapshots={
                'market.price.latest':dict(price=501,timestamp='original-native-time',delivery_kind='PUSH')}),
                dict(subscription_id='SPY',status='closed',snapshots={})):
                yield ('data: '+json.dumps(packet)+'\n\n').encode()
    async def handle(request):
        requests.append(request)
        return httpx.Response(200,stream=Frames())
    client = MarketDataServiceClient('http://own-market',transport=httpx.MockTransport(handle))
    try:
        packets = [packet async for packet in client.stream_subscription_snapshots('SPY')]
        assert packets[0]['snapshots']['market.price.latest']['timestamp'] == 'original-native-time'
        assert len(requests)==1 and requests[0].url.path == '/market/subscription/events'
        assert requests[0].extensions['timeout']['read'] is None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_second_client_gets_retained_price_during_quiet_market_without_http_fetch():
    async def stream(identity):
        await asyncio.Event().wait()
        yield {}
    actor,handle,hub = manager(N(stream_subscription_snapshots=stream))
    handle.last_latest_price = dict(price=500,timestamp='retained-native-time')
    handle.task = actor._start_stream_task(handle)
    record = N(subscription_id='SPY',symbol='SPY',timeframe=None,dom_stream_enabled=False,enable_dom=False,
        ticker_stream_enabled=False,enable_ticker=False,latest_price_stream_enabled=True,enable_latest_price=True,
        bar_stream_enabled=False,enable_bars=False)
    try:
        await actor.register_subscription('new-client',N(record=record,topics=['market.price.latest'],topic_map={},streams={}))
        hub.broadcast.assert_awaited_once()
        payload = hub.broadcast.await_args.args[1]
        assert payload['timestamp'] == 'retained-native-time' and payload['delivery_kind'] == 'CACHED'
    finally:
        await actor.close()
