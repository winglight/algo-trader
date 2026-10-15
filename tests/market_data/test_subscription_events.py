import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace as N

import pytest
from src.market_data.service import MarketDataService
from src.market_data.config import MarketDataServiceSettings
from src.market_data.subscription_events import subscription_frames,encoded_subscription_frames


@pytest.mark.asyncio
async def test_subscription_push_waits_without_fetches_and_preserves_original_native_time():
    service = MarketDataService(MarketDataServiceSettings())
    service._subscriptions['SPY'] = N()
    service._latest_price['SPY'] = dict(price=500,timestamp='original-native-time',delivery_kind='PUSH')
    service._ensure_ib_client = AsyncMock(side_effect=AssertionError('No native capture from an event read'))
    frames = subscription_frames(service,'SPY')
    try:
        first = await anext(frames)
        assert first['snapshots']['market.price.latest']['timestamp'] == 'original-native-time'
        pending = asyncio.create_task(anext(frames))
        await asyncio.sleep(.04)
        assert not pending.done()
        service._subscription_payload_events.notify('OTHER')
        await asyncio.sleep(.02)
        assert not pending.done()
        service._latest_price['SPY'] = dict(price=501,timestamp='next-native-time',delivery_kind='PUSH')
        service._subscription_payload_events.notify('SPY')
        assert (await pending)['snapshots']['market.price.latest']['timestamp'] == 'next-native-time'
        pending = asyncio.create_task(anext(frames))
        await asyncio.sleep(0)
        service._subscriptions.pop('SPY')
        service._subscription_payload_events.notify('SPY')
        assert (await pending)['status'] == 'closed'
        service._ensure_ib_client.assert_not_awaited()
    finally:
        await frames.aclose()


@pytest.mark.asyncio
async def test_protocol_keepalive_never_resamples_price_or_restamps_market_time():
    class Prices(dict):
        reads = 0
        def __getitem__(self,key):
            self.reads += 1
            return super().__getitem__(key)
    service = MarketDataService(MarketDataServiceSettings())
    service._subscriptions['SPY'] = N()
    service._latest_price = Prices(SPY=dict(price=500,timestamp='original-native-time'))
    frames = encoded_subscription_frames(service,'SPY',heartbeat_seconds=.02)
    try:
        assert 'original-native-time' in await anext(frames)
        assert await anext(frames) == ': keepalive\n\n'
        assert await anext(frames) == ': keepalive\n\n'
        assert service._latest_price.reads == 1
    finally:
        await frames.aclose()
