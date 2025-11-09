import asyncio
from dataclasses import dataclass

import pytest

from src.common.market_data.bootstrap import (
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
from src.risk.engine import RiskEngine
from src.risk.models import RiskRule
from src.risk_service.application import create_app as create_risk_app
from src.risk_service.config import RiskServiceSettings
from src.risk_service.resources import RiskServiceResources
from src.risk_service.state import RiskStateStore
from src.server.market_data import MarketDataServiceUnavailable
from src.strategy.base import BaseStrategy
from src.strategy.registry import StrategyConfigModel
from src.strategy.resources import StrategyServiceResources
from src.strategy_service.application import create_app as create_strategy_app
from src.strategy_service.config import StrategyServiceSettings


class FlakyBootstrapper:
    """Test bootstrapper that simulates transient market data failures."""

    def __init__(self, *, failure_mode: str = "exception") -> None:
        self.available = False
        self.failure_mode = failure_mode
        self.ensure_calls: int = 0
        self._subscriptions: dict[tuple[str, str | None], str] = {}
        self._stream_sets: dict[tuple[str, str | None], frozenset[str]] = {}
        self.release_calls: int = 0
        self.sources: list[str] = []
        self.throttle_args: list[object] = []
        self.stream_sets: list[frozenset[str]] = []
        self.release_sources: list[str] = []
        self.release_streams: list[frozenset[str]] = []

    def set_base_url_resolver(self, resolver):  # pragma: no cover - test helper hook
        self._resolver = resolver  # type: ignore[attr-defined]

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles,
        *,
        source,
        streams,
        channels=None,
        metadata=None,
    ) -> SubscriptionEnsureResult:
        self.ensure_calls += 1
        self.sources.append(source)
        self.throttle_args.append(throttles)
        if not self.available:
            if self.failure_mode == "result":
                return SubscriptionEnsureResult(
                    success=False,
                    subscription_id=None,
                    attempts=self.ensure_calls,
                    error=RuntimeError("market data offline"),
                    enabled_streams=frozenset(),
                )
            raise MarketDataServiceUnavailable("market data service is unavailable")
        subscription_id = f"{symbol}:{timeframe or 'none'}"
        self._subscriptions[(symbol, timeframe)] = subscription_id
        stream_set = frozenset(streams)
        self._stream_sets[(symbol, timeframe)] = stream_set
        self.stream_sets.append(stream_set)
        return SubscriptionEnsureResult(
            True,
            subscription_id,
            self.ensure_calls,
            enabled_streams=stream_set,
            symbol_state={"symbol": symbol, "source": source},
            subscribers=[{"owner_id": source, "streams": sorted(stream_set)}],
            ticker_subscribers=[{"owner_id": source}],
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source,
        streams=None,
        throttles=None,
        channels=None,
    ) -> SubscriptionReleaseResult:
        self.release_calls += 1
        self.release_sources.append(source)
        subscription_id = self._subscriptions.get((symbol, timeframe))
        stream_set = frozenset(streams or self._stream_sets.get((symbol, timeframe), frozenset()))
        self.release_streams.append(stream_set)
        return SubscriptionReleaseResult(
            True,
            subscription_id,
            1,
            enabled_streams=stream_set,
            symbol_state={"symbol": symbol, "source": source},
            subscribers=[{"owner_id": source}],
        )


class StubRiskRepository:
    def __init__(self, rules):
        self._rules = list(rules)

    async def list_rules(self):
        return list(self._rules)


@dataclass
class DummyStrategy(BaseStrategy):
    symbol: str = "ES"
    interval: str = "1m"


async def wait_for(predicate, *, timeout: float = 2.0) -> None:
    async def _poll():
        while True:
            if predicate():
                return
            await asyncio.sleep(0.05)

    await asyncio.wait_for(_poll(), timeout)


@pytest.mark.anyio(backend="asyncio")
async def test_risk_service_recovers_after_market_data_outage(anyio_backend) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Risk service recovery test requires asyncio backend")
    bootstrapper = FlakyBootstrapper()
    resources = RiskServiceResources(
        engine=RiskEngine(),
        state_store=RiskStateStore(),
        market_data_helper=bootstrapper,
        repository=StubRiskRepository(
            [RiskRule(id="risk-1", symbol="ES", atr_params={"timeframe": "1m"})]
        ),
    )
    settings = RiskServiceSettings(
        service_discovery_enabled=False,
        service_registry_enabled=False,
        market_data_rest_instruments=(("ES", "1m"),),
    )
    app = create_risk_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        risk_service = app.state.risk_service
        assert risk_service._active_rule_subscriptions == {}
        bootstrapper.available = True
        await wait_for(lambda: risk_service._active_rule_subscriptions != {})
        assert ("ES", "bar_1m") in risk_service._active_rule_subscriptions
        entry = risk_service._active_rule_subscriptions.get(("ES", "bar_1m"))
        assert entry is not None
        assert entry.rule_ids == {"risk-1"}
        assert entry.symbol_state == {"symbol": "ES", "source": "risk-service"}
        assert entry.subscribers and entry.subscribers[0]["owner_id"] == "risk-service"
        assert bootstrapper.sources and bootstrapper.sources[0] == "risk-service"
        assert bootstrapper.throttle_args and bootstrapper.throttle_args[0] is None
        assert bootstrapper.stream_sets and bootstrapper.stream_sets[0] == frozenset({"ticker"})
        assert bootstrapper.ensure_calls >= 2


@pytest.mark.anyio(backend="asyncio")
async def test_strategy_service_recovers_after_market_data_outage(anyio_backend) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Strategy service recovery test requires asyncio backend")
    bootstrapper = FlakyBootstrapper(failure_mode="result")
    resources = StrategyServiceResources(market_data_bootstrapper=bootstrapper)
    resources.market_data_throttles = {"dom": 0.1}

    strategy = DummyStrategy(name="alpha")
    resources.manager.register(strategy, auto_start=False)
    resources._strategy_configs["alpha"] = StrategyConfigModel(
        strategy_id="alpha",
        strategy_type="dom_structure",
        title="Alpha",
        primary_symbol="ES",
        strategy_origin="external",
    )

    settings = StrategyServiceSettings(
        service_discovery_enabled=False,
        service_registry_enabled=False,
        orders_service_base_url="http://orders.test",
    )
    app = create_strategy_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        coordinator = resources.subscription_coordinator
        assert coordinator is not None
        assert coordinator._subscription_counts == {}
        bootstrapper.available = True
        await wait_for(lambda: coordinator._subscription_counts != {})
        key = ("ES", "bar_1m")
        state = coordinator._subscription_counts.get(key)
        assert state is not None
        assert state.total == 1
        assert bootstrapper.ensure_calls >= 2

    assert bootstrapper.release_calls >= 1
