from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.strategy_spec_service.service import StrategySpecService


def test_subscription_recovery_interval_uses_shortest_bar_timeframe() -> None:
    interval = StrategySpecService._market_data_subscription_recovery_interval_seconds(
        {
            "deployment_id": 1,
            "subscription_bindings": [
                {"stream": "bars", "timeframe": "bar_15m"},
                {"stream": "bars", "timeframe": "5m"},
                {"stream": "latest_price"},
            ],
        }
    )

    assert interval == 180.0


@pytest.mark.asyncio
async def test_subscription_recovery_queue_is_throttled_by_timeframe() -> None:
    service = StrategySpecService(market_data_client=object())
    calls: list[int] = []

    async def _recover(deployment_id: int) -> None:
        calls.append(deployment_id)

    service._recover_missing_market_data_subscriptions = _recover  # type: ignore[method-assign]
    deployment = {
        "deployment_id": 7,
        "subscription_bindings": [{"stream": "bars", "timeframe": "5m"}],
    }

    assert service._queue_market_data_subscription_recovery(deployment) is True
    await asyncio.sleep(0)
    assert service._queue_market_data_subscription_recovery(deployment) is False

    assert calls == [7]


def test_bar_update_is_not_due_before_own_timeframe() -> None:
    reference = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "timeframe": "1h"},
            reference_at=reference,
            now=reference + timedelta(minutes=47),
        )
        is False
    )


def test_bar_update_is_due_after_own_timeframe() -> None:
    reference = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    assert (
        StrategySpecService._bar_binding_update_due(
            {"stream": "bars", "timeframe": "bar_5m"},
            reference_at=reference,
            now=reference + timedelta(minutes=5, seconds=1),
        )
        is True
    )


def test_present_but_stale_subscription_is_not_current() -> None:
    service = StrategySpecService(market_data_client=object())
    pushed_at = datetime.now(timezone.utc) - timedelta(minutes=7)
    deployment = {
        "deployment_id": 8,
        "subscription_bindings": [
            {"subscriptionId": "MNQ|bar_5m", "stream": "bars", "timeframe": "5m"}
        ],
    }
    snapshots = {
        "MNQ|bar_5m": {
            "bar_subscribers": [
                {
                    "owner_id": "spec-deployment:8",
                    "pushed_at": pushed_at.isoformat(),
                }
            ]
        }
    }

    assert (
        service._deployment_market_data_subscriptions_present(
            deployment,
            snapshots=snapshots,
        )
        is True
    )
    assert (
        service._deployment_market_data_subscriptions_current(
            deployment,
            snapshots=snapshots,
        )
        is False
    )
