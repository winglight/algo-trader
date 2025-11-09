import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import pytest

from src.server.market_stream import MarketSubscriptionStreamManager
from src.server.market_subscriptions import (
    SubscriptionDetails,
    SubscriptionRecord,
)
from src.server.market_data import (
    MarketLatestBarResponse,
    MarketLatestDOMResponse,
    MarketLatestTickerResponse,
)


class DummyHub:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events.append((event_type, payload))


class DummyCoordinator:
    def __init__(self) -> None:
        self.streams: dict[str, dict[str, Any]] = {}

    async def update_streams(
        self, subscription_id: str, streams: dict[str, Any]
    ) -> None:
        self.streams[subscription_id] = dict(streams)


@pytest.fixture
def ensure_asyncio_backend(anyio_backend: str) -> None:
    assert anyio_backend == "asyncio"


class DummyClient:
    def __init__(self) -> None:
        self.calls = defaultdict(int)
        self._dom_event = asyncio.Event()
        self.freeze_dom = False
        self.freeze_ticker = False
        self.freeze_bar = False
        self._frozen_dom = MarketLatestDOMResponse(
            subscription_id="",
            symbol="ES",
            timestamp=datetime.now(timezone.utc),
            bids=[{"price": 100.0, "size": 1}],
            asks=[{"price": 100.25, "size": 1}],
            depth=1,
        )
        self._frozen_ticker = MarketLatestTickerResponse(
            subscription_id="",
            symbol="ES",
            timestamp=datetime.now(timezone.utc),
            last=100.1,
            bid=100.0,
            ask=100.2,
        )
        self._frozen_bar = MarketLatestBarResponse(
            subscription_id="",
            symbol="ES",
            timestamp=datetime.now(timezone.utc),
            open=100.0,
            high=101.0,
            low=99.5,
            close=100.5,
            volume=12.0,
        )

    async def fetch_latest_dom(self, subscription_id: str) -> MarketLatestDOMResponse:
        self.calls[("dom", subscription_id)] += 1
        self._dom_event.set()
        if self.freeze_dom:
            return self._frozen_dom.model_copy(
                update={"subscription_id": subscription_id}
            )
        return MarketLatestDOMResponse(
            subscription_id=subscription_id,
            symbol="ES",
            timestamp=datetime.now(timezone.utc),
            bids=[{"price": 100.0, "size": 1}],
            asks=[{"price": 100.25, "size": 1}],
            depth=1,
        )

    async def fetch_latest_ticker(
        self, subscription_id: str
    ) -> MarketLatestTickerResponse:
        self.calls[("ticker", subscription_id)] += 1
        if self.freeze_ticker:
            return self._frozen_ticker.model_copy(
                update={"subscription_id": subscription_id}
            )
        return MarketLatestTickerResponse(
            subscription_id=subscription_id,
            symbol="ES",
            timestamp=datetime.now(timezone.utc),
            last=100.1,
            bid=100.0,
            ask=100.2,
        )

    async def fetch_latest_bar(
        self, subscription_id: str, *, force_refresh: bool = False
    ) -> MarketLatestBarResponse:
        self.calls[("bar", subscription_id)] += 1
        if self.freeze_bar:
            return self._frozen_bar.model_copy(
                update={"subscription_id": subscription_id}
            )
        return MarketLatestBarResponse(
            subscription_id=subscription_id,
            symbol="ES",
            timestamp=datetime.now(timezone.utc),
            open=100.0,
            high=101.0,
            low=99.5,
            close=100.5,
            volume=12.0,
        )

    def reset_dom_event(self) -> None:
        self._dom_event = asyncio.Event()

    async def wait_for_dom_poll(self, timeout: float = 1.0) -> None:
        await asyncio.wait_for(self._dom_event.wait(), timeout)

    def freeze_all(self) -> None:
        self.freeze_dom = True
        self.freeze_ticker = True
        self.freeze_bar = True


@pytest.mark.anyio("asyncio")
async def test_stream_manager_polls_and_broadcasts_active_topics(
    ensure_asyncio_backend: None,
) -> None:
    hub = DummyHub()
    coordinator = DummyCoordinator()
    client = DummyClient()
    manager = MarketSubscriptionStreamManager(
        hub,
        coordinator,
        client,
        poll_interval=0.05,
    )

    record = SubscriptionRecord(
        subscription_id="ES-1M",
        symbol="ES",
        timeframe="1m",
        enable_dom=True,
        enable_ticker=True,
        enable_bars=True,
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
    )
    details = SubscriptionDetails(
        record=record,
        topics={"market.dom-ES", "market.ticker-ES", "market.bar-ES"},
        streams={},
        topic_map={
            "market.dom-ES": "market.dom",
            "market.ticker-ES": "market.ticker",
            "market.bar-ES": "market.bar",
        },
    )

    await manager.register_subscription("client-a", details)
    await asyncio.sleep(0.12)

    assert client.calls[("dom", "ES-1M")] >= 1
    assert client.calls[("ticker", "ES-1M")] >= 1
    assert client.calls[("bar", "ES-1M")] >= 1

    await manager.stop_streams(["ES-1M"])
    await asyncio.sleep(0.01)

    assert {event for event, _ in hub.events} >= {
        "market.dom-ES",
        "market.ticker-ES",
        "market.bar-ES",
    }
    assert (
        coordinator.streams["ES-1M"]["dom"]["payload"]["subscription_id"]
        == "ES-1M"
    )
    assert (
        coordinator.streams["ES-1M"]["ticker"]["payload"]["subscription_id"]
        == "ES-1M"
    )
    assert (
        coordinator.streams["ES-1M"]["bars"]["payload"]["subscription_id"]
        == "ES-1M"
    )


@pytest.mark.anyio("asyncio")
async def test_stream_manager_fetches_initial_streams_when_missing(
    ensure_asyncio_backend: None,
) -> None:
    hub = DummyHub()
    coordinator = DummyCoordinator()
    client = DummyClient()
    manager = MarketSubscriptionStreamManager(
        hub,
        coordinator,
        client,
        poll_interval=0.1,
    )

    record = SubscriptionRecord(
        subscription_id="ES-1M",
        symbol="ES",
        timeframe="1m",
        enable_dom=True,
        enable_ticker=False,
        enable_bars=False,
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
    )
    details = SubscriptionDetails(
        record=record,
        topics={"market.dom-ES"},
        streams={},
        topic_map={"market.dom-ES": "market.dom"},
    )

    await manager.register_subscription("client-initial", details)

    assert client.calls[("dom", "ES-1M")] >= 1
    assert "ES-1M" in coordinator.streams
    assert (
        coordinator.streams["ES-1M"]["dom"]["payload"]["subscription_id"] == "ES-1M"
    )

    await manager.stop_streams(["ES-1M"])
    await asyncio.sleep(0.01)


@pytest.mark.anyio("asyncio")
async def test_stream_manager_stops_when_topics_removed(
    ensure_asyncio_backend: None,
) -> None:
    hub = DummyHub()
    coordinator = DummyCoordinator()
    client = DummyClient()
    manager = MarketSubscriptionStreamManager(
        hub,
        coordinator,
        client,
        poll_interval=0.05,
    )

    record = SubscriptionRecord(
        subscription_id="MNQ-1M",
        symbol="MNQ",
        timeframe="1m",
        enable_dom=True,
        enable_ticker=False,
        enable_bars=False,
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
    )
    details = SubscriptionDetails(
        record=record,
        topics={"market.dom-MNQ"},
        streams={},
        topic_map={"market.dom-MNQ": "market.dom"},
    )

    await manager.register_subscription("client-b", details)
    await client.wait_for_dom_poll()
    client.reset_dom_event()
    dom_calls = client.calls[("dom", "MNQ-1M")]
    first_snapshot = coordinator.streams["MNQ-1M"]["dom"]
    initial_event_count = len(hub.events)

    await manager.remove_topics("client-b", {"market.dom-MNQ"})
    await asyncio.sleep(0.15)

    assert client.calls[("dom", "MNQ-1M")] == dom_calls
    assert coordinator.streams["MNQ-1M"]["dom"] is first_snapshot
    assert len(hub.events) == initial_event_count

    # Ensure releasing the client does not raise and no lingering streams remain.
    await manager.release_client("client-b")
    await asyncio.sleep(0.01)


@pytest.mark.anyio("asyncio")
async def test_stream_manager_adapts_poll_interval(
    ensure_asyncio_backend: None,
) -> None:
    hub = DummyHub()
    coordinator = DummyCoordinator()
    client = DummyClient()
    manager = MarketSubscriptionStreamManager(
        hub,
        coordinator,
        client,
        poll_interval=0.05,
        min_poll_interval=0.02,
        max_poll_interval=0.2,
        throttle_backoff=2.0,
        throttle_recovery=0.5,
    )

    record = SubscriptionRecord(
        subscription_id="CL-1M",
        symbol="CL",
        timeframe="1m",
        enable_dom=True,
        enable_ticker=True,
        enable_bars=True,
        sec_type=None,
        exchange=None,
        currency=None,
        local_symbol=None,
    )
    details = SubscriptionDetails(
        record=record,
        topics={"market.dom-CL", "market.ticker-CL", "market.bar-CL"},
        streams={},
        topic_map={
            "market.dom-CL": "market.dom",
            "market.ticker-CL": "market.ticker",
            "market.bar-CL": "market.bar",
        },
    )

    await manager.register_subscription("client-c", details)
    await asyncio.sleep(0.15)
    first_diag = await manager.get_diagnostics("CL-1M")
    assert first_diag is not None
    assert first_diag.poll_count > 0
    assert first_diag.update_count > 0
    initial_interval = first_diag.current_interval
    assert initial_interval <= 0.05

    client.freeze_all()
    await asyncio.sleep(0.2)
    second_diag = await manager.get_diagnostics("CL-1M")
    assert second_diag is not None
    assert second_diag.poll_count > first_diag.poll_count
    assert second_diag.update_count - first_diag.update_count <= 1
    assert second_diag.current_interval >= initial_interval

    await manager.stop_streams(["CL-1M"])
