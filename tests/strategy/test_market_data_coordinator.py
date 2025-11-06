import asyncio

import pytest

from src.common.market_data.bootstrap import SubscriptionEnsureResult
from src.common.market_data.metrics import SubscriptionHealthMetrics
from src.server.market_data import (
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
    MarketDataServiceClient,
)
from src.strategy.resources import (
    StrategyMarketDataCoordinator,
    StrategySubscriptionDemand,
)


class DummyMarketDataClient(MarketDataServiceClient):
    def __init__(self, configs: list[MarketDataSubscriptionConfig] | None = None) -> None:
        super().__init__("http://example.com")
        self._configs = configs or []
        self.started: list[MarketDataSubscriptionResponse] = []

    async def list_subscriptions(self) -> list[MarketDataSubscriptionConfig]:
        return list(self._configs)

    async def start_subscription(
        self, payload: MarketDataSubscriptionStartRequest | dict
    ) -> MarketDataSubscriptionResponse:
        if isinstance(payload, MarketDataSubscriptionStartRequest):
            request = payload.to_payload()
        else:
            request = dict(payload)
        response = MarketDataSubscriptionResponse(
            subscription_id=request.get("subscription_id") or "sub-1",
            status="ok",
            historical_bars=[],
            latest_bar=None,
            latest_dom=None,
            latest_ticker=None,
        )
        self.started.append(response)
        return response


class DummyBootstrapper:
    def __init__(self, client: DummyMarketDataClient) -> None:
        self._client = client

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,
        *,
        streams,
        metadata,
        channels,
    ) -> SubscriptionEnsureResult:
        return SubscriptionEnsureResult(
            success=True,
            subscription_id="sub-1",
            attempts=1,
            enabled_streams=frozenset(streams),
        )

    async def release_subscription(self, *args, **kwargs):  # pragma: no cover - not used
        raise NotImplementedError


@pytest.mark.asyncio
async def test_reconcile_missing_stream_triggers_refresh() -> None:
    config = MarketDataSubscriptionConfig(
        subscription_id="sub-1",
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        metadata={"owner_id": "strategy-service", "timeframe": "bar_1m"},
    )
    client = DummyMarketDataClient([config])
    bootstrapper = DummyBootstrapper(client)
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="strategy-service",
        throttles={"dom": 0.5, "bar": 1.0},
        metrics=SubscriptionHealthMetrics(),
    )

    demand = StrategySubscriptionDemand(
        symbol="ES",
        timeframe=None,
        streams=frozenset({"dom", "bar"}),
        channels={},
    )
    await coordinator.ensure("alpha", demand, metadata={"strategy_id": "alpha"})
    coordinator.configure_reconciliation(client=client, interval=0.01)

    await coordinator.reconcile_now()

    assert client.started, "Expected reconciliation to trigger a refresh"
    health = await coordinator.get_subscription_health("alpha")
    assert "dom" in health["missing_streams"]
    assert health["last_refresh_at"] is not None


@pytest.mark.asyncio
async def test_refresh_subscription_updates_health() -> None:
    client = DummyMarketDataClient([])
    bootstrapper = DummyBootstrapper(client)
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="strategy-service",
        throttles={"dom": 0.1, "bar": 1.0},
        metrics=SubscriptionHealthMetrics(),
    )

    demand = StrategySubscriptionDemand(
        symbol="ES",
        timeframe="1m",
        streams=frozenset({"dom"}),
        channels={},
    )
    await coordinator.ensure("beta", demand, metadata={"strategy_id": "beta"})

    refreshed = await coordinator.refresh_subscription("beta")
    assert refreshed is True
    assert client.started, "Expected refresh to issue a start request"

    health = await coordinator.get_subscription_health("beta")
    assert health["missing_streams"] == []
    assert health["last_refresh_at"] is not None
    assert health["last_success_at"] is not None


@pytest.mark.asyncio
async def test_retry_attempt_updates_health_metadata() -> None:
    client = DummyMarketDataClient([])
    bootstrapper = DummyBootstrapper(client)
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="strategy-service",
        throttles={"dom": 0.1},
        metrics=SubscriptionHealthMetrics(),
    )

    demand = StrategySubscriptionDemand(
        symbol="ES",
        timeframe=None,
        streams=frozenset({"dom"}),
        channels={},
    )
    await coordinator.ensure("gamma", demand, metadata={"strategy_id": "gamma"})

    coordinator.record_retry_attempt("gamma")
    await asyncio.sleep(0)

    health = await coordinator.get_subscription_health("gamma")
    assert health["last_retry_at"] is not None
