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
        self.metadata_calls: list[dict] = []

    async def ensure_subscription(
        self,
        owner_id,
        symbol,
        timeframe,
        throttles,
        *,
        source,
        streams,
        metadata=None,
    ) -> SubscriptionEnsureResult:
        self.ensure_called.set()
        self.metadata_calls.append(dict(metadata or {}))
        await self._resume.wait()
        return SubscriptionEnsureResult(
            success=True,
            subscription_id=f"{symbol}:{timeframe or 'none'}",
            attempts=1,
            enabled_streams=frozenset(streams),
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
        metadata=None,
    ) -> SubscriptionReleaseResult:
        return SubscriptionReleaseResult(
            success=True,
            subscription_id=None,
            attempts=1,
            enabled_streams=frozenset(streams or []),
        )

    def resume(self) -> None:
        self._resume.set()


class FailingBootstrapper:
    def __init__(self) -> None:
        self.ensure_calls = 0
        self.metadata_calls: list[dict] = []

    async def ensure_subscription(
        self,
        owner_id,
        symbol,
        timeframe,
        throttles,
        *,
        source,
        streams,
        metadata=None,
    ) -> SubscriptionEnsureResult:
        self.ensure_calls += 1
        self.metadata_calls.append(dict(metadata or {}))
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
    assert helper.metadata_calls
    metadata = helper.metadata_calls[0]
    stream_block = None
    for key in ("bar", "bars", "ticker", "dom"):
        candidate = metadata.get(key)
        if isinstance(candidate, dict):
            stream_block = candidate
            break
    assert isinstance(stream_block, dict)
    subscribers = stream_block.get("subscribers")
    assert isinstance(subscribers, list) and subscribers
    first_subscriber = subscribers[0]
    assert first_subscriber.get("rules") == ["slow"]
    assert first_subscriber.get("metadata", {}).get("rules") == "slow"
    assert stream_block.get("name") == "Risk Service Rules"
    assert stream_block.get("timestamp")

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
    assert helper.metadata_calls
    first_call = helper.metadata_calls[0]
    stream_block = None
    for key in ("bar", "bars", "ticker", "dom"):
        candidate = first_call.get(key)
        if isinstance(candidate, dict):
            stream_block = candidate
            break
    assert isinstance(stream_block, dict)
    subscribers = stream_block.get("subscribers")
    assert isinstance(subscribers, list) and subscribers
    assert subscribers[0].get("metadata", {}).get("rules") == "fail"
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
