import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService, SubscriptionFeatureState


@pytest.mark.asyncio
async def test_restart_stream_does_not_mark_push_without_new_data(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=True,
        enable_bars=False,
        enable_ticker=False,
    )
    stop_dom = AsyncMock()
    start_dom = Mock()
    mark_push = AsyncMock()
    handle = SimpleNamespace(
        config=config,
        stop_dom_stream=stop_dom,
        ensure_dom_stream_started=start_dom,
    )

    monkeypatch.setattr(service, "_mark_stream_push", mark_push)
    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))

    await service._restart_stream(handle, "dom")

    stop_dom.assert_awaited_once()
    start_dom.assert_called_once_with()
    mark_push.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_stream_skips_restart_when_stream_does_not_stop(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=True,
        enable_bars=False,
        enable_ticker=False,
    )
    stop_dom = AsyncMock(return_value=False)
    start_dom = Mock()
    handle = SimpleNamespace(
        config=config,
        stop_dom_stream=stop_dom,
        ensure_dom_stream_started=start_dom,
    )

    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))

    await service._restart_stream(handle, "dom")

    stop_dom.assert_awaited_once()
    start_dom.assert_not_called()


@pytest.mark.asyncio
async def test_stream_watchdog_skips_restarts_while_ib_is_disconnected() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": False}
    )
    service._subscription_owners["MES"] = {"owner": SimpleNamespace(dom=1, ticker=0, bars=0)}
    service._subscriptions["MES"] = SimpleNamespace(
        config=SimpleNamespace(
            subscription_id="MES",
            enable_dom=True,
            enable_ticker=False,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_watchdog_uses_per_stream_start_time_before_restarting() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MES"] = {"owner": SimpleNamespace(dom=1, ticker=0, bars=0)}
    service._subscriptions["MES"] = SimpleNamespace(
        config=SimpleNamespace(
            subscription_id="MES",
            enable_dom=True,
            enable_ticker=False,
            enable_bars=False,
        ),
        started_at=monotonic() - 300.0,
        stream_started_at=lambda stream: monotonic() - 5.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_watchdog_does_not_restart_bar_stream_within_bar_interval() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {"owner": SimpleNamespace(dom=0, ticker=0, bars=1)}
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            subscription_id="MNQ",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
            resolved_bar_timeframe=lambda _settings: "bar_1m",
        ),
        stream_started_at=lambda stream: monotonic() - 45.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_watchdog_skips_bar_restart_while_bootstrap_task_is_running() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {"owner": SimpleNamespace(dom=0, ticker=0, bars=1)}
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            subscription_id="MNQ",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
            resolved_bar_timeframe=lambda _settings: "bar_5m",
        ),
        stream_started_at=lambda stream: monotonic() - 900.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    blocker: asyncio.Future[None] = asyncio.Future()

    async def _pending_bootstrap() -> None:
        await blocker

    service._bootstrap_tasks["MNQ"] = asyncio.create_task(_pending_bootstrap())
    try:
        await service._check_stream_activity(timeout_seconds=30.0)
    finally:
        service._bootstrap_tasks["MNQ"].cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await service._bootstrap_tasks["MNQ"]
        service._bootstrap_tasks.pop("MNQ", None)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_does_not_block_on_ib_warmup() -> None:
    supervisor = SimpleNamespace(start=AsyncMock(), add_resub_task=Mock())
    service = MarketDataService(
        MarketDataServiceSettings(),
        ib_client_supervisor=supervisor,
    )
    service._ensure_persistence_started = AsyncMock()  # type: ignore[method-assign]
    service._ensure_stream_watchdog = Mock()  # type: ignore[method-assign]
    service._ensure_ib_health_monitor = Mock()  # type: ignore[method-assign]

    warmup_started = asyncio.Event()
    release_warmup = asyncio.Event()

    async def _fake_ensure_ib_client() -> None:
        warmup_started.set()
        await release_warmup.wait()

    service._ensure_ib_client = _fake_ensure_ib_client  # type: ignore[method-assign]

    await asyncio.wait_for(service.startup(), timeout=0.2)

    assert warmup_started.is_set()
    service._ensure_stream_watchdog.assert_called_once_with()
    service._ensure_ib_health_monitor.assert_called_once_with()
    startup_task = service._ib_startup_task
    assert startup_task is not None
    assert not startup_task.done()

    release_warmup.set()
    await asyncio.wait_for(startup_task, timeout=0.2)
    supervisor.add_resub_task.assert_called_once_with(service._resubscribe_active_streams)
    supervisor.start.assert_awaited_once()
    assert service._ib_startup_task is None


@pytest.mark.asyncio
async def test_upsert_subscription_does_not_block_on_bar_bootstrap(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_1m",
    )

    bootstrap_started = asyncio.Event()
    release_bootstrap = asyncio.Event()

    async def _fake_bootstrap(_handle) -> None:
        bootstrap_started.set()
        await release_bootstrap.wait()

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self) -> None:
        self.started_at = monotonic()

    monkeypatch.setattr(service, "_bootstrap_subscription", _fake_bootstrap)
    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)

    result = await asyncio.wait_for(service.upsert_subscription(config), timeout=0.2)

    assert result.subscription_id == "MES"
    assert result.created_new_stream is True
    await asyncio.wait_for(bootstrap_started.wait(), timeout=0.2)
    assert "MES" in service._bootstrap_tasks

    release_bootstrap.set()
    await asyncio.wait_for(service._bootstrap_tasks["MES"], timeout=0.2)
    assert "MES" not in service._bootstrap_tasks
    await service.shutdown()


def test_subscription_feature_state_keeps_distinct_bar_timeframes_for_same_source() -> None:
    state = SubscriptionFeatureState()

    state.add_reference(
        "strategy-service",
        MarketDataSubscription(
            symbol="MNQ",
            enable_bars=True,
            metadata={
                "source": "Trend Coded Signal",
                "timeframe": "bar_5m",
            },
            bar_timeframe="bar_5m",
        ),
    )
    state.add_reference(
        "strategy-service",
        MarketDataSubscription(
            symbol="MNQ",
            enable_bars=True,
            metadata={
                "source": "Trend Coded Signal",
                "timeframe": "bar_1h",
            },
            bar_timeframe="bar_1h",
        ),
    )

    attachments = list(state._references)

    assert len(attachments) == 2
    assert {attachment.timeframe for attachment in attachments} == {"bar_5m", "bar_1h"}


@pytest.mark.asyncio
async def test_bootstrap_retries_until_bar_data_is_available(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(bootstrap_retry_delay_seconds=0.01)
    )
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
    )

    attempts = 0
    subscription_id = config.subscription_id

    async def _fake_bootstrap(_handle) -> bool:
        nonlocal attempts
        attempts += 1
        return attempts < 3

    monkeypatch.setattr(service, "_bootstrap_subscription", _fake_bootstrap)
    monkeypatch.setattr(
        service,
        "_subscription_has_bar_data",
        lambda candidate: candidate == subscription_id and attempts >= 3,
    )

    handle = SimpleNamespace(config=config)
    service._ensure_bootstrap_task(handle, reason="test")

    await asyncio.wait_for(service._bootstrap_tasks[subscription_id], timeout=0.2)
    assert attempts == 3
    assert subscription_id not in service._bootstrap_tasks


@pytest.mark.asyncio
async def test_restart_bar_stream_requeues_bootstrap(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
    )
    stop_bar = AsyncMock()
    start_bar = Mock()
    ensure_bootstrap = Mock()
    handle = SimpleNamespace(
        config=config,
        stop_bar_stream=stop_bar,
        ensure_bar_stream_started=start_bar,
    )

    monkeypatch.setattr(service, "_ensure_bootstrap_task", ensure_bootstrap)
    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))

    await service._restart_stream(handle, "bars")

    stop_bar.assert_awaited_once()
    start_bar.assert_called_once_with()
    ensure_bootstrap.assert_called_once_with(handle, reason="stream_restart")


def test_serialize_bar_update_marks_closed_bars_for_strategy_consumers() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
    )
    handle = SimpleNamespace(config=config)

    closed_payload = service._serialize_bar_update(
        handle,
        {
            "timestamp": datetime(2026, 4, 29, 11, 25, tzinfo=timezone.utc).isoformat(),
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 10.0,
        },
    )
    assert closed_payload["is_closed"] is True
    assert closed_payload["bar"]["is_closed"] is True

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    open_timestamp = now.replace(minute=(now.minute // 5) * 5) + timedelta(minutes=1)

    open_payload = service._serialize_bar_update(
        handle,
        {
            "timestamp": open_timestamp.isoformat(),
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 10.0,
        },
    )
    assert open_payload["is_closed"] is False
    assert open_payload["bar"]["is_closed"] is False
