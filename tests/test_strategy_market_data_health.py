from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.strategy.resources import (
    StrategyMarketDataCoordinator,
    StrategySubscriptionDemand,
)


class _Client:
    def __init__(self, payload):
        self._payload = payload

    async def healthz(self):
        return self._payload


@pytest.mark.asyncio
async def test_market_data_ready_accepts_stream_only_degradation() -> None:
    coordinator = StrategyMarketDataCoordinator(
        SimpleNamespace(_client=None),
        owner_id="strategy-service",
        throttles={},
    )
    coordinator._reconciliation_client = _Client(
        {
            "status": "degraded",
            "dependencies": {
                "provider": True,
                "indexer": True,
                "ib": True,
                "streams": False,
            },
            "upstream": {
                "ib_connection_required": True,
                "stale_stream_count": 1,
            },
            "stream_status": "degraded",
        }
    )

    ready, reason = await coordinator.market_data_ready("test-strategy")

    assert ready is True
    assert reason is None


@pytest.mark.asyncio
async def test_ensure_stream_active_rejects_stale_bar_activity() -> None:
    coordinator = StrategyMarketDataCoordinator(
        SimpleNamespace(_client=None),
        owner_id="strategy-service",
        throttles={},
    )
    strategy_id = "5Momentum"
    demand = StrategySubscriptionDemand(
        symbol="MNQ",
        timeframe="bar_5m",
        streams=frozenset({"bar"}),
    )
    coordinator._strategy_targets[strategy_id] = {("MNQ", "bar_5m"): demand}
    state = StrategyMarketDataCoordinator._SubscriptionState(
        total=1,
        active_streams=frozenset({"bar"}),
        bar_subscribers=[
            {
                "owner_id": "strategy-service::bars::5Momentum",
                "source": "5Momentum",
                "pushed_at": (
                    datetime.now(timezone.utc) - timedelta(minutes=15)
                ).isoformat(),
            }
        ],
    )
    coordinator._subscription_counts[("MNQ", "bar_5m")] = state

    is_active = await coordinator.ensure_stream_active(
        strategy_id,
        "bar",
        120.0,
    )
    health = await coordinator.get_subscription_health(strategy_id)

    assert is_active is False
    assert health["missing_streams"] == ["bar"]
    assert health["last_failure_reason"] == "bar_stream_stale"


@pytest.mark.asyncio
async def test_ensure_stream_active_accepts_recent_bar_activity_and_clears_failure() -> None:
    coordinator = StrategyMarketDataCoordinator(
        SimpleNamespace(_client=None),
        owner_id="strategy-service",
        throttles={},
    )
    strategy_id = "Mrs"
    demand = StrategySubscriptionDemand(
        symbol="MNQ",
        timeframe="bar_5m",
        streams=frozenset({"bar"}),
    )
    coordinator._strategy_targets[strategy_id] = {("MNQ", "bar_5m"): demand}
    coordinator._strategy_health[strategy_id] = StrategyMarketDataCoordinator._StrategyHealth(
        missing_streams={"bar"},
        last_failure_reason="bar_stream_stale",
    )
    state = StrategyMarketDataCoordinator._SubscriptionState(
        total=1,
        active_streams=frozenset({"bar"}),
        bar_subscribers=[
            {
                "owner_id": "strategy-service::bars::Mrs",
                "source": "Mrs",
                "pushed_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=30)
                ).isoformat(),
            }
        ],
    )
    coordinator._subscription_counts[("MNQ", "bar_5m")] = state

    is_active = await coordinator.ensure_stream_active(
        strategy_id,
        "bar",
        120.0,
    )
    health = await coordinator.get_subscription_health(strategy_id)

    assert is_active is True
    assert health["missing_streams"] == []
    assert health["last_failure_reason"] is None
