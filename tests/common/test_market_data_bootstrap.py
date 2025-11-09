import inspect

import httpx
import pytest

from src.common.market_data.bootstrap import (
    MarketDataSubscriptionBootstrapper,
    RetryPolicy,
)
from src.server.market_data import (
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionStatus,
    MarketDataSubscriptionStopResponse,
)


class StubMarketDataClient:
    def __init__(self, start_behaviour, stop_behaviour) -> None:
        self._start_behaviour = list(start_behaviour)
        self._stop_behaviour = list(stop_behaviour)
        self.start_calls = 0
        self.stop_calls = 0
        self._resolver = None
        self.last_start_payloads: list[dict] = []
        self.last_stop_payloads: list[dict] = []

    async def start_subscription(self, request):  # pragma: no cover - behaviour driven
        index = min(self.start_calls, len(self._start_behaviour) - 1)
        behaviour = self._start_behaviour[index]
        self.start_calls += 1
        payload_factory = getattr(request, "to_payload", None)
        if callable(payload_factory):
            self.last_start_payloads.append(payload_factory())
        else:
            model_dump = getattr(request, "model_dump", None)
            if callable(model_dump):
                self.last_start_payloads.append(model_dump(exclude_none=True))
            else:
                self.last_start_payloads.append(
                    {"owner_id": getattr(request, "owner_id", None)}
                )
        if inspect.iscoroutinefunction(behaviour):  # pragma: no cover - defensive
            behaviour = await behaviour()
        elif callable(behaviour):
            behaviour = behaviour()
        if inspect.isawaitable(behaviour):  # pragma: no cover - defensive
            behaviour = await behaviour
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour

    async def stop_subscription(
        self,
        subscription,
        *,
        owner_id=None,
        source=None,
        symbol=None,
        disable_streams=True,
    ):  # pragma: no cover - behaviour driven
        index = min(self.stop_calls, len(self._stop_behaviour) - 1)
        behaviour = self._stop_behaviour[index]
        self.stop_calls += 1
        if isinstance(subscription, MarketDataSubscriptionStopRequest):
            payload = subscription.to_payload()
        else:
            payload = {"subscription_id": subscription}
            if symbol is not None:
                payload["symbol"] = symbol
            if owner_id is not None:
                payload["owner_id"] = owner_id
            if source is not None:
                payload["source"] = source
            if disable_streams:
                payload.update(
                    enable_dom=False,
                    enable_ticker=False,
                    enable_bars=False,
                )
        self.last_stop_payloads.append(payload)
        if inspect.iscoroutinefunction(behaviour):  # pragma: no cover - defensive
            behaviour = await behaviour()
        elif callable(behaviour):
            behaviour = behaviour()
        if inspect.isawaitable(behaviour):  # pragma: no cover - defensive
            behaviour = await behaviour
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
        stop_behaviour=[
            MarketDataSubscriptionStopResponse(
                subscription=MarketDataSubscriptionStatus(subscription_id="ES-sub")
            )
        ],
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
        source="risk-service",
        streams={"dom"},
    )

    assert result.success
    assert result.subscription_id == "ES-sub"
    assert result.attempts == 2
    assert result.enabled_streams == frozenset({"dom"})
    assert result.symbol_state is None
    assert result.subscribers == []
    assert client.start_calls == 2

    payload = client.last_start_payloads[-1]
    assert payload["owner_id"] == "owner"
    assert payload["source"] == "risk-service"
    assert payload["symbol"] == "ES"
    assert payload["enable_dom"] is True
    assert payload["enable_ticker"] is False
    assert payload["enable_bars"] is False
    assert payload.get("ticker_snapshot", False) is False

    key = next(iter(bootstrapper._subscriptions))  # type: ignore[attr-defined]
    assert bootstrapper._subscriptions[key].count == 1  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_bootstrapper_translates_stream_collection_to_flags() -> None:
    client = StubMarketDataClient(
        start_behaviour=[
            MarketDataSubscriptionResponse(subscription_id="ES-sub", status="created")
        ],
        stop_behaviour=[],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=1, initial_delay=0.0, backoff_multiplier=1.0),
    )

    result = await bootstrapper.ensure_subscription(
        "owner",
        "ES",
        "bar_1m",
        source="risk-service",
        streams={"ticker"},
    )

    assert result.success
    payload = client.last_start_payloads[-1]
    assert payload["enable_dom"] is False
    assert payload["enable_ticker"] is True
    assert payload["enable_bars"] is False
    assert payload["source"] == "risk-service"


@pytest.mark.anyio
async def test_bootstrapper_retries_start_subscription_on_request_error() -> None:
    def raise_request_error():
        connect_exc = httpx.ConnectError("connection reset")
        raise MarketDataServiceUnavailable("connect error", retryable=True) from connect_exc

    client = StubMarketDataClient(
        start_behaviour=[
            raise_request_error,
            MarketDataSubscriptionResponse(subscription_id="ES-sub", status="created"),
        ],
        stop_behaviour=[
            MarketDataSubscriptionStopResponse(
                subscription=MarketDataSubscriptionStatus(subscription_id="ES-sub")
            )
        ],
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
        source="risk-service",
        streams={"dom"},
    )

    assert result.success
    assert result.subscription_id == "ES-sub"
    assert result.attempts == 2
    assert client.start_calls == 2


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
        source="risk-service",
        streams={"ticker"},
    )

    assert not result.success
    assert result.subscription_id is None
    assert isinstance(result.error, MarketDataServiceUnavailable)
    assert result.attempts == 2
    assert result.enabled_streams == frozenset()
    assert bootstrapper._subscriptions == {}  # type: ignore[attr-defined]
    assert client.last_start_payloads[-1]["source"] == "risk-service"


@pytest.mark.anyio
async def test_release_subscription_retries_and_clears_cache() -> None:
    client = StubMarketDataClient(
        start_behaviour=[
            MarketDataSubscriptionResponse(
                subscription_id="ES-sub",
                status="created",
                enable_dom=True,
                enable_ticker=False,
                enable_bars=False,
                symbol_state={"symbol": "ES"},
                subscribers=[
                    {
                        "owner_id": "owner",
                        "stream": "dom",
                        "source": "risk-service",
                    }
                ],
                dom_subscribers=[
                    {
                        "owner_id": "owner",
                        "stream": "dom",
                        "source": "risk-service",
                    }
                ],
            )
        ],
        stop_behaviour=[
            MarketDataServiceUnavailable("timeout", retryable=True),
            MarketDataSubscriptionStopResponse(
                subscription=MarketDataSubscriptionStatus(
                    subscription_id="ES-sub",
                    symbol="ES",
                    enable_dom=False,
                    enable_ticker=False,
                    enable_bars=False,
                )
            ),
        ],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=3, initial_delay=0.0, backoff_multiplier=1.0),
    )

    ensure_result = await bootstrapper.ensure_subscription(
        "owner", "ES", None, source="risk-service", streams={"dom"}
    )
    assert ensure_result.success
    assert ensure_result.symbol_state and ensure_result.symbol_state.get("symbol") == "ES"
    assert ensure_result.subscribers and ensure_result.subscribers[0]["owner_id"] == "owner"
    assert ensure_result.subscribers[0]["stream"] == "dom"

    release_result = await bootstrapper.release_subscription(
        "owner", "ES", None, source="risk-service", streams=frozenset()
    )

    assert release_result.success
    assert release_result.attempts == 2
    assert release_result.enabled_streams == frozenset()
    assert release_result.subscribers == []
    assert client.stop_calls == 2
    assert bootstrapper._subscriptions == {}  # type: ignore[attr-defined]
    stop_payload = client.last_stop_payloads[-1]
    assert stop_payload["subscription_id"] == "ES-sub"
    assert stop_payload["symbol"] == "ES"
    assert stop_payload["owner_id"] == "owner"
    assert stop_payload["source"] == "risk-service"
    assert stop_payload["enable_dom"] is False
    assert "enable_ticker" not in stop_payload
    assert "enable_bars" not in stop_payload


@pytest.mark.anyio
async def test_release_subscription_restores_cache_on_failure() -> None:
    client = StubMarketDataClient(
        start_behaviour=[
            MarketDataSubscriptionResponse(
                subscription_id="ES-sub",
                status="created",
                enable_dom=False,
                enable_ticker=True,
                enable_bars=False,
                subscribers=[
                    {
                        "owner_id": "owner",
                        "stream": "ticker",
                        "source": "risk-service",
                    }
                ],
                ticker_subscribers=[
                    {
                        "owner_id": "owner",
                        "stream": "ticker",
                        "source": "risk-service",
                    }
                ],
            )
        ],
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

    ensure_result = await bootstrapper.ensure_subscription(
        "owner", "ES", None, source="risk-service", streams={"ticker"}
    )
    assert ensure_result.success

    release_result = await bootstrapper.release_subscription(
        "owner", "ES", None, source="risk-service", streams=frozenset()
    )

    assert not release_result.success
    assert release_result.attempts == 2
    assert isinstance(release_result.error, MarketDataServiceUnavailable)
    assert release_result.enabled_streams == frozenset({"ticker"})
    assert release_result.subscribers and release_result.subscribers[0]["owner_id"] == "owner"
    assert release_result.subscribers[0]["stream"] == "ticker"
    assert bootstrapper._subscriptions  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_release_subscription_treats_missing_remote_as_success() -> None:
    client = StubMarketDataClient(
        start_behaviour=[
            MarketDataSubscriptionResponse(subscription_id="ES-sub", status="created")
        ],
        stop_behaviour=[
            MarketDataServiceResponseError(404, "subscription missing"),
        ],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=1, initial_delay=0.0, backoff_multiplier=1.0),
    )

    ensure_result = await bootstrapper.ensure_subscription(
        "owner", "ES", None, source="risk-service", streams={"dom"}
    )
    assert ensure_result.success

    release_result = await bootstrapper.release_subscription(
        "owner", "ES", None, source="risk-service", streams=frozenset()
    )

    assert release_result.success
    assert release_result.subscription_id == "ES-sub"
    assert release_result.attempts == 1
    assert release_result.enabled_streams == frozenset()
    assert bootstrapper._subscriptions == {}  # type: ignore[attr-defined]
    stop_payload = client.last_stop_payloads[-1]
    assert stop_payload["symbol"] == "ES"
    assert stop_payload["owner_id"] == "owner"
    assert stop_payload["source"] == "risk-service"


@pytest.mark.anyio
async def test_release_subscription_disables_only_cancelled_streams() -> None:
    client = StubMarketDataClient(
        start_behaviour=[
            MarketDataSubscriptionResponse(
                subscription_id="ES-sub",
                status="created",
                enable_dom=True,
                enable_ticker=True,
                enable_bars=False,
            )
        ],
        stop_behaviour=[
            MarketDataSubscriptionStopResponse(
                subscription=MarketDataSubscriptionStatus(
                    subscription_id="ES-sub",
                    symbol="ES",
                    enable_dom=True,
                    enable_ticker=False,
                    enable_bars=False,
                )
            )
        ],
    )
    bootstrapper = MarketDataSubscriptionBootstrapper(
        "http://example.com",
        client=client,
        retry_policy=RetryPolicy(max_attempts=1, initial_delay=0.0, backoff_multiplier=1.0),
    )

    ensure_result = await bootstrapper.ensure_subscription(
        "owner", "ES", None, source="risk-service", streams={"dom", "ticker"}
    )
    assert ensure_result.success

    second_result = await bootstrapper.ensure_subscription(
        "owner", "ES", None, source="risk-service", streams={"dom", "ticker"}
    )
    assert second_result.success

    release_result = await bootstrapper.release_subscription(
        "owner", "ES", None, source="risk-service", streams={"dom"}
    )

    assert release_result.success
    assert release_result.enabled_streams == frozenset({"dom"})
    stop_payload = client.last_stop_payloads[-1]
    assert stop_payload == {
        "subscription_id": "ES-sub",
        "symbol": "ES",
        "owner_id": "owner",
        "source": "risk-service",
        "enable_ticker": False,
    }
