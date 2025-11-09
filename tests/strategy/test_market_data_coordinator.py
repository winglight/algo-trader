import asyncio
from datetime import datetime, timezone

import pytest

from typing import Mapping

from src.common.market_data.bootstrap import SubscriptionEnsureResult
from src.common.market_data.metrics import SubscriptionHealthMetrics
from src.server.market_data import (
    MarketDataServiceClient,
    MarketDataServiceUnavailable,
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStartRequest,
)
from src.strategy.resources import (
    StrategyMarketDataCoordinator,
    StrategySubscriptionDemand,
)
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategies.dom import DOMSubscriptionStrategy
from tests.common.market_data import build_subscription_response


class DummyMarketDataClient(MarketDataServiceClient):
    def __init__(self, configs: list[MarketDataSubscriptionConfig] | None = None) -> None:
        super().__init__("http://example.com")
        self._configs = configs or []
        self.started: list[MarketDataSubscriptionResponse] = []

    def update_configs(self, configs: list[MarketDataSubscriptionConfig]) -> None:
        self._configs = list(configs)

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
            symbol_state=None,
        )
        response = build_subscription_response(
            subscription_id=response.subscription_id,
            symbol=request.get("symbol", "ES"),
            status=response.status,
            historical_bars=[],
        )
        self.started.append(response)
        return response


class DummyBootstrapper:
    def __init__(self, client: DummyMarketDataClient) -> None:
        self._client = client
        self._subscribers: dict[tuple[str, str | None], dict[str, list[dict[str, str]]]] = {}

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,
        *,
        source,
        streams,
        metadata=None,
        channels=None,
    ) -> SubscriptionEnsureResult:
        key = (symbol, timeframe)
        bucket = self._subscribers.setdefault(
            key,
            {"dom": [], "ticker": [], "bar": []},
        )
        enabled_streams = frozenset(streams)
        strategy_id = None
        if isinstance(metadata, Mapping):
            strategy_id = metadata.get("strategy_id")
        for stream in enabled_streams:
            entry = {"owner_id": owner_id, "source": source, "stream": stream}
            if strategy_id is not None:
                entry["strategy_id"] = strategy_id
            if entry not in bucket[stream]:
                bucket[stream].append(entry)
        return SubscriptionEnsureResult(
            success=True,
            subscription_id="sub-1",
            attempts=1,
            enabled_streams=enabled_streams,
            symbol_state={"symbol": symbol},
            dom_subscribers=list(bucket["dom"]),
            ticker_subscribers=list(bucket["ticker"]),
            bar_subscribers=list(bucket["bar"]),
        )

    async def release_subscription(self, *args, **kwargs):  # pragma: no cover - not used
        raise NotImplementedError


class _RetryingClient(DummyMarketDataClient):
    def __init__(
        self,
        configs: list[MarketDataSubscriptionConfig] | None = None,
        *,
        failures: int = 1,
    ) -> None:
        super().__init__(configs)
        self.failures_remaining = failures

    async def start_subscription(
        self, payload: MarketDataSubscriptionStartRequest | dict
    ) -> MarketDataSubscriptionResponse:
        try:
            response = await super().start_subscription(payload)
        except Exception:  # pragma: no cover - defensive
            raise
        if self.failures_remaining > 0:
            self.failures_remaining -= 1
            raise MarketDataServiceUnavailable("dom stream unavailable")
        return response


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
        timeframe=None,
        dom_subscribers=[],
        ticker_subscribers=[],
        bar_subscribers=[
            {
                "owner_id": "strategy-service",
                "source": "strategy-service",
                "stream": "bar",
            }
        ],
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


@pytest.mark.asyncio
async def test_snapshot_includes_multiple_subscribers() -> None:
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
        streams=frozenset({"dom", "bar"}),
        channels={},
    )

    await coordinator.ensure("alpha", demand, metadata={"strategy_id": "alpha"})
    await coordinator.ensure("beta", demand, metadata={"strategy_id": "beta"})

    snapshot = await coordinator.snapshot_state()
    assert snapshot["subscriptions"], "expected subscription snapshot entries"
    entry = snapshot["subscriptions"][0]
    dom_subs = entry.get("dom_subscribers", [])
    bar_subs = entry.get("bar_subscribers", [])
    assert dom_subs and bar_subs
    assert {sub.get("owner_id") for sub in dom_subs} == {"strategy-service"}
    assert {sub.get("owner_id") for sub in bar_subs} == {"strategy-service"}


@pytest.mark.asyncio
async def test_reconcile_missing_stream_marks_strategy_offline() -> None:
    missing = MarketDataSubscriptionConfig(
        subscription_id="sub-1",
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
        timeframe=None,
        dom_subscribers=[],
        ticker_subscribers=[],
        bar_subscribers=[
            {
                "owner_id": "strategy-service",
                "source": "strategy-service",
                "stream": "bar",
            }
        ],
    )
    client = _RetryingClient([missing])
    bootstrapper = DummyBootstrapper(client)
    metrics = SubscriptionHealthMetrics()
    coordinator = StrategyMarketDataCoordinator(
        bootstrapper,
        owner_id="strategy-service",
        throttles={"dom": 0.5, "bar": 1.0},
        metrics=metrics,
    )

    demand = StrategySubscriptionDemand(
        symbol="ES",
        timeframe=None,
        streams=frozenset({"dom"}),
        channels={},
    )
    await coordinator.ensure("alpha", demand, metadata={"strategy_id": "alpha"})
    coordinator.configure_reconciliation(client=client, interval=0.01)

    await coordinator.reconcile_now()

    assert client.started, "Expected reconciliation to issue a refresh request"
    assert client.failures_remaining == 0

    health = await coordinator.get_subscription_health("alpha")
    assert "dom" in health["missing_streams"]
    assert health["last_failure_at"] is not None

    is_active = await coordinator.ensure_stream_active("alpha", "dom")
    assert is_active is False

    telemetry = DomRuntimeTelemetryService(
        clock=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc)
    )

    class _DummyDomService:
        async def start(self) -> None:  # pragma: no cover - not used
            return None

        async def start_symbol(self, config):  # pragma: no cover - not used
            return None

        async def stop_symbol(self, symbol):  # pragma: no cover - not used
            return None

        def register_listener(self, callback):
            return lambda: None

        def is_running(self) -> bool:
            return True

    strategy = DOMSubscriptionStrategy(name="Alpha", symbol="ES")
    strategy.identifier = 404
    strategy.set_dependencies(
        dom_service=_DummyDomService(),
        runtime_telemetry=telemetry,
        market_data_subscription_health=coordinator.health_facade,
    )
    strategy.active = True
    strategy._dom_subscription_symbol = "ES"
    strategy._dom_subscription_depth_levels = 10
    strategy._telemetry_start_session()

    await strategy._verify_dom_stream_health()

    snapshot = telemetry.snapshot(strategy.identifier)
    assert snapshot["summary"]["is_receiving_data"] is False
    assert snapshot["summary"]["awaiting_data"] is True
    logs = [entry["message"] for entry in snapshot["logs"]]
    assert any("awaiting coordinator refresh" in message for message in logs)

    restored = MarketDataSubscriptionConfig(
        subscription_id="sub-1",
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=True,
        enable_bars=True,
        enable_ticker=False,
        timeframe=None,
        dom_subscribers=[
            {
                "owner_id": "strategy-service",
                "source": "strategy-service",
                "stream": "dom",
            }
        ],
        bar_subscribers=[
            {
                "owner_id": "strategy-service",
                "source": "strategy-service",
                "stream": "bar",
            }
        ],
        ticker_subscribers=[],
    )
    client.update_configs([restored])

    await coordinator.reconcile_now()
    telemetry.record_dom_snapshot(strategy.identifier)
    await strategy._verify_dom_stream_health()

    recovery_snapshot = telemetry.snapshot(strategy.identifier)
    assert recovery_snapshot["summary"]["is_receiving_data"] is True
    assert recovery_snapshot["summary"]["awaiting_data"] is False
    restored_active = await coordinator.ensure_stream_active("alpha", "dom")
    assert restored_active is True
