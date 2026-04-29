import asyncio
from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService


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
