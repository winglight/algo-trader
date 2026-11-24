import asyncio
import contextlib
import json
from collections import deque
from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.broker.dto import HistoricalBar
from ati_shared_sdk.common.market_data.api import MarketDataSubscriptionStartRequest
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import (
    MarketDataService,
    SubscriptionFeatureState,
    _SubscriptionHandle,
    _bars_require_backfill,
    _is_broker_runner_request_unavailable,
    _live_bar_stream_duration,
)


def test_bootstrap_history_timeout_prefers_historical_timeout_over_watchdog() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            ib_historical_timeout_seconds=180.0,
            stream_watchdog_timeout=30.0,
        )
    )

    assert service._bootstrap_history_timeout_seconds() == 180.0


@pytest.mark.asyncio
async def test_subscription_bootstrap_hydrates_strategy_cache_without_broker_backfill(
    monkeypatch,
) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="NVDA",
        sec_type="STK",
        exchange="NASDAQ",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_timeframe="5m",
        bar_duration="10d",
    )
    handle = _SubscriptionHandle(service, config, object())
    timestamp = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(
        minutes=5
    )
    cached_bar = {
        "symbol": "NVDA",
        "timestamp": timestamp.isoformat(),
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "volume": 1000.0,
    }
    history_cache = SimpleNamespace(
        read_bars=AsyncMock(return_value=[cached_bar]),
        store_bars=AsyncMock(),
    )
    service._history_cache_manager = history_cache
    broker_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True},
        get_historical_data=AsyncMock(
            side_effect=AssertionError("live subscription must not backfill broker history")
        ),
    )
    service._ib_client = broker_client
    monkeypatch.setattr(service, "_load_redis_bars", AsyncMock(return_value=[]))
    monkeypatch.setattr(service, "_write_bars_to_redis", AsyncMock())
    monkeypatch.setattr(service, "_publish", AsyncMock())
    monkeypatch.setattr(service, "_mark_stream_push", AsyncMock())
    monkeypatch.setattr(service, "_broker_adapter_is_simulated", AsyncMock(return_value=False))

    blocked = await service._bootstrap_subscription(handle)

    assert blocked is False
    broker_client.get_historical_data.assert_not_awaited()
    history_cache.read_bars.assert_awaited_once()
    assert service._historical_bars[config.subscription_id][-1]["timestamp"] == timestamp.isoformat()


def test_latest_price_defaults_enforce_low_latency_slo() -> None:
    settings = MarketDataServiceSettings()

    assert settings.stream_watchdog_interval == 1.0
    assert settings.latest_price_max_delay_seconds == 5.0


@pytest.mark.asyncio
async def test_broker_manifest_declared_realtime_price_stream_is_used() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._broker_manifest_cache = {
        "capabilities": {
            "market_data_streams": [
                "historical_bars",
                "realtime_price",
                "tick_by_tick",
            ],
            "native": {},
        }
    }

    assert await service._broker_uses_realtime_latest_price() is True


@pytest.mark.asyncio
async def test_latest_price_heartbeat_republishes_without_restarting_stream(
    monkeypatch,
) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        enable_latest_price=True,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=False,
    )
    handle = _SubscriptionHandle(service, config, object())
    handle.ticker_task = asyncio.create_task(asyncio.Event().wait())
    owner_state = SubscriptionFeatureState()
    owner_state.add_reference("account-service", config)
    service._subscriptions["MNQ"] = handle
    service._subscription_owners["MNQ"] = {"account-service": owner_state}
    service._stream_push_marks["MNQ"] = {
        "latest_price": datetime.now(timezone.utc) - timedelta(seconds=6)
    }
    service._latest_price["MNQ"] = {
        "subscription_id": "MNQ",
        "symbol": "MNQ",
        "price": 28140.75,
        "observed_at": (
            datetime.now(timezone.utc) - timedelta(seconds=6)
        ).isoformat(),
    }
    original_observed_at = service._latest_price["MNQ"]["observed_at"]
    publish = AsyncMock()
    monkeypatch.setattr(service, "_publish", publish)

    await service._publish_latest_price_heartbeats()

    publish.assert_awaited_once()
    heartbeat_payload = publish.await_args.args[1]
    assert heartbeat_payload["price"] == 28140.75
    assert heartbeat_payload["heartbeat"] is True
    assert heartbeat_payload["observed_at"] == original_observed_at
    assert heartbeat_payload["heartbeat_at"] != original_observed_at
    assert (
        datetime.now(timezone.utc)
        - service._stream_push_marks["MNQ"]["latest_price"]
    ).total_seconds() >= 6  # Cached publication cannot manufacture a native push.
    await service.shutdown()


def test_live_bar_stream_duration_uses_small_runtime_window() -> None:
    assert _live_bar_stream_duration("bar_1m") == "86400 S"
    assert _live_bar_stream_duration("bar_5m") == "86400 S"
    assert _live_bar_stream_duration("bar_1h") == "86400 S"
    assert _live_bar_stream_duration("bar_1d") == "2 W"


@pytest.mark.asyncio
async def test_stream_deadline_failure_waits_for_actual_source_before_retry(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_interval=0.25,
            stream_watchdog_timeout=1.0,
        )
    )
    cleanup_calls = 0
    resumed = asyncio.Event()

    async def _cleanup_expired_websocket_owners() -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            raise RuntimeError("temporary cleanup failure during market break")
        resumed.set()

    monkeypatch.setattr(
        service,
        "_cleanup_expired_websocket_owners",
        _cleanup_expired_websocket_owners,
    )
    monkeypatch.setattr(service, "_publish_latest_price_heartbeats", AsyncMock())
    monkeypatch.setattr(service, "_check_stream_activity", AsyncMock())
    monkeypatch.setattr(service, "_cleanup_passive_records", AsyncMock())
    monkeypatch.setattr(service._deadlines, 'sync', AsyncMock())
    service._deadlines.pending[('owner','one','ws:client',0)] = 'expired-source'

    task = asyncio.create_task(service._stream_activity_watchdog())
    try:
        from tests.orders.test_options_journal_push import until
        await until(lambda: cleanup_calls == 1)
        await asyncio.sleep(.03)
        assert cleanup_calls == 1
        service._deadlines.notify()  # A real subsequent source can recover the failed effect.
        await asyncio.wait_for(resumed.wait(), timeout=0.2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert cleanup_calls == 2


def test_broker_runner_read_timeout_is_recoverable_unavailable() -> None:
    assert _is_broker_runner_request_unavailable(httpx.ReadTimeout("timed out"))
    assert _is_broker_runner_request_unavailable(httpx.ConnectTimeout("connect timed out"))
    assert not _is_broker_runner_request_unavailable(RuntimeError("invalid symbol"))


def test_hour_history_requires_backfill_after_single_interval_grace() -> None:
    latest = datetime(2026, 7, 3, 6, 0, tzinfo=timezone.utc)

    assert _bars_require_backfill(
        [latest],
        start=latest - timedelta(minutes=30),
        end=latest + timedelta(minutes=70),
        timeframe="bar_1h",
    )
    assert not _bars_require_backfill(
        [latest],
        start=latest - timedelta(minutes=30),
        end=latest + timedelta(minutes=60, seconds=30),
        timeframe="bar_1h",
    )


@pytest.mark.asyncio
async def test_throttled_same_timestamp_bar_update_still_updates_in_memory_history(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
        bar_throttle_seconds=60.0,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    service._subscriptions[config.subscription_id] = handle
    handle.last_bar_monotonic = asyncio.get_running_loop().time()
    service._bar_watermarks[config.subscription_id] = "2026-06-22T10:05:00+00:00"
    bar = HistoricalBar(
        time=datetime(2026, 6, 22, 10, 5, tzinfo=timezone.utc),
        open=30340.0,
        high=30350.0,
        low=30335.0,
        close=30348.0,
        volume=12.0,
        wap=None,
        count=None,
    )

    publish = AsyncMock()
    append_redis = AsyncMock()
    persist = AsyncMock()
    monkeypatch.setattr(service, "_publish", publish)
    monkeypatch.setattr(service, "_append_bars_to_redis", append_redis)
    monkeypatch.setattr(service, "_persist_bars", persist)
    monkeypatch.setattr(service, "_broker_adapter_is_simulated", AsyncMock(return_value=False))
    monkeypatch.setattr(service, "_schedule_bar_close_confirmation", Mock())

    await service._handle_bar_update(handle, bar)

    history = await service.get_historical_bars(config.subscription_id)
    assert history is not None
    assert [item["timestamp"] for item in history] == ["2026-06-22T10:05:00+00:00"]
    assert service._latest_bar[config.subscription_id]["timestamp"] == "2026-06-22T10:05:00+00:00"
    assert service._bar_watermarks[config.subscription_id] == "2026-06-22T10:05:00+00:00"
    append_redis.assert_awaited_once()
    persist.assert_not_awaited()
    publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_throttled_new_timestamp_bar_update_is_published(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
        bar_throttle_seconds=60.0,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    service._subscriptions[config.subscription_id] = handle
    handle.last_bar_monotonic = asyncio.get_running_loop().time()
    service._bar_watermarks[config.subscription_id] = "2026-06-22T10:00:00+00:00"
    service._historical_bars[config.subscription_id] = deque(
        [
            {
                "timestamp": "2026-06-22T10:00:00+00:00",
                "open": 30330.0,
                "high": 30342.0,
                "low": 30329.0,
                "close": 30340.0,
                "volume": 10.0,
            }
        ],
        maxlen=32,
    )
    bar = HistoricalBar(
        time=datetime(2026, 6, 22, 10, 5, tzinfo=timezone.utc),
        open=30340.0,
        high=30350.0,
        low=30335.0,
        close=30348.0,
        volume=12.0,
        wap=None,
        count=None,
    )

    publish = AsyncMock()
    monkeypatch.setattr(service, "_publish", publish)
    monkeypatch.setattr(service, "_append_bars_to_redis", AsyncMock())
    monkeypatch.setattr(service, "_persist_bars", AsyncMock())
    monkeypatch.setattr(service, "_broker_adapter_is_simulated", AsyncMock(return_value=False))
    monkeypatch.setattr(service, "_schedule_bar_close_confirmation", Mock())
    monkeypatch.setattr(service, "_mark_stream_push", AsyncMock())

    await service._handle_bar_update(handle, bar)

    history = await service.get_historical_bars(config.subscription_id)
    assert history is not None
    assert [item["timestamp"] for item in history] == [
        "2026-06-22T10:00:00+00:00",
        "2026-06-22T10:05:00+00:00",
    ]
    assert publish.await_count == 2
    published = {call.args[0]: call.args[1] for call in publish.await_args_list}
    assert service._indicator_channel(config.symbol) in published
    published_payload = published[config.bar_channel_name(service.settings)]
    assert published_payload["is_snapshot"] is True
    assert [item["timestamp"] for item in published_payload["bars"]] == [
        "2026-06-22T10:00:00+00:00",
        "2026-06-22T10:05:00+00:00",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("watermark_offset", [None, 0, 5])
async def test_closed_bar_confirmation_publishes_only_exact_target_bar(monkeypatch, watermark_offset) -> None:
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
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    service._subscriptions[config.subscription_id] = handle
    target_close = datetime(2026, 6, 22, 2, 55, tzinfo=timezone.utc)
    exact_bar = HistoricalBar(
        time=target_close - timedelta(minutes=5),
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10.0,
        wap=None,
        count=None,
    )

    class _FakeClient:
        async def get_historical_data(self, _contract, **_kwargs):
            assert _kwargs["duration"] == "1800 S"
            return [exact_bar]

    if watermark_offset is not None:
        service._bar_watermarks[config.subscription_id] = (
            exact_bar.time + timedelta(minutes=watermark_offset)
        ).isoformat()
    publish = AsyncMock()
    monkeypatch.setattr(service, "_ensure_ib_client", AsyncMock(return_value=_FakeClient()))
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_kwargs: (False, 0.0))
    monkeypatch.setattr(service, "_handle_bar_update", publish)

    await service._confirm_closed_bar_after_close(handle, target_close)

    if watermark_offset == 5:
        publish.assert_not_awaited()
    else:
        publish.assert_awaited_once_with(handle, exact_bar, delivery_kind='READ')


@pytest.mark.asyncio
async def test_closed_bar_confirmation_rejects_non_target_bar(monkeypatch) -> None:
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
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    service._subscriptions[config.subscription_id] = handle
    target_close = datetime(2026, 6, 22, 2, 55, tzinfo=timezone.utc)
    wrong_bar = HistoricalBar(
        time=target_close,
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10.0,
        wap=None,
        count=None,
    )

    class _FakeClient:
        async def get_historical_data(self, _contract, **_kwargs):
            return [wrong_bar]

    publish = AsyncMock()
    monkeypatch.setattr(service, "_ensure_ib_client", AsyncMock(return_value=_FakeClient()))
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_kwargs: (False, 0.0))
    monkeypatch.setattr(service, "_handle_bar_update", publish)

    await service._confirm_closed_bar_after_close(handle, target_close)

    publish.assert_not_awaited()


def test_start_subscription_request_requires_bar_timeframe_for_bars() -> None:
    with pytest.raises(ValidationError, match="bar_timeframe is required"):
        MarketDataSubscriptionStartRequest(
            source="spec-deployment",
            symbol="MNQ",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
        )


@pytest.mark.asyncio
async def test_force_refresh_latest_bar_uses_subscription_timeframe(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        bar_timeframe="5m",
    )
    subscription_id = config.subscription_id
    service._subscriptions[subscription_id] = SimpleNamespace(config=config)
    captured: dict[str, object] = {}

    async def _fetch_bar_snapshot(**kwargs):
        captured.update(kwargs)
        return {"subscription_id": subscription_id, "timeframe": kwargs.get("timeframe")}

    monkeypatch.setattr(service, "_fetch_bar_snapshot", _fetch_bar_snapshot)

    payload = await service.get_latest_bar(subscription_id, force_refresh=True)

    assert payload == {"subscription_id": subscription_id, "timeframe": "bar_5m"}
    assert captured["timeframe"] == "bar_5m"


@pytest.mark.asyncio
async def test_latest_bar_uses_cached_history_when_latest_slot_empty() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        bar_timeframe="bar_1h",
    )
    subscription_id = config.subscription_id
    cached = {
        "subscription_id": subscription_id,
        "symbol": "MNQ",
        "timeframe": "bar_1h",
        "timestamp": "2026-07-01T03:00:00+00:00",
        "open": 1.0,
        "high": 2.0,
        "low": 0.5,
        "close": 1.5,
        "volume": 10.0,
    }

    service._enforce_bar_history_limit(config, [cached])

    payload = await service.get_latest_bar(subscription_id, force_refresh=False)

    assert payload == cached


@pytest.mark.asyncio
async def test_latest_bar_symbol_lookup_ignores_non_bar_subscription_with_same_timeframe(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    bare = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=False,
        bar_timeframe="bar_5m",
    )
    explicit = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        bar_timeframe="bar_5m",
    )
    service._subscriptions[bare.subscription_id] = SimpleNamespace(config=bare)
    service._subscriptions[explicit.subscription_id] = SimpleNamespace(config=explicit)

    async def _fetch_bar_snapshot(**kwargs):
        return {
            "subscription_id": kwargs["config"].subscription_id,
            "timeframe": kwargs["timeframe"],
        }

    monkeypatch.setattr(service, "_fetch_bar_snapshot", _fetch_bar_snapshot)

    payload = await service.get_latest_bar_by_symbol(
        "MNQ",
        timeframe="bar_5m",
        ensure_snapshot=True,
    )

    assert payload == {"subscription_id": "MNQ|bar_5m", "timeframe": "bar_5m"}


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
async def test_restart_stream_reuses_ticker_task_for_latest_price(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=False,
        enable_ticker=False,
        enable_latest_price=True,
    )
    stop_ticker = AsyncMock()
    start_ticker = Mock()
    handle = SimpleNamespace(
        config=config,
        stop_ticker_stream=stop_ticker,
        ensure_ticker_stream_started=start_ticker,
    )

    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))

    await service._restart_stream(handle, "latest_price")

    stop_ticker.assert_awaited_once()
    start_ticker.assert_called_once_with()


@pytest.mark.asyncio
async def test_restart_stream_defers_repeated_latest_price_resubscribe() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(bootstrap_retry_delay_seconds=15.0)
    )
    config = MarketDataSubscription(
        symbol="MES",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=False,
        enable_ticker=False,
        enable_latest_price=True,
    )
    stop_ticker = AsyncMock()
    start_ticker = Mock()
    handle = SimpleNamespace(
        config=config,
        stop_ticker_stream=stop_ticker,
        ensure_ticker_stream_started=start_ticker,
    )

    await service._restart_stream(handle, "latest_price")
    await service._restart_stream(handle, "latest_price")

    stop_ticker.assert_awaited_once()
    start_ticker.assert_called_once_with()


@pytest.mark.asyncio
async def test_restart_stream_force_bypasses_bar_resubscribe_cooldown() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(bootstrap_retry_delay_seconds=15.0)
    )
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
        bar_timeframe="bar_1h",
    )
    stop_bars = AsyncMock(return_value=True)
    handle = SimpleNamespace(
        config=config,
        stop_bar_stream=stop_bars,
    )
    ensure_bootstrap = Mock()
    service._ensure_bootstrap_task = ensure_bootstrap

    await service._restart_stream(handle, "bars")
    await service._restart_stream(handle, "bars", force=True)

    assert stop_bars.await_count == 2
    assert ensure_bootstrap.call_count == 2


@pytest.mark.asyncio
async def test_service_restart_respects_persistent_cooldown(tmp_path) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_cooldown_seconds=21600.0,
            service_registry_restart_mode="docker",
            service_registry_docker_container="algo-trader-market-data",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_service_restart_attempt(reason="stream_restart_exhausted")

    restarted = await service._request_service_restart(reason="stream_restart_exhausted")

    assert restarted is False


@pytest.mark.asyncio
async def test_ordered_recovery_can_force_market_data_restart_past_persistent_cooldown(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_cooldown_seconds=21600.0,
            service_self_restart_url="http://service-watchdog:8110/watchdog/actions/services/market-data/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_service_restart_attempt(reason="stream_restart_exhausted")

    class _FakeResponse:
        status_code = 200
        text = '{"succeeded":true}'

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            assert url.endswith("/services/market-data/restart")
            assert json["reason"] == "post_ib_gateway_broker_runner_restart"
            return _FakeResponse()

    monkeypatch.setattr("src.market_data.service.httpx.AsyncClient", lambda **_: _FakeClient())

    restarted = await service._request_service_restart(
        reason="post_ib_gateway_broker_runner_restart",
        force=True,
    )

    assert restarted is True


@pytest.mark.asyncio
async def test_unconfirmed_legacy_service_restart_state_does_not_block_recovery(
    tmp_path,
) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._recovery_state_path = tmp_path / "recovery.json"
    service._recovery_state_path.write_text(
        json.dumps(
            {
                "last_service_restart_requested_at": "2026-06-02T23:55:38.286066+00:00",
                "last_service_restart_reason": "stream_restart_exhausted",
                "service_restart_pending_escalation": True,
                "last_ib_restart_requested_at": None,
                "last_ib_restart_reason": None,
            }
        ),
        encoding="utf-8",
    )

    assert await service._has_recent_service_restart_attempt() is False


@pytest.mark.asyncio
async def test_stop_bar_stream_force_detaches_stuck_task() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    handle = _SubscriptionHandle(
        service=service,
        config=MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="bar_1h",
        ),
        contract=None,
    )
    release = asyncio.Event()

    async def _stuck_stream() -> None:
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    task = asyncio.create_task(_stuck_stream())
    handle.bar_task = task
    handle.bar_started_at = monotonic()

    try:
        stopped = await handle._stop_stream_task("bars", timeout=0.01)
    finally:
        release.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert stopped is True
    assert handle.bar_task is None
    assert handle.bar_started_at is None


@pytest.mark.asyncio
async def test_restart_stream_restarts_bars_after_forced_detach(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    handle = _SubscriptionHandle(
        service=service,
        config=MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="bar_1h",
        ),
        contract=None,
    )
    release = asyncio.Event()

    async def _stuck_stream() -> None:
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    task = asyncio.create_task(_stuck_stream())
    handle.bar_task = task
    handle.bar_started_at = monotonic()

    ensure_bootstrap = Mock()
    monkeypatch.setattr(service, "_ensure_bootstrap_task", ensure_bootstrap)
    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))

    async def _fast_stop_bar_stream(self) -> bool:
        return await self._stop_stream_task("bars", timeout=0.01)

    monkeypatch.setattr(_SubscriptionHandle, "stop_bar_stream", _fast_stop_bar_stream)

    try:
        await service._restart_stream(handle, "bars")
    finally:
        release.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    ensure_bootstrap.assert_called_once_with(handle, reason="stream_restart")
    assert handle.bar_task is None


@pytest.mark.asyncio
async def test_stream_watchdog_skips_restarts_while_ib_is_disconnected() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": False}
    )
    service._subscription_owners["MES"] = {"owner": SimpleNamespace(dom=1, ticker=0, bars=0)}
    service._subscriptions["MES"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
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
            resolved_bar_use_rth=lambda _settings: False,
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
async def test_stream_watchdog_skips_paused_equity_ticker_streams() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["SPY"] = {"owner": SimpleNamespace(dom=0, ticker=1, bars=0)}
    service._subscriptions["SPY"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="SPY",
            symbol="SPY",
            exchange="SMART",
            sec_type="STK",
            enable_dom=False,
            enable_ticker=True,
            enable_bars=False,
        ),
        started_at=monotonic() - 300.0,
        stream_started_at=lambda stream: monotonic() - 600.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream
    service._live_market_data_paused = Mock(return_value=(True, 1800.0))

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_watchdog_skips_paused_futures_streams(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="MNQ",
            symbol="MNQ",
            exchange="CME",
            sec_type="FUT",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    monkeypatch.setattr("src.market_data.service.is_market_open", lambda *_, **__: False)
    monkeypatch.setattr(
        "src.market_data.service.next_market_open",
        lambda now, **_: now + timedelta(hours=48),
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_health_snapshot_ignores_stale_streams_when_market_closed(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings(stream_watchdog_timeout=30.0))
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="MNQ",
            symbol="MNQ",
            exchange="CME",
            sec_type="FUT",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    monkeypatch.setattr("src.market_data.service.is_market_open", lambda *_, **__: False)
    monkeypatch.setattr(
        "src.market_data.service.next_market_open",
        lambda now, **_: now + timedelta(hours=48),
    )

    snapshot = await service.health_snapshot()

    assert snapshot["stale_stream_count"] == 0


@pytest.mark.asyncio
async def test_stream_watchdog_restarts_latest_price_only_streams(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(latest_price_max_delay_seconds=30.0)
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="MNQ",
            symbol="MNQ",
            exchange="CME",
            sec_type="FUT",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream
    service._live_market_data_paused = Mock(return_value=(False, None))
    monkeypatch.setattr(
        service,
        "_recover_stale_latest_price_from_snapshot",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(service, "_emit_system_notification", AsyncMock())

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_awaited_once()
    assert restart_stream.await_args.args[1] == "latest_price"
    assert "force" not in restart_stream.await_args.kwargs


@pytest.mark.asyncio
async def test_stream_watchdog_staggers_stale_latest_price_restarts() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(latest_price_max_delay_seconds=5.0)
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    for symbol in ("MNQ", "MES"):
        service._subscription_owners[symbol] = {
            "risk-service": SimpleNamespace(
                dom=0,
                ticker=0,
                latest_price=1,
                bars=0,
            )
        }
        service._subscriptions[symbol] = SimpleNamespace(
            config=SimpleNamespace(
                resolved_bar_use_rth=lambda _settings: False,
                subscription_id=symbol,
                symbol=symbol,
                exchange="CME",
                sec_type="FUT",
                enable_dom=False,
                enable_ticker=False,
                enable_latest_price=True,
                enable_bars=False,
            ),
            stream_started_at=lambda _stream: monotonic() - 30.0,
        )
    service._restart_stream = AsyncMock()
    service._recover_stale_latest_price_from_snapshot = AsyncMock(return_value=False)
    service._emit_system_notification = AsyncMock()
    service._live_market_data_paused = Mock(return_value=(False, None))

    await service._check_stream_activity(timeout_seconds=30.0)

    service._restart_stream.assert_awaited_once_with(
        service._subscriptions["MNQ"],
        "latest_price",
    )
    service._recover_stale_latest_price_from_snapshot.assert_awaited_once_with(
        service._subscriptions["MNQ"]
    )


def test_latest_price_watchdog_uses_source_aware_slo() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_timeout=30.0,
            latest_price_max_delay_seconds=5.0,
        )
    )
    handle = SimpleNamespace(config=SimpleNamespace())

    assert service._stream_watchdog_timeout_seconds(handle, "latest_price", 30.0) == 5.0
    latest_price_only_handle = SimpleNamespace(
        config=SimpleNamespace(enable_latest_price=True, enable_ticker=False)
    )
    assert (
        service._stream_watchdog_timeout_seconds(
            latest_price_only_handle,
            "latest_price",
            30.0,
            latest_price_payload={"price_source": "bar_close_5s"},
        )
        == 10.0
    )
    assert (
        service._stream_watchdog_timeout_seconds(
            latest_price_only_handle,
            "latest_price",
            30.0,
            latest_price_payload={"price_source": "last"},
        )
        == 5.0
    )
    assert service._stream_watchdog_timeout_seconds(handle, "ticker", 30.0) == 30.0


@pytest.mark.asyncio
async def test_stream_watchdog_allows_normal_five_second_bar_jitter() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(latest_price_max_delay_seconds=5.0)
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="MNQ",
            symbol="MNQ",
            exchange="CME",
            sec_type="FUT",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    observed_at = datetime.now(timezone.utc) - timedelta(seconds=6)
    service._stream_push_marks["MNQ"] = {"latest_price": observed_at}
    service._latest_price["MNQ"] = {
        "subscription_id": "MNQ",
        "symbol": "MNQ",
        "price_source": "bar_close_5s",
        "observed_at": observed_at.isoformat(),
        "timestamp": (observed_at - timedelta(seconds=2)).isoformat(),
        "price": 21000.0,
    }
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream
    service._live_market_data_paused = Mock(return_value=(False, None))

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()

    missed_two_bars_at = datetime.now(timezone.utc) - timedelta(seconds=11)
    service._stream_push_marks["MNQ"] = {"latest_price": missed_two_bars_at}
    service._latest_price["MNQ"] = {
        **service._latest_price["MNQ"],
        "observed_at": missed_two_bars_at.isoformat(),
        "timestamp": (missed_two_bars_at - timedelta(seconds=2)).isoformat(),
    }
    service._recover_stale_latest_price_from_snapshot = AsyncMock(return_value=True)
    service._emit_system_notification = AsyncMock()

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_awaited_once_with(
        service._subscriptions["MNQ"],
        "latest_price",
    )


@pytest.mark.asyncio
async def test_stream_watchdog_keeps_latest_price_when_last_received_time_is_fresh() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(latest_price_max_delay_seconds=30.0)
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="MNQ",
            symbol="MNQ",
            exchange="CME",
            sec_type="FUT",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    service._stream_push_marks["MNQ"] = {
        "latest_price": datetime.now(timezone.utc)
    }
    service._latest_price["MNQ"] = {
        "subscription_id": "MNQ",
        "symbol": "MNQ",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "timestamp": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        "price": 21000.0,
    }
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream
    service._live_market_data_paused = Mock(return_value=(False, None))

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


def test_stream_watchdog_does_not_poll_at_latest_price_delay_rate() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_interval=5.0,
            latest_price_max_delay_seconds=1.0,
        )
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }

    assert service._watchdog_sleep_interval(5.0) == 5.0


def test_stream_event_logging_is_rate_limited() -> None:
    service = MarketDataService(MarketDataServiceSettings())

    assert service._should_log_stream_event(
        service._stream_stale_log_marks,
        "MNQ",
        "latest_price",
        min_interval_seconds=60.0,
    )
    assert not service._should_log_stream_event(
        service._stream_stale_log_marks,
        "MNQ",
        "latest_price",
        min_interval_seconds=60.0,
    )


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
            resolved_bar_use_rth=lambda _settings: False,
        ),
        stream_started_at=lambda stream: monotonic() - 45.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_silent_bar_stream_automatically_restarts_after_bar_grace() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {"owner": SimpleNamespace(dom=0, ticker=0, bars=1)}
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            subscription_id="MNQ",
            symbol="MNQ",
            exchange="CME",
            sec_type="FUT",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
            resolved_bar_timeframe=lambda _settings: "bar_5m",
            resolved_bar_use_rth=lambda _settings: False,
        ),
        stream_started_at=lambda stream: monotonic() - 370.0,
    )
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_awaited_once_with(service._subscriptions["MNQ"], "bars", force=True)


@pytest.mark.asyncio
async def test_stream_watchdog_respects_bar_restart_backoff_during_persistent_stale_cooldown() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_stale_restart_after_seconds=600.0,
            stream_watchdog_stale_restart_cooldown_seconds=1800.0,
        )
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ|bar_1h"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, bars=1)
    }
    service._subscriptions["MNQ|bar_1h"] = SimpleNamespace(
        config=SimpleNamespace(
            subscription_id="MNQ|bar_1h",
            symbol="MNQ",
            exchange="CME",
            sec_type="FUT",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
            resolved_bar_timeframe=lambda _settings: "bar_1h",
            resolved_bar_use_rth=lambda _settings: False,
        ),
        stream_started_at=lambda stream: monotonic() - 7200.0,
    )
    service._stream_push_marks["MNQ|bar_1h"] = {
        "bars": datetime.now(timezone.utc) - timedelta(hours=2)
    }
    service._stream_stale_escalation_marks["MNQ|bar_1h"] = {
        "bars": datetime.now(timezone.utc) - timedelta(minutes=5)
    }
    service._stream_restart_marks["MNQ|bar_1h"] = {
        "bars": datetime.now(timezone.utc)
    }
    service._stream_resubscribe_attempts["MNQ|bar_1h"] = {"bars": 4}
    service._live_market_data_paused = Mock(return_value=(False, None))
    restart_stream = AsyncMock()
    service._restart_stream = restart_stream

    await service._check_stream_activity(timeout_seconds=30.0)

    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('live_started', [False, True])
async def test_stream_watchdog_during_bootstrap_tracks_the_live_bar_task(live_started) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._live_market_data_paused = lambda **_: (False, 0)
    service._subscription_owners["MNQ"] = {"owner": SimpleNamespace(dom=0, ticker=0, bars=1)}
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            subscription_id="MNQ",
            symbol="MNQ",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
            resolved_bar_timeframe=lambda _settings: "bar_5m",
            resolved_bar_use_rth=lambda _settings: False,
        ),
        stream_started_at=lambda stream: monotonic() - 900.0 if live_started else None,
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

    if live_started:
        restart_stream.assert_awaited_once_with(service._subscriptions["MNQ"], "bars", force=True)
    else:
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

    await asyncio.wait_for(warmup_started.wait(), timeout=0.2)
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

    async def _fake_start(self, **_kwargs) -> None:
        self.started_at = monotonic()

    monkeypatch.setattr(service, "_bootstrap_subscription", _fake_bootstrap)
    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)

    result = await asyncio.wait_for(service.upsert_subscription(config), timeout=0.2)

    assert result.subscription_id == "MES|bar_1m"
    assert result.created_new_stream is True
    await asyncio.wait_for(bootstrap_started.wait(), timeout=0.2)
    assert "MES|bar_1m" in service._bootstrap_tasks

    release_bootstrap.set()
    await asyncio.wait_for(service._bootstrap_tasks["MES|bar_1m"], timeout=0.2)
    assert "MES|bar_1m" not in service._bootstrap_tasks
    await service.shutdown()


@pytest.mark.asyncio
async def test_upsert_subscription_starts_live_bars_immediately(monkeypatch) -> None:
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

    start_bars_values: list[bool] = []

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self, *, start_bars: bool = True) -> None:
        start_bars_values.append(start_bars)
        self.started_at = monotonic()

    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr(
        service,
        "_ensure_bootstrap_task",
        Mock(),
    )
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)

    result = await asyncio.wait_for(service.upsert_subscription(config), timeout=0.2)

    assert result.subscription_id == "MES|bar_1m"
    assert result.created_new_stream is True
    assert start_bars_values == [True]


@pytest.mark.asyncio
async def test_upsert_subscription_rejects_bars_without_timeframe() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_timeframe="bar_5m",
    )
    config.bar_timeframe = None

    with pytest.raises(ValueError, match="bar_timeframe must be explicit"):
        await service.upsert_subscription(config, owner_id="spec-deployment:4")

    assert service._subscriptions == {}
    assert service._subscription_owners == {}


@pytest.mark.asyncio
async def test_upsert_subscription_attaches_same_symbol_timeframe_to_existing_stream(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    start_calls: list[str] = []

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self, *, start_bars: bool = True) -> None:
        start_calls.append(self.config.subscription_id)
        self.started_at = monotonic()

    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_bootstrap_task", Mock())
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)

    first = await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="5m",
        ),
        owner_id="spec-deployment:7",
    )
    second = await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="bar_5m",
        ),
        owner_id="spec-deployment:8",
    )

    assert first.subscription_id == "MNQ|bar_5m"
    assert first.created_new_stream is True
    assert second.subscription_id == "MNQ|bar_5m"
    assert second.created_new_stream is False
    assert start_calls == ["MNQ|bar_5m"]
    assert list(service._subscriptions) == ["MNQ|bar_5m"]
    await service.shutdown()


@pytest.mark.asyncio
async def test_duplicate_latest_price_start_is_idempotent_and_repairs_only_when_stale(
    monkeypatch,
) -> None:
    service = MarketDataService(MarketDataServiceSettings())

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self, *, start_bars: bool = True) -> None:
        self.started_at = monotonic()
        self.ticker_task = asyncio.create_task(asyncio.Event().wait())

    restart_stream = AsyncMock()
    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_bootstrap_task", Mock())
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)
    monkeypatch.setattr(service, "_restart_stream", restart_stream)

    def _request() -> MarketDataSubscription:
        return MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
            metadata={"source": "account-service"},
        )

    await service.upsert_subscription(
        _request(),
        owner_id="account-service::latest_price::account-service",
    )
    service._stream_push_marks["MNQ"] = {
        "latest_price": datetime.now(timezone.utc)
    }

    healthy = await service.upsert_subscription(
        _request(),
        owner_id="account-service::latest_price::account-service",
    )

    assert healthy.created_new_stream is False
    restart_stream.assert_not_awaited()
    owner_state = service._subscription_owners["MNQ"][
        "account-service::latest_price::account-service"
    ]
    assert owner_state.reference_count == 1

    service._stream_push_marks["MNQ"]["latest_price"] = (
        datetime.now(timezone.utc) - timedelta(seconds=11)
    )
    stale = await service.upsert_subscription(
        _request(),
        owner_id="account-service::latest_price::account-service",
    )

    assert stale.created_new_stream is False
    restart_stream.assert_awaited_once_with(
        service._subscriptions["MNQ"],
        "latest_price",
    )
    assert owner_state.reference_count == 1
    await service.shutdown()


@pytest.mark.asyncio
async def test_upsert_subscription_force_restart_wins_over_metadata_change(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    start_calls: list[str] = []
    stop_calls: list[str] = []

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self, *, start_bars: bool = True) -> None:
        _ = start_bars
        start_calls.append(self.config.subscription_id)
        self.started_at = monotonic()

    async def _fake_stop(self, *, reason: str | None = None) -> bool:
        stop_calls.append(reason or "")
        return True

    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_bootstrap_task", Mock())
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.stop", _fake_stop)

    await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="1h",
            metadata={"deploymentId": 8, "versionId": 11},
        ),
        owner_id="spec-deployment:8",
    )
    result = await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="bar_1h",
            metadata={"deploymentId": 8, "versionId": 14},
        ),
        owner_id="spec-deployment:8",
        force_restart=True,
    )

    assert result.subscription_id == "MNQ|bar_1h"
    assert result.created_new_stream is False
    assert stop_calls == ["restart_request"]
    assert start_calls == ["MNQ|bar_1h", "MNQ|bar_1h"]
    await service.shutdown()


@pytest.mark.asyncio
async def test_force_restart_counts_toward_service_restart_threshold(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_restart_threshold=1,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
        )
    )
    start_calls: list[str] = []
    stop_calls: list[str] = []

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self, *, start_bars: bool = True) -> None:
        _ = start_bars
        start_calls.append(self.config.subscription_id)
        self.started_at = monotonic()

    async def _fake_stop(self, *, reason: str | None = None) -> bool:
        stop_calls.append(reason or "")
        return True

    request_restart = AsyncMock(return_value=True)

    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_bootstrap_task", Mock())
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.stop", _fake_stop)

    await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="bar_5m",
        ),
        owner_id="spec-deployment:8",
    )
    result = await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="5m",
        ),
        owner_id="spec-deployment:8",
        force_restart=True,
    )

    assert result.subscription_id == "MNQ|bar_5m"
    assert result.created_new_stream is False
    request_restart.assert_awaited_once()
    assert request_restart.await_args.kwargs["reason"] == "stream_restart_exhausted"
    assert request_restart.await_args.kwargs["details"]["stream"] == "bars"
    assert request_restart.await_args.kwargs["details"]["source"] == "subscription_force_restart"
    assert stop_calls == []
    assert start_calls == ["MNQ|bar_5m"]
    await service.shutdown()


@pytest.mark.asyncio
async def test_force_restart_after_recent_service_restart_rebuilds_only_when_runner_connected(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_restart_threshold=1,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    runner_read = AsyncMock(return_value={"connected": True})
    service._ib_client = SimpleNamespace(
        read_connection_state=runner_read,
        connection_state_snapshot=lambda: {"connected": True},
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_service_restart_attempt(reason="stream_restart_exhausted")

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self, *, start_bars: bool = True) -> None:
        _ = start_bars
        self.started_at = monotonic()

    stop = AsyncMock(return_value=True)
    request_restart = AsyncMock(return_value=False)
    handle_ib_health_alert = AsyncMock()

    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_bootstrap_task", Mock())
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_handle_ib_health_alert", handle_ib_health_alert)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.stop", stop)

    await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="bar_5m",
        ),
        owner_id="spec-deployment:8",
    )
    await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="5m",
        ),
        owner_id="spec-deployment:8",
        force_restart=True,
    )

    request_restart.assert_awaited_once()
    runner_read.assert_awaited()
    handle_ib_health_alert.assert_not_awaited()
    assert stop.await_args.kwargs["reason"] == "restart_request"
    await service.shutdown()


@pytest.mark.asyncio
async def test_external_bar_restart_falls_back_to_stream_when_ib_has_reconnected(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(stream_watchdog_restart_threshold=1)
    )
    runner_read = AsyncMock(return_value={"connected": True})
    service._ib_client = SimpleNamespace(
        read_connection_state=runner_read,
        connection_state_snapshot=lambda: {"connected": False},
    )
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
    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))
    monkeypatch.setattr(
        service,
        "_has_recent_service_restart_attempt",
        AsyncMock(return_value=True),
    )
    health_alert = AsyncMock()
    monkeypatch.setattr(service, "_handle_ib_health_alert", health_alert)

    escalated = await service._record_external_stream_restart_attempts(
        handle,
        ["bars"],
        reason="subscription_force_restart",
    )

    assert escalated is False
    runner_read.assert_awaited_once()
    health_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_force_restart_escalates_competing_live_session_to_ib_restart(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_restart_threshold=1,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"

    async def _fake_resolve_contract(_config):
        return SimpleNamespace(conId=1)

    async def _fake_start(self, *, start_bars: bool = True) -> None:
        _ = start_bars
        self.started_at = monotonic()

    stop = AsyncMock(return_value=True)
    request_restart = AsyncMock(return_value=True)
    restart_ib = AsyncMock(return_value=True)

    monkeypatch.setattr(service, "_resolve_contract", _fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_bootstrap_task", Mock())
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.start", _fake_start)
    monkeypatch.setattr("src.market_data.service._SubscriptionHandle.stop", stop)

    await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="bar_5m",
        ),
        owner_id="spec-deployment:8",
    )
    await service._record_competing_live_session(
        subscription_id="MNQ",
        symbol="MNQ",
        stream="ticker_snapshot",
        error_text="Error 10197: competing live session",
    )
    await service.upsert_subscription(
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            bar_timeframe="5m",
        ),
        owner_id="spec-deployment:8",
        force_restart=True,
    )

    request_restart.assert_not_awaited()
    restart_ib.assert_awaited_once()
    assert restart_ib.await_args.kwargs["reason"] == "ib_market_data_recovery"
    assert restart_ib.await_args.kwargs["details"]["source"] == "subscription_force_restart"
    stop.assert_not_awaited()
    await service.shutdown()


def test_ensure_handle_streams_starts_price_stream_for_latest_price_only() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    handle = SimpleNamespace(
        config=SimpleNamespace(
            enable_bars=False,
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
        ),
        ensure_bar_stream_started=Mock(),
        ensure_dom_stream_started=Mock(),
        ensure_ticker_stream_started=Mock(),
    )

    service._ensure_handle_streams(handle)  # type: ignore[arg-type]

    handle.ensure_bar_stream_started.assert_not_called()
    handle.ensure_dom_stream_started.assert_not_called()
    handle.ensure_ticker_stream_started.assert_called_once_with()


@pytest.mark.asyncio
async def test_health_snapshot_reports_stale_latest_price_stream(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_timeout=30.0,
            latest_price_max_delay_seconds=30.0,
        )
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="MNQ",
            symbol="MNQ",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    monkeypatch.setattr("src.market_data.service.is_market_open", lambda *_, **__: True)

    snapshot = await service.health_snapshot()

    assert snapshot["stale_stream_count"] == 1
    assert snapshot["stale_streams"][0]["stream"] == "latest_price"


@pytest.mark.asyncio
async def test_health_snapshot_uses_last_received_time_not_source_timestamp(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_timeout=30.0,
            latest_price_max_delay_seconds=30.0,
        )
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    service._subscription_owners["MNQ"] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0)
    }
    service._subscriptions["MNQ"] = SimpleNamespace(
        config=SimpleNamespace(
            resolved_bar_use_rth=lambda _settings: False,
            subscription_id="MNQ",
            symbol="MNQ",
            enable_dom=False,
            enable_ticker=False,
            enable_latest_price=True,
            enable_bars=False,
        ),
        stream_started_at=lambda stream: monotonic() - 120.0,
    )
    service._stream_push_marks["MNQ"] = {
        "latest_price": datetime.now(timezone.utc)
    }
    service._latest_price["MNQ"] = {
        "subscription_id": "MNQ",
        "symbol": "MNQ",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "timestamp": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        "price": 21000.0,
    }
    monkeypatch.setattr("src.market_data.service.is_market_open", lambda *_, **__: True)

    snapshot = await service.health_snapshot()

    assert snapshot["stale_stream_count"] == 0


@pytest.mark.asyncio
async def test_health_snapshot_exposes_recovery_state(tmp_path) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_service_restart_attempt(reason="stream_restart_exhausted")
    await service._record_ib_restart_attempt(reason="ib_market_data_recovery")

    snapshot = await service.health_snapshot()

    assert snapshot["recovery"]["last_service_restart_reason"] == "stream_restart_exhausted"
    assert snapshot["recovery"]["last_ib_restart_reason"] == "ib_market_data_recovery"


@pytest.mark.asyncio
async def test_list_active_exposes_stream_restart_diagnostics() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    subscription_id = "MNQ"
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_latest_price=True,
    )
    handle = SimpleNamespace(
        config=config,
        stream_started_at=lambda stream: monotonic() - 60.0,
    )
    service._subscriptions[subscription_id] = handle
    service._subscription_owners[subscription_id] = {
        "owner": SimpleNamespace(dom=0, ticker=0, latest_price=1, bars=0, _references=[], reference_count=1, metadata_items=lambda: [], latest_attachment=None)
    }
    service._stream_push_marks[subscription_id] = {
        "latest_price": datetime.now(timezone.utc) - timedelta(seconds=5)
    }
    service._stream_resubscribe_attempts[subscription_id] = {"latest_price": 1}
    service._stream_restart_counts[subscription_id] = {"latest_price": 2}
    service._stream_restart_marks[subscription_id] = {
        "latest_price": datetime.now(timezone.utc) - timedelta(seconds=10)
    }
    service._latest_price[subscription_id] = {
        "subscription_id": subscription_id,
        "symbol": "MNQ",
        "observed_at": (datetime.now(timezone.utc) - timedelta(seconds=0.4)).isoformat(),
        "timestamp": (datetime.now(timezone.utc) - timedelta(seconds=1.8)).isoformat(),
        "price": 21001.25,
    }

    snapshots = await service.list_active()

    diagnostics = snapshots[0].streams["latest_price"]["diagnostics"]
    assert diagnostics["active"] is True
    assert diagnostics["restart_count"] == 2
    assert diagnostics["pending_restart_attempts"] == 1
    assert diagnostics["last_restarted_at"] is not None
    assert diagnostics["freshness_seconds"] is not None
    assert diagnostics["source_lag_seconds"] is not None


@pytest.mark.asyncio
async def test_watchdog_expires_stale_websocket_latest_price_owner() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(websocket_owner_ttl_seconds=30.0)
    )
    subscription_id = "MNQ"
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_ticker=False,
        enable_latest_price=True,
        enable_bars=False,
    )
    stop = AsyncMock()
    handle = SimpleNamespace(config=config, stop=stop)
    owner_state = SubscriptionFeatureState()
    owner_state.add_reference("ws:client-1", config)
    owner_state.latest_attachment.last_seen_at = datetime.now(timezone.utc) - timedelta(
        seconds=45
    )
    owner_state.record_activity(
        "latest_price",
        timestamp=datetime.now(timezone.utc),
    )
    service._subscriptions[subscription_id] = handle
    service._subscription_owners[subscription_id] = {"ws:client-1": owner_state}
    service._latest_price[subscription_id] = {
        "subscription_id": subscription_id,
        "symbol": "MNQ",
        "price": 21001.25,
    }
    service._stream_push_marks[subscription_id] = {
        "latest_price": datetime.now(timezone.utc) - timedelta(hours=2)
    }
    service._stream_restart_counts[subscription_id] = {"latest_price": 7}
    service._stream_stale_log_marks[subscription_id] = {
        "latest_price": datetime.now(timezone.utc)
    }

    await service._cleanup_expired_websocket_owners()

    stop.assert_awaited_once()
    assert "websocket_owner_ttl:ws:client-1" in stop.await_args.kwargs["reason"]
    assert subscription_id not in service._subscriptions
    assert subscription_id not in service._subscription_owners
    assert subscription_id not in service._latest_price
    assert subscription_id not in service._stream_push_marks
    assert subscription_id not in service._stream_restart_counts
    assert subscription_id not in service._stream_stale_log_marks


@pytest.mark.asyncio
async def test_watchdog_keeps_non_websocket_owner_past_websocket_ttl() -> None:
    service = MarketDataService(
        MarketDataServiceSettings(websocket_owner_ttl_seconds=30.0)
    )
    subscription_id = "MNQ"
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_ticker=False,
        enable_latest_price=True,
        enable_bars=False,
    )
    stop = AsyncMock()
    handle = SimpleNamespace(config=config, stop=stop)
    owner_state = SubscriptionFeatureState()
    owner_state.add_reference("strategy-service", config)
    owner_state.latest_attachment.last_seen_at = datetime.now(timezone.utc) - timedelta(
        seconds=45
    )
    service._subscriptions[subscription_id] = handle
    service._subscription_owners[subscription_id] = {"strategy-service": owner_state}

    await service._cleanup_expired_websocket_owners()

    stop.assert_not_awaited()
    assert subscription_id in service._subscriptions
    assert service._subscription_owners[subscription_id]["strategy-service"].latest_price == 1


@pytest.mark.asyncio
async def test_list_active_repairs_missing_bar_timeframe_from_active_key() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    subscription_id = "MNQ|bar_5m"
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=True,
        bar_timeframe="bar_5m",
    )
    config.bar_timeframe = None
    state = SubscriptionFeatureState()
    state.add_reference(
        "spec-deployment:4",
        MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            enable_dom=False,
            enable_ticker=False,
            enable_bars=True,
            bar_timeframe="bar_5m",
            metadata={"timeframe": "bar_5m"},
        ),
    )
    handle = SimpleNamespace(
        config=config,
        stream_started_at=lambda stream: monotonic() - 60.0,
        bar_task=SimpleNamespace(done=lambda: False),
        dom_task=None,
        ticker_task=None,
    )
    service._subscriptions[subscription_id] = handle
    service._subscription_owners[subscription_id] = {"spec-deployment:4": state}

    snapshots = await service.list_active(subscription_ids=[subscription_id])

    assert len(snapshots) == 1
    assert snapshots[0].config.subscription_id == subscription_id
    assert snapshots[0].config.bar_timeframe == "bar_5m"
    assert "spec-deployment:4" in snapshots[0].owners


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


def test_subscription_feature_state_reuses_same_owner_without_source_metadata() -> None:
    state = SubscriptionFeatureState()
    config = MarketDataSubscription(
        symbol="MNQ",
        enable_latest_price=True,
        enable_dom=False,
        enable_ticker=False,
        enable_bars=False,
    )

    state.add_reference("account-service::latest_price::default", config)
    state.add_reference("account-service::latest_price::default", config)

    assert state.reference_count == 1
    assert state.latest_price == 1


def test_subscription_feature_state_disables_matching_bar_timeframe_only() -> None:
    state = SubscriptionFeatureState()

    state.add_reference(
        "strategy-service",
        MarketDataSubscription(
            symbol="MNQ",
            enable_bars=True,
            metadata={"source": "Trend Coded Signal", "timeframe": "bar_5m"},
            bar_timeframe="bar_5m",
        ),
    )
    state.add_reference(
        "strategy-service",
        MarketDataSubscription(
            symbol="MNQ",
            enable_bars=True,
            metadata={"source": "Trend Coded Signal", "timeframe": "bar_1h"},
            bar_timeframe="bar_1h",
        ),
    )

    disabled = state.disable_streams(
        ("bars",),
        source="Trend Coded Signal",
        timeframe="bar_5m",
    )

    assert disabled is True
    assert state.bars == 1
    assert len(state._references) == 2
    references_by_timeframe = {
        attachment.timeframe: attachment for attachment in state._references
    }
    assert references_by_timeframe["bar_5m"].enable_bars is False
    assert references_by_timeframe["bar_1h"].enable_bars is True


def test_subscription_feature_state_removes_matching_bar_timeframe_only() -> None:
    state = SubscriptionFeatureState()

    state.add_reference(
        "strategy-service",
        MarketDataSubscription(
            symbol="MNQ",
            enable_bars=True,
            metadata={"source": "Trend Coded Signal", "timeframe": "bar_5m"},
            bar_timeframe="bar_5m",
        ),
    )
    state.add_reference(
        "strategy-service",
        MarketDataSubscription(
            symbol="MNQ",
            enable_bars=True,
            metadata={"source": "Trend Coded Signal", "timeframe": "bar_1h"},
            bar_timeframe="bar_1h",
        ),
    )

    removed = state.remove_reference(
        source="Trend Coded Signal",
        timeframe="bar_5m",
        streams=("bars",),
    )

    assert removed is not None
    assert removed.timeframe == "bar_5m"
    assert state.bars == 1
    assert len(state._references) == 1
    assert state._references[0].timeframe == "bar_1h"


@pytest.mark.asyncio
async def test_empty_bootstrap_waits_for_another_subscription_source(monkeypatch) -> None:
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
    assert attempts == 1
    assert subscription_id not in service._bootstrap_tasks
    await asyncio.sleep(.04)
    assert attempts == 1
    service._ensure_bootstrap_task(handle, reason="actual_reconnect")
    await service._bootstrap_tasks[subscription_id]
    assert attempts == 2


@pytest.mark.asyncio
async def test_bootstrap_starts_live_bar_stream_before_historical_completes(monkeypatch) -> None:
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

    bootstrap_started = asyncio.Event()
    release_bootstrap = asyncio.Event()
    live_bar_started = asyncio.Event()

    async def _fake_bootstrap(_handle) -> bool:
        bootstrap_started.set()
        await release_bootstrap.wait()
        return False

    def _fake_start_bar_stream(_handle) -> None:
        live_bar_started.set()

    monkeypatch.setattr(service, "_bootstrap_subscription", _fake_bootstrap)
    monkeypatch.setattr(
        service,
        "_maybe_start_bar_stream_after_bootstrap",
        _fake_start_bar_stream,
    )

    handle = SimpleNamespace(config=config)
    service._ensure_bootstrap_task(handle, reason="test")

    await asyncio.wait_for(bootstrap_started.wait(), timeout=0.2)
    await asyncio.wait_for(live_bar_started.wait(), timeout=0.2)

    release_bootstrap.set()
    await asyncio.wait_for(service._bootstrap_tasks[config.subscription_id], timeout=0.2)
    assert config.subscription_id not in service._bootstrap_tasks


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
        bar_timeframe="bar_1m",
    )
    stop_bar = AsyncMock()
    ensure_bootstrap = Mock()
    handle = SimpleNamespace(
        config=config,
        stop_bar_stream=stop_bar,
    )

    monkeypatch.setattr(service, "_ensure_bootstrap_task", ensure_bootstrap)
    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))

    await service._restart_stream(handle, "bars")

    stop_bar.assert_awaited_once()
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
    assert closed_payload["bar"]["start"] == datetime(
        2026, 4, 29, 11, 25, tzinfo=timezone.utc
    )
    assert closed_payload["bar"]["end"] == datetime(
        2026, 4, 29, 11, 30, tzinfo=timezone.utc
    )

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


@pytest.mark.asyncio
async def test_competing_live_session_clear_is_scoped_to_matching_subscription_stream() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    first_owner = SubscriptionFeatureState()
    second_owner = SubscriptionFeatureState()
    service._subscription_owners["MES"] = {"owner": first_owner}
    service._subscription_owners["MNQ"] = {"owner": second_owner}

    await service._record_competing_live_session(
        subscription_id="MES",
        symbol="MES",
        stream="ticker",
        error_text="Error 10197: competing live session",
    )
    await service._record_competing_live_session(
        subscription_id="MNQ",
        symbol="MNQ",
        stream="ticker",
        error_text="Error 10197: competing live session",
    )

    await service._mark_stream_push("MES", "ticker")

    snapshot = service._competing_live_session_snapshot()
    assert snapshot is not None
    assert snapshot["subscription_id"] == "MNQ"
    assert snapshot["active_session_count"] == 1


@pytest.mark.asyncio
async def test_competing_live_session_records_state_without_restart(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    service._ib_client = SimpleNamespace()

    request_restart = AsyncMock(return_value=True)
    restart_ib = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_emit_system_notification", notify)
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_: (False, 0.0))

    await service._record_competing_live_session(
        subscription_id="MNQ",
        symbol="MNQ",
        stream="ticker_snapshot",
        error_text="Error 10197: competing live session",
    )

    snapshot = service._competing_live_session_snapshot()
    assert snapshot is not None
    assert snapshot["symbol"] == "MNQ"
    assert snapshot["stream"] == "ticker_snapshot"
    assert snapshot["error_count"] == 1
    request_restart.assert_not_awaited()
    restart_ib.assert_not_awaited()
    notify.assert_awaited_once()
    assert notify.await_args.kwargs["level"] == "warning"
    assert notify.await_args.kwargs["metadata"]["reason"] == "ib_competing_live_session"
    assert notify.await_args.kwargs["metadata"]["symbol"] == "MNQ"


@pytest.mark.asyncio
async def test_competing_live_session_does_not_escalate_after_service_restart(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    service._ib_client = SimpleNamespace()
    await service._record_service_restart_attempt(reason="ib_competing_live_session")

    request_restart = AsyncMock(return_value=True)
    restart_ib = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_: (False, 0.0))

    await service._record_competing_live_session(
        subscription_id="MNQ",
        symbol="MNQ",
        stream="ticker_snapshot",
        error_text="Error 10197: competing live session",
    )

    request_restart.assert_not_awaited()
    restart_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_stream_escalates_competing_live_session_to_ib_restart(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_restart_threshold=1,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_competing_live_session(
        subscription_id="MNQ",
        symbol="MNQ",
        stream="ticker_snapshot",
        error_text="Error 10197: competing live session",
    )

    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
        bar_timeframe="bar_5m",
    )
    handle = SimpleNamespace(
        config=config,
        stop_bar_stream=AsyncMock(),
    )
    request_restart = AsyncMock(return_value=True)
    restart_ib = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)

    await service._restart_stream(handle, "bars")

    request_restart.assert_not_awaited()
    restart_ib.assert_awaited_once()
    assert restart_ib.await_args.kwargs["reason"] == "ib_market_data_recovery"
    assert restart_ib.await_args.kwargs["details"]["source"] == "stream_watchdog"
    handle.stop_bar_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_ib_healthcheck_ignores_competing_live_session_for_restart(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            ib_healthcheck_failure_threshold=1,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    await service._record_competing_live_session(
        subscription_id="MNQ",
        symbol="MNQ",
        stream="ticker_snapshot",
        error_text="Error 10197: competing live session",
    )

    request_restart = AsyncMock(return_value=True)
    restart_ib = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)

    await service._probe_ib_health()

    assert service._ib_health_failures == 0
    request_restart.assert_not_awaited()
    restart_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_request_service_restart_uses_backend_restart_url_and_persists_attempt(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"

    class _FakeResponse:
        status_code = 202
        text = '{"status":"accepted"}'

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            assert url == "http://backend:8000/services/market-data/restart"
            assert json["reason"] == "stream_restart_exhausted"
            return _FakeResponse()

    monkeypatch.setattr("src.market_data.service.httpx.AsyncClient", lambda **_: _FakeClient())

    restarted = await service._request_service_restart(
        reason="stream_restart_exhausted",
        details={"subscription_id": "MES", "stream": "ticker", "attempts": 6},
    )

    assert restarted is True
    payload = json.loads(service._recovery_state_path.read_text(encoding="utf-8"))
    assert payload["last_service_restart_reason"] == "stream_restart_exhausted"
    assert payload["last_service_restart_requested_at"]
    assert payload["service_restart_pending_escalation"] is True
    assert payload["service_restart_confirmed"] is True


@pytest.mark.asyncio
async def test_contract_qualification_unavailable_requests_broker_runner_restart(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            broker_runner_restart_enabled=True,
            broker_runner_restart_url=(
                "http://service-watchdog:8110/watchdog/actions/services/"
                "broker-runner/restart"
            ),
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    requested: list[tuple[str, dict]] = []

    async def _invoke(url, *, timeout, payload):
        requested.append((url, dict(payload)))
        return {"succeeded": True, "status_code": 202, "detail": "accepted"}

    monkeypatch.setattr("src.market_data.service.invoke_runtime_action", _invoke)

    restarted = await service._request_broker_runner_restart(
        reason="contract_qualification_unavailable",
        details={"subscription_id": "MNQ|bar_5m", "stream": "bars"},
    )
    cooled_down = await service._request_broker_runner_restart(
        reason="contract_qualification_unavailable",
        details={"subscription_id": "MNQ|bar_5m", "stream": "bars"},
        escalate_to_ib_on_cooldown=False,
    )

    assert restarted is True
    assert cooled_down is False
    assert requested == [
        (
            "http://service-watchdog:8110/watchdog/actions/services/broker-runner/restart",
            {
                "reason": "contract_qualification_unavailable",
                "source": "market-data:auto-recovery",
            },
        )
    ]


@pytest.mark.asyncio
async def test_broker_runner_restart_respects_persistent_cooldown_after_restart(
    monkeypatch,
    tmp_path,
) -> None:
    recovery_path = tmp_path / "recovery.json"
    previous = MarketDataService(MarketDataServiceSettings())
    previous._recovery_state_path = recovery_path
    await previous._record_broker_runner_restart_attempt(
        reason="contract_qualification_unavailable"
    )

    service = MarketDataService(
        MarketDataServiceSettings(
            broker_runner_restart_enabled=True,
            broker_runner_restart_url="http://watchdog/broker-runner/restart",
        )
    )
    service._recovery_state_path = recovery_path
    invoked = AsyncMock()
    monkeypatch.setattr("src.market_data.service.invoke_runtime_action", invoked)

    restarted = await service._request_broker_runner_restart(
        reason="contract_qualification_unavailable",
        escalate_to_ib_on_cooldown=False,
    )

    assert restarted is False
    invoked.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_broker_runner_restart_is_persistently_cooled_down(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            broker_runner_restart_enabled=True,
            broker_runner_restart_url="http://watchdog/broker-runner/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    invoked = AsyncMock(
        return_value={"succeeded": False, "status_code": 403, "detail": "blocked"}
    )
    monkeypatch.setattr("src.market_data.service.invoke_runtime_action", invoked)

    first = await service._request_broker_runner_restart(
        reason="contract_qualification_unavailable",
        escalate_to_ib_on_cooldown=False,
    )
    second = await service._request_broker_runner_restart(
        reason="contract_qualification_unavailable",
        escalate_to_ib_on_cooldown=False,
    )

    assert first is False
    assert second is False
    invoked.assert_awaited_once()
    state = json.loads(service._recovery_state_path.read_text(encoding="utf-8"))
    assert state["last_broker_runner_restart_requested_at"]


@pytest.mark.asyncio
async def test_broker_runner_restart_cooldown_escalates_to_ordered_ib_recovery(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            broker_runner_restart_enabled=True,
            broker_runner_restart_url=(
                "http://service-watchdog:8110/watchdog/actions/services/"
                "broker-runner/restart"
            ),
        )
    )
    service._last_broker_runner_restart_at = monotonic()
    ordered_recovery = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "_restart_ib_gateway", ordered_recovery)

    recovered = await service._request_broker_runner_restart(
        reason="contract_qualification_unavailable",
        details={"subscription_id": "MNQ|bar_5m", "stream": "bars"},
    )

    assert recovered is True
    ordered_recovery.assert_awaited_once()
    assert ordered_recovery.await_args.kwargs["reconnect_client"] is True
    assert (
        ordered_recovery.await_args.kwargs["reason"]
        == "broker_runner_restart_cooldown_with_qualification_failure"
    )


@pytest.mark.asyncio
async def test_broker_runner_cooldown_does_not_restart_ib_for_active_ccxt_adapter(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            broker_runner_restart_enabled=True,
            broker_runner_restart_url="http://watchdog/broker-runner/restart",
        )
    )
    service._last_broker_runner_restart_at = monotonic()
    service._broker_manifest_cache = {"adapter_id": "ibkr_paper"}

    class _CCXTBrokerClient:
        async def get_manifest(self):
            return {"adapter_id": "ccxt_crypto", "environment": "PAPER"}

    service._ib_client = _CCXTBrokerClient()
    ib_restart = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "_restart_ib_gateway_locked", ib_restart)

    recovered = await service._request_broker_runner_restart(
        reason="contract_qualification_unavailable",
        details={"subscription_id": "BTC-USDT|bar_5m", "stream": "bars"},
    )

    assert recovered is False
    assert service._broker_manifest_cache["adapter_id"] == "ccxt_crypto"
    ib_restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordered_recovery_forces_broker_runner_restart_past_local_cooldown(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            broker_runner_restart_enabled=True,
            broker_runner_restart_url="http://watchdog/broker-runner/restart",
        )
    )
    service._last_broker_runner_restart_at = monotonic()
    invoked = AsyncMock(
        return_value={"succeeded": True, "status_code": 200, "detail": "restarted"}
    )
    monkeypatch.setattr("src.market_data.service.invoke_runtime_action", invoked)

    restarted = await service._request_broker_runner_restart(
        reason="post_ib_gateway_restart",
        force=True,
        escalate_to_ib_on_cooldown=False,
    )

    assert restarted is True
    invoked.assert_awaited_once()


@pytest.mark.asyncio
async def test_ib_restart_rebuilds_broker_runner_then_market_data(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
            ib_restart_post_restart_grace_seconds=1.0,
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    ordered_steps: list[str] = []

    async def _invoke_ib_restart(*_args, **_kwargs):
        ordered_steps.append("ib_gateway")
        return {"succeeded": True, "status_code": 200, "detail": "restarted"}

    async def _restart_broker_runner(*, reason, details, force, escalate_to_ib_on_cooldown):
        assert reason == "post_ib_gateway_restart"
        assert details["ib_restart_reason"] == "qualification_timeout"
        assert force is True
        assert escalate_to_ib_on_cooldown is False
        ordered_steps.append("broker_runner")
        return True

    async def _restart_market_data(*, reason, details, force):
        assert reason == "post_ib_gateway_broker_runner_restart"
        assert details["ib_restart_reason"] == "qualification_timeout"
        assert force is True
        ordered_steps.append("market_data")
        return True

    async def _skip_sleep(_seconds):
        return None

    monkeypatch.setattr(service, "_invoke_ib_restart", _invoke_ib_restart)
    monkeypatch.setattr(service, "_request_broker_runner_restart", _restart_broker_runner)
    monkeypatch.setattr(service, "_request_service_restart", _restart_market_data)
    monkeypatch.setattr("src.market_data.service.asyncio.sleep", _skip_sleep)

    recovered = await service._restart_ib_gateway(
        reason="qualification_timeout",
        details={"subscription_id": "MNQ|bar_1h"},
        reconnect_client=True,
    )

    assert recovered is True
    assert ordered_steps == ["ib_gateway", "broker_runner", "market_data"]


@pytest.mark.asyncio
async def test_ib_restart_is_single_flight_and_persistently_cooled_down(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(ib_healthcheck_alert_cooldown_seconds=3600.0)
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    entered = asyncio.Event()
    release = asyncio.Event()
    attempts: list[str] = []

    async def _restart_locked(*, reason, details, reconnect_client):
        attempts.append(reason)
        await service._record_ib_restart_attempt(reason=reason)
        entered.set()
        await release.wait()
        return True

    monkeypatch.setattr(service, "_restart_ib_gateway_locked", _restart_locked)

    first = asyncio.create_task(
        service._restart_ib_gateway(
            reason="qualification_timeout",
            reconnect_client=True,
        )
    )
    await entered.wait()
    second = asyncio.create_task(
        service._restart_ib_gateway(
            reason="qualification_timeout",
            reconnect_client=True,
        )
    )
    release.set()

    assert await first is True
    assert await second is False
    assert attempts == ["qualification_timeout"]

    restarted_service = MarketDataService(
        MarketDataServiceSettings(ib_healthcheck_alert_cooldown_seconds=3600.0)
    )
    restarted_service._recovery_state_path = service._recovery_state_path
    locked_restart = AsyncMock(return_value=True)
    monkeypatch.setattr(
        restarted_service,
        "_restart_ib_gateway_locked",
        locked_restart,
    )

    assert (
        await restarted_service._restart_ib_gateway(
            reason="qualification_timeout",
            reconnect_client=True,
        )
        is False
    )
    locked_restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_ib_health_alert_escalates_to_ib_restart_after_recent_service_restart(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    service._ib_health_failures = 4
    await service._record_service_restart_attempt(reason="ib_healthcheck_failure")

    request_restart = AsyncMock(return_value=True)
    invoke_ib_restart = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_invoke_ib_restart", invoke_ib_restart)

    await service._handle_ib_health_alert(RuntimeError("competing live session persisted"))

    request_restart.assert_not_awaited()
    invoke_ib_restart.assert_awaited_once_with(
        "http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        reason="ib_market_data_recovery",
        timeout=360.0,
    )


@pytest.mark.asyncio
async def test_ib_health_alert_enters_ordered_recovery_without_market_data_first(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._ib_health_failures = 4
    request_restart = AsyncMock(return_value=True)
    restart_ib = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)

    await service._handle_ib_health_alert(RuntimeError("IB connection lost"))

    request_restart.assert_not_awaited()
    restart_ib.assert_awaited_once_with(
        reason="ib_market_data_recovery",
        details={"failure_count": 4, "error": "IB connection lost"},
        reconnect_client=True,
    )


@pytest.mark.asyncio
async def test_request_service_restart_timeout_persists_pending_escalation(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr("src.market_data.service.httpx.AsyncClient", lambda **_: _FakeClient())

    restarted = await service._request_service_restart(
        reason="stream_restart_exhausted",
        details={"subscription_id": "MNQ", "stream": "ticker", "attempts": 6},
    )

    assert restarted is True
    payload = json.loads(service._recovery_state_path.read_text(encoding="utf-8"))
    assert payload["last_service_restart_reason"] == "stream_restart_exhausted"
    assert payload["last_service_restart_requested_at"]
    assert payload["service_restart_pending_escalation"] is True
    assert payload["service_restart_confirmed"] is True
    assert await service._has_recent_service_restart_attempt() is True


@pytest.mark.asyncio
async def test_request_service_restart_emits_system_notification(
    monkeypatch,
    tmp_path,
) -> None:
    pushes: list[tuple[str, str]] = []

    class _FakePipeline:
        def lpush(self, key, payload):
            pushes.append((key, payload))
            return self

        def ltrim(self, *_args, **_kwargs):
            return self

        def expire(self, *_args, **_kwargs):
            return self

        async def execute(self):
            return True

    class _FakeRedisClient:
        async def lrange(self, *_args, **_kwargs):
            return []

        def pipeline(self):
            return _FakePipeline()

        async def publish(self, channel, payload):
            pushes.append((channel, payload))
            return 1

    class _FakeRedisManager:
        async def get_client(self):
            return _FakeRedisClient()

    service = MarketDataService(
        MarketDataServiceSettings(
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
        ),
        redis_manager=_FakeRedisManager(),
    )
    service._recovery_state_path = tmp_path / "recovery.json"

    class _FakeResponse:
        status_code = 202
        text = '{"status":"accepted"}'

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            assert url == "http://backend:8000/services/market-data/restart"
            assert json["reason"] == "stream_restart_exhausted"
            return _FakeResponse()

    monkeypatch.setattr("src.market_data.service.httpx.AsyncClient", lambda **_: _FakeClient())

    restarted = await service._request_service_restart(
        reason="stream_restart_exhausted",
        details={"subscription_id": "MNQ", "symbol": "MNQ", "stream": "latest_price", "attempts": 3},
    )

    assert restarted is True
    assert pushes
    key, payload = pushes[0]
    assert key == "notifications:system"
    notification = json.loads(payload)
    assert notification["title"] == "市场数据恢复通知"
    assert "market-data 自动恢复已升级为market-data 服务重启" in notification["message"]
    assert notification["metadata"]["action"] == "service_restart"
    assert notification["metadata"]["stream"] == "latest_price"
    channel, event_payload = pushes[1]
    assert channel == "notifications"
    assert json.loads(event_payload)["id"] == notification["id"]


@pytest.mark.asyncio
async def test_persistent_stale_latest_price_waits_for_equity_market_open(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(stream_watchdog_stale_restart_after_seconds=30.0)
    )
    config = MarketDataSubscription(
        symbol="SPY",
        sec_type="STK",
        exchange="SMART",
        enable_latest_price=True,
        enable_ticker=False,
        enable_dom=False,
        enable_bars=False,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    restart_ib = AsyncMock()
    request_service_restart = AsyncMock()
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_request_service_restart", request_service_restart)
    monkeypatch.setattr(
        service,
        "_live_market_data_paused",
        lambda **_kwargs: (True, 1200.0),
    )

    escalated = await service._escalate_persistent_stale_stream(
        handle,
        "latest_price",
        staleness_seconds=120.0,
    )

    assert escalated is True
    restart_ib.assert_not_awaited()
    request_service_restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_persistent_stale_latest_price_skips_disabled_symbol_recovery(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(stream_watchdog_stale_restart_after_seconds=30.0)
    )
    config = MarketDataSubscription(
        symbol="IBKR",
        sec_type="STK",
        exchange="SMART",
        enable_latest_price=True,
        enable_ticker=False,
        enable_dom=False,
        enable_bars=False,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    restart_ib = AsyncMock()
    request_service_restart = AsyncMock()
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_request_service_restart", request_service_restart)
    monkeypatch.setattr(
        service,
        "_live_market_data_paused",
        lambda **_kwargs: (False, 0.0),
    )

    escalated = await service._escalate_persistent_stale_stream(
        handle,
        "latest_price",
        staleness_seconds=120.0,
    )

    assert escalated is True
    restart_ib.assert_not_awaited()
    request_service_restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_persistent_stale_latest_price_warming_does_not_restart(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_stale_restart_after_seconds=30.0,
            latest_price_max_delay_seconds=30.0,
        )
    )
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_latest_price=True,
        enable_ticker=False,
        enable_dom=False,
        enable_bars=False,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    handle.ticker_started_at = monotonic() - 45.0
    restart_ib = AsyncMock()
    request_service_restart = AsyncMock()
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_request_service_restart", request_service_restart)
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_: (False, 0.0))

    escalated = await service._escalate_persistent_stale_stream(
        handle,
        "latest_price",
        staleness_seconds=45.0,
    )

    assert escalated is True
    restart_ib.assert_not_awaited()
    request_service_restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_persistent_stale_latest_price_uses_stream_only_recovery(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_stale_restart_after_seconds=30.0,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_latest_price=True,
        enable_ticker=False,
        enable_dom=False,
        enable_bars=False,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    handle.ticker_started_at = monotonic() - 600.0
    restart_ib = AsyncMock()
    request_service_restart = AsyncMock()
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_request_service_restart", request_service_restart)
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_: (False, 0.0))

    escalated = await service._escalate_persistent_stale_stream(
        handle,
        "latest_price",
        staleness_seconds=600.0,
    )

    assert escalated is False
    restart_ib.assert_not_awaited()
    request_service_restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_latest_price_snapshot_fallback_publishes_and_resets_attempts(
    monkeypatch,
) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        local_symbol="MNQU6",
        enable_latest_price=True,
        enable_ticker=False,
        enable_dom=False,
        enable_bars=False,
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    payload = {
        "subscription_id": "MNQ",
        "symbol": "MNQ",
        "local_symbol": "MNQU6",
        "price": 28065.0,
        "observed_at": "2026-07-27T15:20:00+00:00",
    }
    fetch_snapshot = AsyncMock(return_value=payload)
    publish = AsyncMock()
    mark_stream_push = AsyncMock()
    monkeypatch.setattr(service, "_fetch_latest_price_snapshot", fetch_snapshot)
    monkeypatch.setattr(service, "_publish", publish)
    monkeypatch.setattr(service, "_mark_stream_push", mark_stream_push)
    service._stream_resubscribe_attempts["MNQ"] = {"latest_price": 5}

    recovered = await service._recover_stale_latest_price_from_snapshot(handle)

    assert recovered is True
    publish.assert_awaited_once_with(
        config.latest_price_channel_name(service.settings),
        {**payload, 'delivery_kind':'READ'},
    )
    assert 'delivery_kind' not in payload  # Original read evidence is immutable.
    mark_stream_push.assert_awaited_once_with("MNQ", "latest_price", delivery_kind='READ')
    assert "MNQ" not in service._stream_resubscribe_attempts

    deferred = await service._recover_stale_latest_price_from_snapshot(handle)

    assert deferred is False
    fetch_snapshot.assert_awaited_once()


@pytest.mark.asyncio
async def test_latest_price_restart_exhaustion_escalates_to_service_restart(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_restart_threshold=1,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
        )
    )
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_latest_price=True,
        enable_ticker=False,
        enable_dom=False,
        enable_bars=False,
    )
    stop_ticker = AsyncMock(return_value=True)
    start_ticker = Mock()
    handle = SimpleNamespace(
        config=config,
        stop_ticker_stream=stop_ticker,
        ensure_ticker_stream_started=start_ticker,
    )
    request_service_restart = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "_request_service_restart", request_service_restart)

    await service._restart_stream(handle, "latest_price")

    request_service_restart.assert_awaited_once_with(
        reason="stream_restart_exhausted",
        details={
            "subscription_id": "MNQ",
            "symbol": "MNQ",
            "stream": "latest_price",
            "attempts": 1,
        },
    )
    stop_ticker.assert_not_awaited()
    start_ticker.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_ticker_snapshot_skips_ib_when_market_is_closed(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="SPY",
        sec_type="STK",
        exchange="SMART",
        enable_ticker=True,
        enable_dom=False,
        enable_bars=False,
    )

    ensure_ib_client = AsyncMock(side_effect=AssertionError("IB should not be called"))
    store_passive = AsyncMock()

    monkeypatch.setattr(service, "_ensure_ib_client", ensure_ib_client)
    monkeypatch.setattr(service, "_store_passive_config", store_passive)
    monkeypatch.setattr(
        service,
        "_live_market_data_paused",
        lambda **_: (True, 3600.0),
    )

    payload = await service._fetch_ticker_snapshot(
        config=config,
        is_active=False,
        symbol="SPY",
        sec_type="STK",
        exchange="SMART",
        currency="USD",
        local_symbol=None,
        snapshot=True,
    )

    assert payload is not None
    assert payload["reason"] == "market_closed"
    ensure_ib_client.assert_not_awaited()
    store_passive.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetch_ticker_snapshot_uses_cached_price_when_market_is_closed(monkeypatch) -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="SPY",
        sec_type="STK",
        exchange="SMART",
        enable_ticker=True,
        enable_dom=False,
        enable_bars=False,
    )
    service._latest_ticker[config.subscription_id] = {
        "subscription_id": config.subscription_id,
        "symbol": "SPY",
        "sec_type": "STK",
        "exchange": "SMART",
        "status": "ok",
        "timestamp": "2026-05-29T20:00:00+00:00",
        "last": 521.25,
    }

    ensure_ib_client = AsyncMock(side_effect=AssertionError("IB should not be called"))
    monkeypatch.setattr(service, "_ensure_ib_client", ensure_ib_client)
    monkeypatch.setattr(service, "_store_passive_config", AsyncMock())
    monkeypatch.setattr(
        service,
        "_live_market_data_paused",
        lambda **_: (True, 3600.0),
    )

    payload = await service._fetch_ticker_snapshot(
        config=config,
        is_active=False,
        symbol="SPY",
        sec_type="STK",
        exchange="SMART",
        currency="USD",
        local_symbol=None,
        snapshot=True,
    )

    assert payload is not None
    assert payload["status"] == "ok"
    assert payload["reason"] == "market_closed_cached"
    assert payload["last"] == 521.25
    ensure_ib_client.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_stream_waits_for_runner_after_observed_disconnect(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_restart_threshold=1,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    runner_read = AsyncMock(return_value={"connected": False})
    service._ib_client = SimpleNamespace(
        read_connection_state=runner_read,
        connection_state_snapshot=lambda: {"connected": True},
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_service_restart_attempt(reason="stream_restart_exhausted")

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
    handle = SimpleNamespace(
        config=config,
        stop_dom_stream=stop_dom,
        ensure_dom_stream_started=start_dom,
    )

    request_restart = AsyncMock(return_value=False)
    handle_ib_health_alert = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_handle_ib_health_alert", handle_ib_health_alert)

    await service._restart_stream(handle, "dom")

    request_restart.assert_awaited_once()
    runner_read.assert_awaited_once()
    assert service._ib_health_failures == 1
    handle_ib_health_alert.assert_not_awaited()
    stop_dom.assert_not_awaited()
    start_dom.assert_not_called()


@pytest.mark.asyncio
async def test_restart_stream_rebuilds_bar_when_ib_has_reconnected_after_service_restart(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(stream_watchdog_restart_threshold=1)
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_bars=True,
        enable_dom=False,
        enable_ticker=False,
        bar_timeframe="bar_5m",
    )
    stop_bars = AsyncMock(return_value=True)
    handle = SimpleNamespace(config=config, stop_bar_stream=stop_bars)
    ensure_bootstrap = Mock()
    monkeypatch.setattr(service, "_ensure_bootstrap_task", ensure_bootstrap)
    monkeypatch.setattr(service, "_request_service_restart", AsyncMock(return_value=False))
    monkeypatch.setattr(
        service,
        "_has_recent_service_restart_attempt",
        AsyncMock(return_value=True),
    )
    health_alert = AsyncMock()
    monkeypatch.setattr(service, "_handle_ib_health_alert", health_alert)

    await service._restart_stream(handle, "bars")

    health_alert.assert_not_awaited()
    stop_bars.assert_awaited_once()
    ensure_bootstrap.assert_called_once_with(handle, reason="stream_restart")


@pytest.mark.asyncio
async def test_persistent_stale_bar_restarts_only_the_stream_when_broker_connected(monkeypatch) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_timeout=30.0,
            stream_watchdog_stale_restart_after_seconds=120.0,
            stream_watchdog_stale_restart_cooldown_seconds=300.0,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
        )
    )
    service._ib_client = SimpleNamespace(
        connection_state_snapshot=lambda: {"connected": True}
    )
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
        bar_timeframe="bar_1m",
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    service._subscriptions[config.subscription_id] = handle
    service._subscription_owners[config.subscription_id] = {
        "spec-deployment:8": SubscriptionFeatureState(bars=1)
    }
    service._stream_push_marks[config.subscription_id] = {
        "bars": datetime.now(timezone.utc) - timedelta(seconds=180)
    }

    request_restart = AsyncMock(return_value=True)
    restart_stream = AsyncMock()
    restart_ib = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_stream", restart_stream)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_: (False, 0.0))

    await service._check_stream_activity(timeout_seconds=30.0)

    request_restart.assert_not_awaited()
    restart_ib.assert_not_awaited()
    restart_stream.assert_awaited_once_with(handle, "bars", force=True)


@pytest.mark.asyncio
async def test_persistent_stale_bar_uses_ordered_recovery_after_repeated_broker_disconnect(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_timeout=30.0,
            stream_watchdog_stale_restart_after_seconds=120.0,
            stream_watchdog_stale_restart_cooldown_seconds=300.0,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_service_restart_attempt(reason="stream_restart_exhausted")
    runner_read = AsyncMock(return_value={"connected": False})
    service._ib_client = SimpleNamespace(
        read_connection_state=runner_read,
        connection_state_snapshot=lambda: {"connected": True},
    )
    service._ib_health_failures = service.settings.ib_healthcheck_failure_threshold
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
        bar_timeframe="bar_1m",
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    service._subscriptions[config.subscription_id] = handle
    service._subscription_owners[config.subscription_id] = {
        "spec-deployment:8": SubscriptionFeatureState(bars=1)
    }
    service._stream_push_marks[config.subscription_id] = {
        "bars": datetime.now(timezone.utc) - timedelta(seconds=180)
    }

    request_restart = AsyncMock(return_value=False)
    restart_ib = AsyncMock(return_value=True)
    restart_stream = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_restart_stream", restart_stream)
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_: (False, 0.0))

    await service._check_stream_activity(timeout_seconds=30.0)

    request_restart.assert_not_awaited()
    runner_read.assert_awaited_once()
    restart_ib.assert_awaited_once()
    assert restart_ib.await_args.kwargs["reason"] == "ib_market_data_recovery"
    assert restart_ib.await_args.kwargs["details"]["failure_count"] > 0
    restart_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_persistent_stale_bar_defers_rebuild_while_runner_is_unreachable(
    monkeypatch,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            stream_watchdog_timeout=30.0,
            stream_watchdog_stale_restart_after_seconds=120.0,
            stream_watchdog_stale_restart_cooldown_seconds=300.0,
            service_self_restart_enabled=True,
            service_self_restart_url="http://backend:8000/services/market-data/restart",
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_dom=False,
        enable_bars=True,
        enable_ticker=False,
        bar_timeframe="bar_1m",
    )
    handle = _SubscriptionHandle(service=service, config=config, contract=object())
    runner_read = AsyncMock(side_effect=httpx.ConnectError("runner unavailable"))
    service._ib_client = SimpleNamespace(read_connection_state=runner_read)
    request_restart = AsyncMock(return_value=False)
    restart_ib = AsyncMock(return_value=False)
    handle_ib_health_alert = AsyncMock()
    monkeypatch.setattr(service, "_request_service_restart", request_restart)
    monkeypatch.setattr(service, "_restart_ib_gateway", restart_ib)
    monkeypatch.setattr(service, "_handle_ib_health_alert", handle_ib_health_alert)
    monkeypatch.setattr(service, "_live_market_data_paused", lambda **_: (False, 0.0))

    escalated = await service._escalate_persistent_stale_stream(
        handle,
        "bars",
        staleness_seconds=180.0,
    )

    assert escalated is True
    request_restart.assert_not_awaited()
    runner_read.assert_awaited_once()
    assert service._ib_health_failures == 1
    restart_ib.assert_not_awaited()
    handle_ib_health_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_invoke_ib_restart_clears_pending_service_restart_escalation(
    monkeypatch,
    tmp_path,
) -> None:
    service = MarketDataService(
        MarketDataServiceSettings(
            ib_restart_url="http://service-watchdog:8110/watchdog/actions/ib-gateway/restart",
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    await service._record_service_restart_attempt(reason="stream_restart_exhausted")

    async def _fake_invoke_runtime_action(url, timeout, payload=None):
        assert url == "http://service-watchdog:8110/watchdog/actions/ib-gateway/restart"
        assert payload == {
            "reason": "ib_market_data_recovery",
            "source": "market-data:auto-recovery",
        }
        return {"succeeded": True, "status_code": 202, "detail": "accepted"}

    monkeypatch.setattr("src.market_data.service.invoke_runtime_action", _fake_invoke_runtime_action)

    await service._invoke_ib_restart(
        "http://service-watchdog:8110/watchdog/actions/ib-gateway/restart"
    )

    payload = json.loads(service._recovery_state_path.read_text(encoding="utf-8"))
    assert payload["service_restart_pending_escalation"] is False
    assert payload["last_ib_restart_reason"] == "ib_market_data_recovery"
    assert payload["last_ib_restart_requested_at"]


@pytest.mark.asyncio
async def test_automatic_recovery_waits_for_slow_broker_restart(monkeypatch, tmp_path):
    service = MarketDataService(
        MarketDataServiceSettings(
            ib_restart_url="http://watchdog/ib-gateway/restart",
            broker_runner_restart_url="http://watchdog/broker-runner/restart",
            ib_restart_timeout_seconds=10.0,
        )
    )
    service._recovery_state_path = tmp_path / "recovery.json"
    steps = []

    async def gateway(*args, **kwargs):
        steps.append("gateway")
        return {"succeeded": True, "status_code": 200}

    async def invoke(url, *, timeout, payload):
        # Reproduce the observed 10.35s synchronous watchdog restart without
        # sleeping or touching a running service. The old 10s budget aborts
        # the chain before subscriptions can be restored.
        if timeout <= 10.35:
            raise httpx.ReadTimeout("broker restart still in progress")
        steps.append("broker")
        return {"succeeded": True, "status_code": 200}

    async def market_data(*args, **kwargs):
        steps.append("market-data")
        return True

    monkeypatch.setattr(service, "_invoke_ib_restart", gateway)
    monkeypatch.setattr("src.market_data.service.invoke_runtime_action", invoke)
    monkeypatch.setattr(service, "_request_service_restart", market_data)
    monkeypatch.setattr("src.market_data.service.asyncio.sleep", AsyncMock())
    assert await service._restart_ib_gateway_locked(
        reason="persistent_bar_stream_stale",
        details={"subscription_id": "MNQ|bar_1h"},
        reconnect_client=True,
    )
    assert steps == ["gateway", "broker", "market-data"]
