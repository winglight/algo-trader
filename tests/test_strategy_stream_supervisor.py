import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.strategy.resources import StrategySubscriptionDemand
from src.strategy_service.stream_supervisor import StrategyStreamSupervisor


@pytest.mark.asyncio
async def test_stream_supervisor_triggers_listener_recovery():
    now = datetime.now(timezone.utc)
    stale_time = (now - timedelta(seconds=600)).isoformat()

    strategy = SimpleNamespace(name="TestStrategy", active=True, strategy_type=None)

    telemetry = MagicMock()
    telemetry.snapshot_all.return_value = {
        "TestStrategy": {
            "summary": {"data_label": "Candle", "runtime_seconds": 900},
            "data_push": {"last_data_timestamp": stale_time},
        }
    }

    coordinator = MagicMock()
    coordinator.snapshot_state = AsyncMock(return_value={})

    resources = MagicMock()
    resources.subscription_coordinator = coordinator
    resources.runtime_telemetry = telemetry
    resources.manager.iter_strategies.return_value = [strategy]
    resources.derive_subscription_targets.return_value = (
        StrategySubscriptionDemand(
            symbol="ES",
            timeframe="bar_1m",
            streams=frozenset({"bar"}),
            channels={},
        ),
    )

    runner = MagicMock()
    runner.recover_strategy_streams = AsyncMock(return_value=True)

    supervisor = StrategyStreamSupervisor(
        resources,
        runner,
        interval_seconds=1.0,
        inactivity_threshold_seconds=60.0,
        recovery_max_attempts=3,
    )

    await supervisor._check_once()

    runner.recover_strategy_streams.assert_awaited_once()
