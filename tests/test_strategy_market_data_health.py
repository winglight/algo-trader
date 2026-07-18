from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.market_data.api import MarketDataServiceClient
from src.strategy.resources import (
    StrategyMarketDataCoordinator,
    StrategySubscriptionDemand,
    _infer_timeframe_from_subscription_payload,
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
async def test_market_data_ready_accepts_ok_status_with_degraded_streams() -> None:
    coordinator = StrategyMarketDataCoordinator(
        SimpleNamespace(_client=None),
        owner_id="strategy-service",
        throttles={},
    )
    coordinator._reconciliation_client = _Client(
        {
            "status": "ok",
            "dependencies": {
                "provider": True,
                "indexer": True,
                "ib": True,
                "streams": False,
            },
            "upstream": {
                "ib_connection_required": True,
                "stale_stream_count": 2,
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


def test_infer_timeframe_from_subscription_payload_uses_attachment_metadata() -> None:
    config = SimpleNamespace(
        timeframe=None,
        metadata={},
        subscription_id="MES",
        channels=None,
        streams=None,
        subscribers=[],
        bar_subscribers=[
            {
                "owner_id": "strategy-service",
                "source": "OrbBreakout",
                "attachments": [
                    {
                        "metadata": {
                            "bar_timeframe": "bar_1m",
                        }
                    }
                ],
            }
        ],
    )

    assert _infer_timeframe_from_subscription_payload(config, "MES") == "bar_1m"


def test_infer_timeframe_from_subscription_payload_uses_subscription_id_suffix() -> None:
    config = SimpleNamespace(
        timeframe=None,
        metadata={},
        subscription_id="MES|bar_30m",
        channels=None,
        streams=None,
        subscribers=[],
        bar_subscribers=[],
    )

    assert _infer_timeframe_from_subscription_payload(config, "MES") == "bar_30m"


@pytest.mark.asyncio
async def test_reconcile_once_splits_shared_symbol_subscription_by_subscriber_timeframe() -> None:
    class _FakeClient(MarketDataServiceClient):
        async def list_subscriptions(self):  # type: ignore[override]
            return [
                SimpleNamespace(
                    symbol="MES",
                    timeframe=None,
                    metadata={},
                    channels=None,
                    streams=None,
                    symbol_state=None,
                    dom_subscribers=[],
                    ticker_subscribers=[],
                    subscribers=[],
                    bar_subscribers=[
                        {
                            "owner_id": "strategy-service",
                            "source": "OrbBreakout",
                            "timeframe": "bar_1m",
                            "subscribed_at": "2026-05-01T04:05:21+00:00",
                        },
                        {
                            "owner_id": "strategy-service",
                            "source": "Mrs",
                            "timeframe": "bar_5m",
                            "subscribed_at": "2026-05-01T04:05:21+00:00",
                        },
                        {
                            "owner_id": "strategy-service",
                            "source": "Brr",
                            "timeframe": "bar_30m",
                            "subscribed_at": "2026-05-01T04:05:21+00:00",
                        },
                    ],
                )
            ]

    coordinator = StrategyMarketDataCoordinator(
        SimpleNamespace(_client=None),
        owner_id="strategy-service",
        throttles={},
    )
    coordinator._reconciliation_client = object.__new__(_FakeClient)

    demands = {
        "OrbBreakout": StrategySubscriptionDemand(
            symbol="MES", timeframe="bar_1m", streams=frozenset({"bar"})
        ),
        "Mrs": StrategySubscriptionDemand(
            symbol="MES", timeframe="bar_5m", streams=frozenset({"bar"})
        ),
        "Brr": StrategySubscriptionDemand(
            symbol="MES", timeframe="bar_30m", streams=frozenset({"bar"})
        ),
    }
    for strategy_id, demand in demands.items():
        coordinator._strategy_targets[strategy_id] = {
            (demand.symbol, demand.timeframe): demand
        }
        coordinator._subscription_counts[(demand.symbol, demand.timeframe)] = (
            StrategyMarketDataCoordinator._SubscriptionState(
                total=1,
                stream_counts=Counter({"bar": 1}),
                active_streams=frozenset({"bar"}),
                subscription_id="MES",
            )
        )

    await coordinator._reconcile_once()

    for strategy_id in demands:
        health = await coordinator.get_subscription_health(strategy_id)
        assert health["missing_streams"] == []
