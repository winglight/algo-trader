import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.strategy.resources import StrategySubscriptionDemand
from strategy_service import stream_supervisor as stream_supervisor_module
from strategy_service.stream_supervisor import RecoveryState, StrategyStreamSupervisor


@pytest.fixture(autouse=True)
def _market_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stream_supervisor_module, "is_market_open", lambda *_, **__: True)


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
    state = supervisor._states[strategy.name]
    assert state.attempts == 0


@pytest.mark.asyncio
async def test_stream_supervisor_skips_recovery_when_market_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stream_supervisor_module, "is_market_open", lambda *_, **__: False)
    now = datetime.now(timezone.utc)
    stale_time = (now - timedelta(seconds=600)).isoformat()

    strategy = SimpleNamespace(name="ClosedMarketStrategy", active=True, strategy_type=None)

    telemetry = MagicMock()
    telemetry.snapshot_all.return_value = {
        "ClosedMarketStrategy": {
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
            symbol="MNQ",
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

    runner.recover_strategy_streams.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_supervisor_restart_request_failure_falls_back_to_listener_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    class _FailingRestartClient:
        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            pass

        async def __aenter__(self) -> "_FailingRestartClient":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001, ANN201
            return False

        async def post(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise RuntimeError("connect failed")

    monkeypatch.setattr(stream_supervisor_module.httpx, "AsyncClient", _FailingRestartClient)
    supervisor._states[strategy.name] = RecoveryState(
        attempts=3,
        first_failure_at=now - timedelta(seconds=900),
    )

    await supervisor._check_once()

    state = supervisor._states[strategy.name]
    runner.recover_strategy_streams.assert_awaited_once()
    assert state.restart_requested_at is None
    assert state.restart_request_failed_at is None


@pytest.mark.asyncio
async def test_stream_supervisor_reensure_subscription_forces_release_then_ensure() -> None:
    strategy = SimpleNamespace(name="TestStrategy", active=True, strategy_type=None)
    telemetry = MagicMock()
    coordinator = MagicMock()
    coordinator.release_strategy_subscription = AsyncMock(return_value=True)
    outcome = SimpleNamespace(success=True)
    coordinator.ensure = AsyncMock(return_value=outcome)

    resources = MagicMock()
    resources.subscription_coordinator = coordinator
    resources.runtime_telemetry = telemetry
    resources._strategy_metadata_payload.return_value = {}
    resources.derive_subscription_targets.return_value = (
        StrategySubscriptionDemand(
            symbol="ES",
            timeframe="bar_1m",
            streams=frozenset({"bar"}),
            channels={},
        ),
    )

    runner = MagicMock()
    supervisor = StrategyStreamSupervisor(resources, runner)

    ok, reason = await supervisor._perform_action(
        strategy,
        {"bar"},
        "reensure_subscription",
    )

    assert ok is True
    assert reason is None
    coordinator.release_strategy_subscription.assert_awaited_once_with(
        strategy.name,
        resources.derive_subscription_targets.return_value[0],
        lock_timeout=stream_supervisor_module._RECOVERY_SUBSCRIPTION_LOCK_TIMEOUT,
    )
    coordinator.ensure.assert_awaited_once_with(
        strategy.name,
        resources.derive_subscription_targets.return_value[0],
        metadata={"strategy": strategy.name},
        lock_timeout=stream_supervisor_module._RECOVERY_SUBSCRIPTION_LOCK_TIMEOUT,
    )


@pytest.mark.asyncio
async def test_stream_supervisor_reensure_still_ensures_when_release_returns_false() -> None:
    strategy = SimpleNamespace(name="TestStrategy", active=True, strategy_type=None)
    telemetry = MagicMock()
    coordinator = MagicMock()
    coordinator.release_strategy_subscription = AsyncMock(return_value=False)
    outcome = SimpleNamespace(success=True)
    coordinator.ensure = AsyncMock(return_value=outcome)

    resources = MagicMock()
    resources.subscription_coordinator = coordinator
    resources.runtime_telemetry = telemetry
    resources._strategy_metadata_payload.return_value = {}
    resources.derive_subscription_targets.return_value = (
        StrategySubscriptionDemand(
            symbol="NVDA",
            timeframe="bar_1m",
            streams=frozenset({"bar"}),
            channels={},
        ),
    )

    runner = MagicMock()
    supervisor = StrategyStreamSupervisor(resources, runner)

    ok, reason = await supervisor._perform_action(
        strategy,
        {"bar"},
        "reensure_subscription",
    )

    assert ok is True
    assert reason is None
    coordinator.release_strategy_subscription.assert_awaited_once()
    coordinator.ensure.assert_awaited_once_with(
        strategy.name,
        resources.derive_subscription_targets.return_value[0],
        metadata={"strategy": strategy.name},
        lock_timeout=stream_supervisor_module._RECOVERY_SUBSCRIPTION_LOCK_TIMEOUT,
    )


@pytest.mark.asyncio
async def test_stream_supervisor_subscription_refresh_requires_followup_verification() -> None:
    strategy = SimpleNamespace(name="TestStrategy", active=True, strategy_type=None)
    telemetry = MagicMock()
    coordinator = MagicMock()
    coordinator.refresh_subscription_async = AsyncMock(
        return_value={"refreshed": True, "pending": False, "reason": None}
    )

    resources = MagicMock()
    resources.subscription_coordinator = coordinator
    resources.runtime_telemetry = telemetry

    runner = MagicMock()
    supervisor = StrategyStreamSupervisor(resources, runner)

    ok, reason = await supervisor._perform_action(
        strategy,
        {"bar"},
        "subscription_refresh",
    )

    assert ok is False
    assert reason == "subscription_refresh_pending_verification"


@pytest.mark.asyncio
async def test_stream_supervisor_reensure_ignores_transient_market_data_health_failure() -> None:
    strategy = SimpleNamespace(name="TestStrategy", active=True, strategy_type=None)
    telemetry = MagicMock()
    coordinator = MagicMock()
    coordinator.release_strategy_subscription = AsyncMock(return_value=True)
    coordinator.ensure = AsyncMock(return_value=SimpleNamespace(success=True))
    coordinator.market_data_ready = AsyncMock(
        return_value=(False, "market_data_health_request_failed")
    )

    resources = MagicMock()
    resources.subscription_coordinator = coordinator
    resources.runtime_telemetry = telemetry
    resources._strategy_metadata_payload.return_value = {}
    resources.derive_subscription_targets.return_value = (
        StrategySubscriptionDemand(
            symbol="MES",
            timeframe="bar_5m",
            streams=frozenset({"bar"}),
            channels={},
        ),
    )

    runner = MagicMock()
    supervisor = StrategyStreamSupervisor(resources, runner)

    ok, reason = await supervisor._perform_action(
        strategy,
        {"bar"},
        "reensure_subscription",
    )

    assert ok is True
    assert reason is None
    coordinator.ensure.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_supervisor_skip_restart_when_market_data_unavailable() -> None:
    strategy = SimpleNamespace(name="TestStrategy", active=True, strategy_type=None)
    telemetry = MagicMock()
    coordinator = MagicMock()
    coordinator.market_data_ready = AsyncMock(return_value=(False, "market_data_down"))
    resources = MagicMock()
    resources.subscription_coordinator = coordinator
    resources.runtime_telemetry = telemetry

    runner = MagicMock()
    supervisor = StrategyStreamSupervisor(resources, runner)
    state = RecoveryState(attempts=4, first_failure_at=datetime.now(timezone.utc) - timedelta(hours=1))

    requested = await supervisor._request_restart(strategy, state)

    assert requested is False
    assert state.restart_request_failed_at is not None


@pytest.mark.asyncio
async def test_stream_supervisor_skips_listener_recovery_when_market_data_unavailable() -> None:
    strategy = SimpleNamespace(name="TestStrategy", active=True, strategy_type=None)
    telemetry = MagicMock()
    coordinator = MagicMock()
    coordinator.market_data_ready = AsyncMock(return_value=(False, "market_data_down"))
    resources = MagicMock()
    resources.subscription_coordinator = coordinator
    resources.runtime_telemetry = telemetry

    runner = MagicMock()
    runner.recover_strategy_streams = AsyncMock(return_value=True)
    supervisor = StrategyStreamSupervisor(resources, runner)

    ok, reason = await supervisor._perform_action(strategy, {"bar"}, "listener_restart")

    assert ok is False
    assert reason == "market_data_down"
    runner.recover_strategy_streams.assert_not_awaited()


def test_should_restart_requires_failed_attempts_for_elapsed_window() -> None:
    supervisor = StrategyStreamSupervisor(MagicMock(), MagicMock())
    now = datetime.now(timezone.utc)
    stale_since = now - timedelta(hours=1)

    no_failed_attempts = RecoveryState(attempts=0, first_failure_at=stale_since)
    assert (
        supervisor._should_restart(
            no_failed_attempts,
            now,
            inactivity_threshold=180.0,
        )
        is False
    )

    with_failed_attempt = RecoveryState(attempts=1, first_failure_at=stale_since)
    assert (
        supervisor._should_restart(
            with_failed_attempt,
            now,
            inactivity_threshold=180.0,
        )
        is True
    )


def test_collect_stream_telemetry_uses_telemetry_snapshot_without_global_bar_override() -> None:
    supervisor = StrategyStreamSupervisor(MagicMock(), MagicMock())
    stale_bar = datetime.now(timezone.utc) - timedelta(minutes=20)
    recent_bar = datetime.now(timezone.utc)
    strategy = SimpleNamespace(
        name="TestStrategy",
        symbol="NQ",
        interval="5m",
        _last_bar_received_at=recent_bar,
        _last_bar_received_at_by_interval={"5m": recent_bar},
    )
    demands = (
        StrategySubscriptionDemand(
            symbol="NQ",
            timeframe="bar_5m",
            streams=frozenset({"bar"}),
            channels={},
        ),
    )
    telemetry_snapshot = {
        "TestStrategy": {
            "summary": {"data_label": "Candle"},
            "data_push": {"last_data_timestamp": stale_bar.isoformat()},
        }
    }

    stream_map = supervisor._collect_stream_telemetry(
        strategy,
        demands,
        telemetry_snapshot,
    )

    assert "bar" in stream_map
    assert stream_map["bar"].last_data_at == stale_bar


def test_find_stale_streams_for_demands_uses_exact_interval_activity() -> None:
    supervisor = StrategyStreamSupervisor(MagicMock(), MagicMock())
    now = datetime.now(timezone.utc)
    strategy = SimpleNamespace(
        name="TestStrategy",
        symbol="NQ",
        interval="1m",
        _last_bar_received_at=now - timedelta(seconds=30),
        _last_bar_received_at_by_interval={
            "1m": now - timedelta(seconds=30),
            "1h": now - timedelta(hours=3),
        },
    )
    demands = (
        StrategySubscriptionDemand(
            symbol="NQ",
            timeframe="bar_1m",
            streams=frozenset({"bar"}),
            channels={},
        ),
        StrategySubscriptionDemand(
            symbol="NQ",
            timeframe="bar_1h",
            streams=frozenset({"bar"}),
            channels={},
        ),
    )

    stale = supervisor._find_stale_streams_for_demands(
        strategy,
        demands,
        telemetry_snapshot={},
        default_inactivity_threshold=60.0,
    )

    assert stale == {"bar"}
