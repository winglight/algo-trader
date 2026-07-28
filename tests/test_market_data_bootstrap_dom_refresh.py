from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.market_data.bootstrap import (
    MarketDataSubscriptionBootstrapper,
    _SubscriptionKey,
)
from ati_shared_sdk.common.market_data.api import (
    MarketDataServiceResponseError,
    MarketDataSubscriptionStartRequest,
)


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def fetch_latest_dom(
        self,
        symbol: str,
        *,
        ensure_snapshot: bool = True,
        subscription_id: str | None = None,
    ):
        actual_subscription_id = subscription_id or symbol
        self.calls.append((actual_subscription_id, ensure_snapshot))
        return SimpleNamespace(
            model_dump=lambda: {"subscription_id": actual_subscription_id}
        )


@pytest.mark.asyncio
async def test_refresh_dom_snapshot_prefers_cached_lookup() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _Client()
    bootstrapper._client = client  # type: ignore[assignment]
    key = _SubscriptionKey(owner_id="strategy-service", symbol="MES", timeframe=None)
    bootstrapper._subscriptions[key] = SimpleNamespace(subscription_id="MES")

    payload = await bootstrapper.refresh_dom_snapshot("strategy-service", "MES", None)

    assert payload == {"subscription_id": "MES", "symbol": "MES"}
    assert client.calls == [("MES", True)]


class _MissingDomClient:
    async def fetch_latest_dom(
        self,
        symbol: str,
        *,
        ensure_snapshot: bool = True,
        subscription_id: str | None = None,
    ):
        _ = (symbol, ensure_snapshot, subscription_id)
        raise MarketDataServiceResponseError(404, "No DOM data available for symbol")


@pytest.mark.asyncio
async def test_refresh_dom_snapshot_returns_none_when_dom_absent() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    bootstrapper._client = _MissingDomClient()  # type: ignore[assignment]
    key = _SubscriptionKey(owner_id="strategy-service", symbol="MES", timeframe=None)
    bootstrapper._subscriptions[key] = SimpleNamespace(subscription_id="MES")

    payload = await bootstrapper.refresh_dom_snapshot("strategy-service", "MES", None)

    assert payload is None


def test_start_request_normalizes_latest_price_subscription_id_to_symbol() -> None:
    request = MarketDataSubscriptionStartRequest(
        subscription_id="MNQ|bar_5m",
        owner_id="risk-service",
        source="risk-service",
        symbol="MNQ",
        enable_dom=False,
        enable_ticker=False,
        enable_latest_price=True,
        enable_bars=False,
    )

    assert request.subscription_id == "MNQ"


def test_start_request_normalizes_bar_subscription_id_to_timeframe() -> None:
    request = MarketDataSubscriptionStartRequest(
        subscription_id="MNQ",
        owner_id="strategy-service",
        source="strategy-service",
        symbol="MNQ",
        enable_dom=False,
        enable_ticker=False,
        enable_latest_price=False,
        enable_bars=True,
        bar_timeframe="5m",
    )

    assert request.subscription_id == "MNQ|bar_5m"


class _TickerClient:
    def __init__(self) -> None:
        self.ticker_calls: list[str] = []
        self.start_calls: list[str] = []
        self.stop_calls: list[tuple[str | None, str | None, str | None]] = []

    async def start_subscription(self, _request):  # type: ignore[no-untyped-def]
        self.start_calls.append(getattr(_request, "source", None))
        source = getattr(_request, "source", None)
        timeframe = getattr(_request, "bar_timeframe", None)
        enable_latest_price = bool(getattr(_request, "enable_latest_price", False))
        enable_ticker = bool(getattr(_request, "enable_ticker", False))
        return SimpleNamespace(
            subscription_id="M2K|FUT|CME",
            symbol="M2K",
            enable_dom=False,
            enable_ticker=enable_ticker,
            enable_latest_price=enable_latest_price,
            enable_bars=False,
            symbol_state=None,
            subscribers=[{"owner_id": "account-service", "source": source}],
            dom_subscribers=[],
            ticker_subscribers=(
                [{"owner_id": "account-service", "source": source}]
                if enable_ticker
                else []
            ),
            latest_price_subscribers=(
                [{"owner_id": "account-service", "source": source}]
                if enable_latest_price
                else []
            ),
            bar_subscribers=(
                [{"owner_id": "account-service", "source": source, "timeframe": timeframe}]
                if timeframe
                else []
            ),
        )

    async def fetch_latest_ticker(
        self,
        symbol: str,
        *,
        subscription_id: str | None = None,
    ):
        actual_subscription_id = subscription_id or symbol
        self.ticker_calls.append(actual_subscription_id)
        return SimpleNamespace(
            model_dump=lambda: {
                "subscription_id": actual_subscription_id,
                "symbol": "M2K",
            }
        )

    async def stop_subscription(self, request):  # type: ignore[no-untyped-def]
        self.stop_calls.append(
            (
                getattr(request, "subscription_id", None),
                getattr(request, "source", None),
                getattr(request, "bar_timeframe", None),
            )
        )
        return SimpleNamespace(
            subscription=SimpleNamespace(
                enable_dom=False,
                enable_ticker=False,
                enable_latest_price=False,
                enable_bars=False,
                symbol_state=None,
                subscribers=[],
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[],
                bar_subscribers=[],
            )
        )


@pytest.mark.asyncio
async def test_refresh_ticker_snapshot_uses_cached_subscription_id() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _TickerClient()
    bootstrapper._client = client  # type: ignore[assignment]

    result = await bootstrapper.ensure_subscription(
        owner_id="account-service",
        symbol="M2K",
        timeframe=None,
        source="account-service",
        streams=("ticker",),
    )
    payload = await bootstrapper.refresh_ticker_snapshot(
        "account-service", "M2K", None
    )

    assert result.success is True
    assert result.subscription_id == "M2K|FUT|CME"
    assert payload == {"subscription_id": "M2K|FUT|CME", "symbol": "M2K"}
    assert client.ticker_calls == ["M2K|FUT|CME"]


@pytest.mark.asyncio
async def test_ensure_subscription_replays_for_new_source_on_shared_stream() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _TickerClient()
    bootstrapper._client = client  # type: ignore[assignment]

    first = await bootstrapper.ensure_subscription(
        owner_id="strategy-service",
        symbol="M2K",
        timeframe=None,
        source="Trend Coded Signal",
        streams=("ticker",),
    )
    second = await bootstrapper.ensure_subscription(
        owner_id="strategy-service",
        symbol="M2K",
        timeframe=None,
        source="Mrs",
        streams=("ticker",),
    )

    assert first.success is True
    assert second.success is True
    assert client.start_calls == ["Trend Coded Signal", "Mrs"]


@pytest.mark.asyncio
async def test_ensure_subscription_reuses_cached_source_without_extra_reference() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _TickerClient()
    bootstrapper._client = client  # type: ignore[assignment]

    first = await bootstrapper.ensure_subscription(
        owner_id="account-service",
        symbol="M2K",
        timeframe=None,
        source="account-service",
        streams=("latest_price",),
    )
    second = await bootstrapper.ensure_subscription(
        owner_id="account-service",
        symbol="M2K",
        timeframe=None,
        source="account-service",
        streams=("latest_price",),
    )
    key = _SubscriptionKey(owner_id="account-service", symbol="M2K", timeframe=None)

    assert first.success is True
    assert second.success is True
    assert second.attempts == 0
    assert client.start_calls == ["account-service"]
    assert bootstrapper._subscriptions[key].count == 1


@pytest.mark.asyncio
async def test_ensure_subscription_replays_cached_request_only_when_explicitly_asked() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _TickerClient()
    bootstrapper._client = client  # type: ignore[assignment]

    first = await bootstrapper.ensure_subscription(
        owner_id="account-service",
        symbol="M2K",
        timeframe=None,
        source="account-service",
        streams=("latest_price",),
    )
    second = await bootstrapper.ensure_subscription(
        owner_id="account-service",
        symbol="M2K",
        timeframe=None,
        source="account-service",
        streams=("latest_price",),
        replay_cached_request=True,
    )

    key = _SubscriptionKey(owner_id="account-service", symbol="M2K", timeframe=None)
    assert first.success is True
    assert second.success is True
    assert second.attempts == 1
    assert client.start_calls == ["account-service", "account-service"]
    assert bootstrapper._subscriptions[key].count == 1


@pytest.mark.asyncio
async def test_ensure_subscription_force_restart_replays_cached_source_without_extra_reference() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _TickerClient()
    bootstrapper._client = client  # type: ignore[assignment]

    first = await bootstrapper.ensure_subscription(
        owner_id="risk-service",
        symbol="MNQ",
        timeframe=None,
        source="risk-service",
        streams=("latest_price",),
    )
    second = await bootstrapper.ensure_subscription(
        owner_id="risk-service",
        symbol="MNQ",
        timeframe=None,
        source="risk-service",
        streams=("latest_price",),
        force_restart=True,
    )
    key = _SubscriptionKey(owner_id="risk-service", symbol="MNQ", timeframe=None)

    assert first.success is True
    assert second.success is True
    assert second.attempts == 1
    assert client.start_calls == ["risk-service", "risk-service"]
    assert bootstrapper._subscriptions[key].count == 1


@pytest.mark.asyncio
async def test_ensure_subscription_replays_for_new_bar_timeframe_on_shared_stream() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _TickerClient()
    bootstrapper._client = client  # type: ignore[assignment]

    first = await bootstrapper.ensure_subscription(
        owner_id="strategy-service",
        symbol="MNQ",
        timeframe="bar_5m",
        source="Trend Coded Signal",
        streams=("bar",),
    )
    second = await bootstrapper.ensure_subscription(
        owner_id="strategy-service",
        symbol="MNQ",
        timeframe="bar_1h",
        source="Trend Coded Signal",
        streams=("bar",),
    )

    assert first.success is True
    assert second.success is True
    assert client.start_calls == ["Trend Coded Signal", "Trend Coded Signal"]


@pytest.mark.asyncio
async def test_release_subscription_includes_bar_timeframe_for_bar_streams() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _TickerClient()
    bootstrapper._client = client  # type: ignore[assignment]

    ensured = await bootstrapper.ensure_subscription(
        owner_id="strategy-service",
        symbol="MNQ",
        timeframe="bar_1h",
        source="Trend Coded Signal",
        streams=("bar",),
    )
    released = await bootstrapper.release_subscription(
        owner_id="strategy-service",
        symbol="MNQ",
        timeframe="bar_1h",
        source="Trend Coded Signal",
        streams=frozenset(),
    )

    assert ensured.success is True
    assert released.success is True
    assert client.stop_calls == [("M2K|FUT|CME", "Trend Coded Signal", "bar_1h")]
