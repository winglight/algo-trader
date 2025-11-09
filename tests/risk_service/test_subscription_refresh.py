import asyncio

import pytest

from src.common.market_data.bootstrap import (
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
from src.risk.models import RiskRule
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.server.market_data import MarketDataServiceUnavailable


class SlowBootstrapper:
    def __init__(self) -> None:
        self.ensure_called = asyncio.Event()
        self._resume = asyncio.Event()
        self.sources: list[str] = []
        self.throttle_args: list[object] = []
        self.stream_sets: list[frozenset[str]] = []
        self.release_sources: list[str] = []
        self.release_streams: list[frozenset[str]] = []

    async def ensure_subscription(
        self,
        owner_id,
        symbol,
        timeframe,
        throttles,
        *,
        source,
        streams,
        channels=None,
        metadata=None,
    ) -> SubscriptionEnsureResult:
        self.ensure_called.set()
        self.sources.append(source)
        self.throttle_args.append(throttles)
        self.stream_sets.append(frozenset(streams))
        await self._resume.wait()
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=f"{symbol}:{timeframe or 'none'}",
            attempts=1,
            enabled_streams=frozenset(streams),
            symbol_state={"symbol": symbol, "source": source},
            subscribers=[
                {
                    "owner_id": source,
                    "source": source,
                    "streams": sorted(streams),
                }
            ],
            ticker_subscribers=[{"owner_id": source, "source": source}],
        )

    async def release_subscription(
        self,
        owner_id,
        symbol,
        timeframe,
        *,
        source,
        streams=None,
        throttles=None,
        channels=None,
        metadata=None,
    ) -> SubscriptionReleaseResult:
        self.release_sources.append(source)
        self.release_streams.append(frozenset(streams or []))
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=None,
            attempts=1,
            enabled_streams=frozenset(streams or []),
            symbol_state={"symbol": symbol, "source": source},
            subscribers=[{"owner_id": source, "source": source}],
        )

    def resume(self) -> None:
        self._resume.set()


class FailingBootstrapper:
    def __init__(self) -> None:
        self.ensure_calls = 0
        self.sources: list[str] = []
        self.throttle_args: list[object] = []
        self.stream_sets: list[frozenset[str]] = []

    async def ensure_subscription(
        self,
        owner_id,
        symbol,
        timeframe,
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
        self.stream_sets.append(frozenset(streams))
        raise MarketDataServiceUnavailable("service unavailable")

    async def release_subscription(
        self,
        owner_id,
        symbol,
        timeframe,
        *,
        source,
        streams=None,
        throttles=None,
        channels=None,
        metadata=None,
    ) -> SubscriptionReleaseResult:
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=None,
            attempts=1,
            enabled_streams=frozenset(streams or []),
        )


@pytest.mark.asyncio
async def test_rule_update_does_not_wait_for_slow_subscription():
    settings = RiskServiceSettings(market_data_retry_interval_seconds=0.01)
    service = RiskService(settings=settings)
    helper = SlowBootstrapper()
    service.configure_market_data_helper(helper, owner_id="risk-service")

    rule = RiskRule(id="slow", symbol="ES")

    result = await asyncio.wait_for(service.upsert_rule(rule), timeout=0.1)
    assert result.id == "slow"
    await asyncio.wait_for(helper.ensure_called.wait(), timeout=0.1)
    assert helper.sources == ["risk-service"]
    assert helper.throttle_args == [None]
    assert helper.stream_sets
    assert helper.stream_sets[0] == frozenset({"ticker"})

    helper.resume()

    def _has_subscription() -> bool:
        entry = service._active_rule_subscriptions.get(("ES", None))
        return bool(entry and entry.rule_ids)

    await asyncio.wait_for(_wait_for_condition(_has_subscription), timeout=0.5)
    entry = service._active_rule_subscriptions.get(("ES", None))
    assert entry is not None
    assert entry.rule_ids == {"slow"}
    assert entry.symbol_state == {"symbol": "ES", "source": "risk-service"}
    assert entry.subscribers and entry.subscribers[0]["owner_id"] == "risk-service"
    assert entry.subscribers[0]["source"] == "risk-service"
    assert entry.ticker_subscribers and entry.ticker_subscribers[0]["owner_id"] == "risk-service"
    assert entry.ticker_subscribers[0]["source"] == "risk-service"

    await service.shutdown()


@pytest.mark.asyncio
async def test_rule_update_suppresses_service_unavailable_error_and_retries():
    settings = RiskServiceSettings(market_data_retry_interval_seconds=0.01)
    service = RiskService(settings=settings)
    helper = FailingBootstrapper()
    service.configure_market_data_helper(helper, owner_id="risk-service")

    rule = RiskRule(id="fail", symbol="CL")

    result = await service.upsert_rule(rule)
    assert result.id == "fail"

    def _failure_recorded() -> bool:
        metrics = service.service_health_metrics()
        return metrics.get("failures", 0) >= 1

    await asyncio.wait_for(_wait_for_condition(_failure_recorded), timeout=0.5)
    assert helper.ensure_calls >= 1
    assert helper.sources and helper.sources[0] == "risk-service"
    assert helper.throttle_args and helper.throttle_args[0] is None
    assert helper.stream_sets and helper.stream_sets[0] == frozenset({"ticker"})
    refresh_task = service._subscription_refresh_task
    assert refresh_task is not None and not refresh_task.done()

    def _retry_recorded() -> bool:
        metrics = service.service_health_metrics()
        return metrics.get("retries", 0) >= 1

    await asyncio.wait_for(_wait_for_condition(_retry_recorded), timeout=0.5)

    await service.shutdown()


async def _wait_for_condition(predicate, *, interval: float = 0.01) -> None:
    while not predicate():
        await asyncio.sleep(interval)
