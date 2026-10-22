"""WebSocket topic dependencies must not create or retain unrequested DOM."""

import asyncio
from copy import deepcopy

import pytest

from src.server.market_data import (
    MarketDataServiceError,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStopResponse,
)
from src.server.market_subscriptions import MarketSubscriptionCoordinator


_FLAGS = ("enable_dom", "enable_ticker", "enable_latest_price", "enable_bars")
_COLLECTIONS = ("dom_subscribers", "ticker_subscribers", "latest_price_subscribers", "bar_subscribers")


class _Client:
    """Match the route's separate SYMBOL and SYMBOL|timeframe stream identities."""

    def __init__(self):
        self.starts = []
        self.stops = []
        self.owners = {}
        self.fail_stop = False

    async def list_subscriptions(self):
        return []

    def _payload(self, subscription_id):
        owners = self.owners.get(subscription_id, {})
        payload = {"subscription_id": subscription_id, "symbol": "SPY", "status": "attached"}
        for flag, collection in zip(_FLAGS, _COLLECTIONS):
            payload[flag] = any(flag in streams for streams in owners.values())
            payload[collection] = [
                {"owner_id": owner, "source": owner}
                for owner, streams in owners.items() if flag in streams
            ]
        return payload

    async def start_subscription(self, request):
        self.starts.append(request.model_copy(deep=True))
        last_id = request.symbol.upper()
        for flag in _FLAGS:
            if not getattr(request, flag):
                continue
            subscription_id = request.symbol.upper()
            if flag == "enable_bars":
                subscription_id += f"|{request.bar_timeframe}"
            self.owners.setdefault(subscription_id, {}).setdefault(request.owner_id, set()).add(flag)
            last_id = subscription_id
        return MarketDataSubscriptionResponse.model_validate(self._payload(last_id))

    async def stop_subscription(self, request):
        self.stops.append(request.model_copy(deep=True))
        if self.fail_stop:
            raise MarketDataServiceError("test stop unavailable")
        owners = self.owners.get(request.subscription_id, {})
        streams = owners.get(request.owner_id, set())
        for flag in _FLAGS:
            if getattr(request, flag) is False:
                streams.discard(flag)
        if not streams:
            owners.pop(request.owner_id, None)
        return MarketDataSubscriptionStopResponse.model_validate(self._payload(request.subscription_id))


async def _subscribe(coordinator, client_id, topics, timeframe="bar_1m"):
    return await coordinator.subscribe(client_id, symbol="SPY", timeframe=timeframe, topics=topics)


@pytest.mark.parametrize("topics,expected", [
    (["market.indicators-SPY"], (False, False, False, True)),
    (["market.price.latest-SPY"], (False, False, True, False)),
    (["market.ticker-SPY"], (False, True, False, False)),
    (["market.bar-SPY", "market.indicators-SPY"], (False, False, False, True)),
    (["market.depth-SPY"], (True, False, False, False)),
    (["market.dom-SPY", "market.indicators-SPY"], (True, False, False, True)),
])
def test_only_explicit_depth_topics_require_dom(topics, expected):
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "chart", topics)
        assert tuple(getattr(client.starts[-1], flag) for flag in _FLAGS) == expected
    asyncio.run(run())


def test_plain_owner_does_not_inherit_another_owners_depth():
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "depth", ["market.dom", "market.indicators"])
        await _subscribe(coordinator, "chart", ["market.indicators", "market.price.latest"])
        assert not client.starts[-1].enable_dom
        assert client.owners["SPY"]["ws:chart"] == {"enable_latest_price"}
        await coordinator.release_client("depth")
        assert "ws:depth" not in client.owners["SPY"]
        assert client.owners["SPY"]["ws:chart"] == {"enable_latest_price"}
        assert client.owners["SPY|bar_1m"]["ws:chart"] == {"enable_bars"}
        record = await coordinator.get_subscription_record("SPY|bar_1m")
        assert not record.enable_dom
        assert not record.dom_stream_enabled
    asyncio.run(run())


def test_partial_unsubscribe_and_aliases_preserve_only_remaining_dependencies():
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "chart", ["market.indicators"])
        await _subscribe(coordinator, "chart", ["market.dom", "market.depth"])
        count = len(client.starts)
        await _subscribe(coordinator, "chart", ["market.dom", "market.dom"])
        assert len(client.starts) == count
        record = await coordinator.get_subscription_record("SPY|bar_1m")
        assert record.ref_count == 1
        assert record.owners["ws:chart"].reference_count == 1
        await coordinator.unsubscribe("chart", ["market.dom"])
        assert client.stops == []
        await coordinator.unsubscribe("chart", ["market.depth"])
        assert len(client.stops) == 1
        request = client.stops[0]
        assert request.subscription_id == "SPY"
        assert request.bar_timeframe is None
        assert tuple(getattr(request, flag) for flag in _FLAGS) == (False, None, None, None)
        assert "ws:chart" not in client.owners["SPY"]
        assert client.owners["SPY|bar_1m"]["ws:chart"] == {"enable_bars"}
        await coordinator.refresh_client_lease("chart")
        assert not client.starts[-1].enable_dom
        assert client.starts[-1].enable_bars
        await coordinator.unsubscribe("chart", ["market.depth"])
        assert len(client.stops) == 1
    asyncio.run(run())


def test_owner_must_register_depth_even_if_another_owner_already_has_it():
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "one", ["market.dom", "market.indicators"])
        await _subscribe(coordinator, "two", ["market.indicators"])
        await _subscribe(coordinator, "two", ["market.dom"])
        assert client.starts[-1].owner_id == "ws:two"
        assert client.starts[-1].enable_dom
        await coordinator.unsubscribe("one", ["market.dom"])
        assert client.owners["SPY"]["ws:two"] == {"enable_dom"}
        assert "ws:one" not in client.owners["SPY"]
    asyncio.run(run())


def test_bars_stay_until_both_bar_and_indicator_topics_are_removed():
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "chart", ["market.bar", "market.indicators"])
        await coordinator.unsubscribe("chart", ["market.bar"])
        assert client.stops == []
        await coordinator.unsubscribe("chart", ["market.indicators"])
        assert not client.owners["SPY|bar_1m"]
        assert await coordinator.get_subscription_record("SPY|bar_1m") is None
    asyncio.run(run())


def test_depth_shared_by_same_owner_across_timeframes_stops_only_after_last_topic():
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "chart", ["market.dom", "market.indicators"], "bar_1m")
        await _subscribe(coordinator, "chart", ["market.depth", "market.bar"], "bar_5m")
        await coordinator.unsubscribe("chart", ["market.dom", "market.indicators"])
        assert client.owners["SPY"]["ws:chart"] == {"enable_dom"}
        assert not client.owners["SPY|bar_1m"]
        assert client.owners["SPY|bar_5m"]["ws:chart"] == {"enable_bars"}
        await coordinator.unsubscribe("chart", ["market.depth"])
        assert "ws:chart" not in client.owners["SPY"]
        assert client.owners["SPY|bar_5m"]["ws:chart"] == {"enable_bars"}
    asyncio.run(run())


def test_latest_price_and_ticker_are_independent_topic_dependencies():
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "chart", ["market.price.latest", "market.ticker"])
        await coordinator.unsubscribe("chart", ["market.price.latest"])
        assert client.owners["SPY"]["ws:chart"] == {"enable_ticker"}
        assert client.stops[-1].enable_latest_price is False
        assert client.stops[-1].enable_ticker is None
        await coordinator.refresh_client_lease("chart")
        assert client.starts[-1].enable_ticker
        assert not client.starts[-1].enable_latest_price
        assert not client.starts[-1].enable_dom
    asyncio.run(run())


def test_failed_partial_stop_preserves_topics_for_retry():
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        await _subscribe(coordinator, "chart", ["market.dom", "market.indicators"])
        previous_topics = deepcopy(coordinator._client_topics)
        client.fail_stop = True
        with pytest.raises(MarketDataServiceError):
            await coordinator.unsubscribe("chart", ["market.dom"])
        assert coordinator._client_topics == previous_topics
        client.fail_stop = False
        await coordinator.unsubscribe("chart", ["market.dom"])
        assert "ws:chart" not in client.owners["SPY"]
    asyncio.run(run())


@pytest.mark.parametrize('timeframes', [('bar_1m', 'bar_5m'), ('bar_5m', 'bar_15m')])
def test_mixed_full_and_partial_unsubscribe_stops_shared_depth_once(timeframes):
    async def run():
        client = _Client()
        coordinator = MarketSubscriptionCoordinator(client)
        for timeframe in timeframes:
            await _subscribe(coordinator, 'chart', ['market.dom'], timeframe)
        # One impacted key is fully released, while the other retains bars.
        impacted = {key for key in coordinator._client_topics['chart']['market.dom']}
        retained = list(impacted)[-1]
        await _subscribe(coordinator, 'chart', ['market.bar'], retained.timeframe)
        await _subscribe(coordinator, 'other-depth', ['market.depth'], retained.timeframe)
        await coordinator.unsubscribe('chart', ['market.dom'])
        depth_stops = [request for request in client.stops if request.enable_dom is False]
        assert len(depth_stops) == 1
        assert client.owners['SPY']['ws:other-depth'] == {'enable_dom'}
        assert client.owners[f'SPY|{retained.timeframe}']['ws:chart'] == {'enable_bars'}
    asyncio.run(run())
