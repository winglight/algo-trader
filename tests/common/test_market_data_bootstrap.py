import pytest

from src.common.market_data.bootstrap import (
    MarketDataSubscriptionBootstrapper,
    RetryPolicy,
)
from src.server.market_data import (
    MarketDataServiceUnavailable,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStopResponse,
)


class StubMarketDataClient:
    def __init__(self, start_behaviour, stop_behaviour) -> None:
        self._start_behaviour = list(start_behaviour)
        self._stop_behaviour = list(stop_behaviour)
        self.start_calls = 0
        self.stop_calls = 0
        self._resolver = None

    async def start_subscription(self, request):  # pragma: no cover - behaviour driven
        index = min(self.start_calls, len(self._start_behaviour) - 1)
        behaviour = self._start_behaviour[index]
        self.start_calls += 1
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour

    async def stop_subscription(self, subscription_id):  # pragma: no cover - behaviour driven
        index = min(self.stop_calls, len(self._stop_behaviour) - 1)
        behaviour = self._stop_behaviour[index]
        self.stop_calls += 1
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour

    def set_base_url_resolver(self, resolver):  # pragma: no cover - compatibility hook
        self._resolver = resolver


@pytest.mark.anyio
async def test_bootstrapper_retries_start_subscription_on_timeout() -> None:
    client = StubMarketDataClient(
        start_behaviour=[
            MarketDataServiceUnavailable("timeout", retryable=True),
            MarketDataSubscriptionResponse(subscription_id="ES-sub", status="created"),
        ],
        stop_behaviour=[MarketDataSubscriptionStopResponse(subscription_id="ES-sub")],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=3, initial_delay=0.0, backoff_multiplier=1.0),
    )

    result = await bootstrapper.ensure_subscription(
        "owner",
        "ES",
        None,
        {"dom": 0.1},
    )

    assert result.success
    assert result.subscription_id == "ES-sub"
    assert result.attempts == 2
    assert client.start_calls == 2

    key = next(iter(bootstrapper._subscriptions))  # type: ignore[attr-defined]
    assert bootstrapper._subscriptions[key].count == 1  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_bootstrapper_returns_failure_after_retries_exhausted() -> None:
    client = StubMarketDataClient(
        start_behaviour=[
            MarketDataServiceUnavailable("timeout", retryable=True),
            MarketDataServiceUnavailable("timeout", retryable=True),
        ],
        stop_behaviour=[],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=2, initial_delay=0.0, backoff_multiplier=1.0),
    )

    result = await bootstrapper.ensure_subscription(
        "owner",
        "ES",
        "1m",
        {"ticker": 0.5},
    )

    assert not result.success
    assert result.subscription_id is None
    assert isinstance(result.error, MarketDataServiceUnavailable)
    assert result.attempts == 2
    assert bootstrapper._subscriptions == {}  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_release_subscription_retries_and_clears_cache() -> None:
    client = StubMarketDataClient(
        start_behaviour=[MarketDataSubscriptionResponse(subscription_id="ES-sub", status="created")],
        stop_behaviour=[
            MarketDataServiceUnavailable("timeout", retryable=True),
            MarketDataSubscriptionStopResponse(subscription_id="ES-sub"),
        ],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=3, initial_delay=0.0, backoff_multiplier=1.0),
    )

    ensure_result = await bootstrapper.ensure_subscription("owner", "ES", None, {"dom": 0.1})
    assert ensure_result.success

    release_result = await bootstrapper.release_subscription("owner", "ES", None)

    assert release_result.success
    assert release_result.attempts == 2
    assert client.stop_calls == 2
    assert bootstrapper._subscriptions == {}  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_release_subscription_restores_cache_on_failure() -> None:
    client = StubMarketDataClient(
        start_behaviour=[MarketDataSubscriptionResponse(subscription_id="ES-sub", status="created")],
        stop_behaviour=[
            MarketDataServiceUnavailable("timeout", retryable=True),
            MarketDataServiceUnavailable("timeout", retryable=True),
        ],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=2, initial_delay=0.0, backoff_multiplier=1.0),
    )

    ensure_result = await bootstrapper.ensure_subscription("owner", "ES", None, {"ticker": 0.2})
    assert ensure_result.success

    release_result = await bootstrapper.release_subscription("owner", "ES", None)

    assert not release_result.success
    assert release_result.attempts == 2
    assert isinstance(release_result.error, MarketDataServiceUnavailable)
    assert bootstrapper._subscriptions  # type: ignore[attr-defined]
    key = next(iter(bootstrapper._subscriptions))  # type: ignore[attr-defined]
    assert bootstrapper._subscriptions[key].count == 1  # type: ignore[attr-defined]
