import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market_data import service as module
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.daily_sessions import paxos_daily_session
from src.market_data.routes import market as market_routes

UTC = timezone.utc


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [1, 5])
async def test_historical_chunk_overlap_keeps_full_bars_and_excludes_truncated_tails(
    monkeypatch, minutes
):
    interval = timedelta(minutes=minutes)
    base = datetime(2026, 9, 14, 12, tzinfo=timezone.utc)
    start = base + timedelta(seconds=15)
    end = base + interval * 5 + timedelta(seconds=15)
    chunks = [
        (start, base + interval * 2 + timedelta(seconds=15)),
        (base + interval * 3 + timedelta(seconds=15), end),
    ]
    monkeypatch.setattr(
        module, "iter_future_chunk_ranges", lambda *a, **kw: iter(chunks)
    )
    calls = []

    async def history(_contract, *, end_datetime, duration, **kwargs):
        stop = datetime.fromisoformat(end_datetime)
        seconds = int(duration.split()[0])
        begin = stop - timedelta(seconds=seconds)
        calls.append((begin, stop))
        rows = []
        for i in range(-1, 7):
            stamp = base + interval * i
            if stamp + interval > begin and stamp < stop:
                complete = stamp >= begin and stamp + interval <= stop
                rows.append(
                    SimpleNamespace(
                        time=stamp,
                        open=1,
                        high=1,
                        low=1,
                        close=1,
                        volume=100 if complete else 1,
                        wap=None,
                        count=None,
                    )
                )
        return rows

    service = module.MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol="MNQ", sec_type="FUT", enable_bars=False)
    monkeypatch.setattr(
        service, "_resolve_subscription", AsyncMock(return_value=(config, False))
    )
    monkeypatch.setattr(
        service, "_resolve_contract", AsyncMock(return_value=SimpleNamespace())
    )
    monkeypatch.setattr(
        service,
        "_ensure_ib_client",
        AsyncMock(return_value=SimpleNamespace(get_historical_data=history)),
    )

    rows = await service.fetch_direct_bars(
        "MNQ", timeframe=f"bar_{minutes}m", start=start, end=end
    )

    assert [row["timestamp"] for row in rows] == [
        (base + interval * i).isoformat() for i in range(1, 5)
    ]
    assert all(row["volume"] == 100 for row in rows)
    assert calls[0][1] == chunks[0][1] + interval
    assert calls[-1][1] == end


@pytest.mark.asyncio
async def test_mnq_daily_backfill_refreshes_closed_session_without_caching_next_session(monkeypatch):
    as_of = datetime(2026, 11, 20, 2, tzinfo=UTC)
    prior_day = datetime(2026, 11, 19, 5, tzinfo=UTC)
    active_day = datetime(2026, 11, 20, 5, tzinfo=UTC)
    stale = {"timestamp": prior_day.isoformat(), "open": 27174.25, "close": 27707.5}
    rows = [
        SimpleNamespace(time=stamp, open=open_, high=27838, low=26435.25,
                        close=close, volume=volume, wap=None, count=None)
        for stamp, open_, close, volume in (
            (prior_day, 27174.25, 26600.25, 5201902),
            (active_day, 26599.25, 26430.5, 371294),
        )
    ]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return as_of.astimezone(tz) if tz else as_of.replace(tzinfo=None)

    monkeypatch.setattr(market_routes, "datetime", Clock)
    service = module.MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol="MNQ", sec_type="FUT")
    history = AsyncMock(return_value=rows)
    monkeypatch.setattr(service, "_resolve_subscription", AsyncMock(return_value=(config, False)))
    monkeypatch.setattr(service, "_resolve_contract", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(service, "_active_broker_adapter_id", AsyncMock(return_value="ibkr_paper"))
    monkeypatch.setattr(service, "_ensure_ib_client", AsyncMock(return_value=SimpleNamespace(get_historical_data=history)))
    manager = SimpleNamespace(read_bars=AsyncMock(return_value=[stale]), store_bars=AsyncMock())
    publisher = SimpleNamespace(publish=AsyncMock())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        market_data_service=service,
        history_cache_manager=manager,
        resources=SimpleNamespace(redis_pubsub=publisher, market_data_service_settings=service.settings),
    )))

    payload = await market_routes.get_historical(
        request, symbol="MNQ", timeframe="bar_1d", start=prior_day, end=as_of,
        source=None, timezone=None, stream=False, schedule_backfill=True,
        service=SimpleNamespace(), default_timeframe="bar_1m",
    )
    assert payload["items"][0]["close"] == stale["close"]
    await market_routes._IB_HISTORICAL_BACKFILL_TASKS[("MNQ", "bar_1d")]
    assert history.await_count == 1
    stored, = manager.store_bars.await_args.kwargs["bars"]
    assert stored["timestamp"] == prior_day
    assert stored["close"] == 26600.25
    assert stored["is_closed"] is True
    assert stored["start"] == "2026-11-18T23:00:00+00:00"
    assert stored["end"] == "2026-11-19T22:00:00+00:00"
    assert publisher.publish.await_args.args[1]["bars"] == [stored]


@pytest.mark.asyncio
async def test_mnq_evening_daily_stream_only_sends_active_session_to_chart(monkeypatch):
    as_of = datetime(2026, 11, 20, 2, tzinfo=UTC)
    stamp = datetime(2026, 11, 20, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return as_of.astimezone(tz) if tz else as_of.replace(tzinfo=None)

    monkeypatch.setattr(module, "datetime", Clock)
    service = module.MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol="MNQ", sec_type="FUT", bar_timeframe="bar_1d")
    handle = SimpleNamespace(config=config)
    publish = AsyncMock()
    monkeypatch.setattr(service, "_publish", publish)
    bar = SimpleNamespace(time=stamp, open=26599.25, high=26606, low=26371.25,
                          close=26430.5, volume=371294, wap=None, count=None)
    daily_session = service._native_daily_session(config, "bar_1d", False)
    await service._handle_bar_update(handle, bar, daily_session=daily_session)

    channel, payload = publish.await_args.args
    assert channel.endswith("market_data.backfill.history")
    assert payload["timeframe"] == "bar_1d"
    preview, = payload["bars"]
    assert preview["timestamp"] == stamp.isoformat()
    assert preview["close"] == 26430.5
    assert preview["is_closed"] is False
    assert config.subscription_id not in service._latest_bar
    assert config.subscription_id not in service._bar_watermarks


@pytest.mark.asyncio
@pytest.mark.parametrize("hour, label_day, expects_preview", [
    (15, 20, True),  # Friday, during the regular session
    (22, 20, True),  # Friday, during the extended session
    (15, 21, False),  # Saturday
])
async def test_us_equity_daily_preview_respects_the_session(monkeypatch, hour, label_day, expects_preview):
    stamp = datetime(2026, 11, label_day, 5, tzinfo=UTC)
    as_of = stamp.replace(hour=hour)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return as_of.astimezone(tz)

    monkeypatch.setattr(module, "datetime", Clock)
    service = module.MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="NVDA", exchange="SMART", currency="USD", bar_timeframe="bar_1d",
    )
    publish = AsyncMock()
    monkeypatch.setattr(service, "_publish", publish)
    bar = SimpleNamespace(time=stamp, open=143.94, high=144.69, low=124.51,
                          close=130.01, volume=466523641, wap=None, count=None)
    await service._handle_bar_update(
        SimpleNamespace(config=config), bar,
        daily_session=service._native_daily_session(config, "bar_1d", False),
    )
    assert publish.await_count == int(expects_preview)
    if expects_preview:
        preview, = publish.await_args.args[1]["bars"]
        assert preview["timestamp"] == stamp.isoformat()
        assert preview["open"] == 143.94
        assert preview["close"] == 130.01
        assert preview["is_closed"] is False
    assert not service._latest_bar
    assert not service._bar_watermarks


@pytest.mark.asyncio
async def test_paxos_daily_chart_rebuilds_weekend_and_updates_the_actual_session(monkeypatch):
    as_of = datetime(2026, 11, 21, 7, 21, tzinfo=UTC)
    friday_label, friday_open, friday_close = paxos_daily_session(as_of - timedelta(days=1))
    saturday_label, saturday_open, saturday_close = paxos_daily_session(as_of)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return as_of.astimezone(tz)

    monkeypatch.setattr(module, "datetime", Clock)
    def hourly(stamp, open_, high, low, close, volume):
        return SimpleNamespace(time=stamp, open=open_, high=high, low=low, close=close, volume=volume)

    bars = [
        hourly(friday_open - timedelta(hours=2), 63150, 63777, 62500, 63000, 200),
        hourly(friday_open, 62000, 62157, 61360.25, 61471.5, 15),
        hourly(friday_close - timedelta(hours=1), 58473, 58705.5, 57673.75, 58353.25, 120),
        hourly(saturday_open, 58395.25, 59297, 58078.25, 58885.5, 86),
        hourly(as_of.replace(minute=0), 55713.25, 57746.25, 55093.25, 57702.25, 22),
    ]
    client = SimpleNamespace(get_historical_data=AsyncMock(return_value=bars))
    service = module.MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol="BTCUSD", sec_type="CRYPTO", exchange="PAXOS",
                                    bar_timeframe="bar_1d", enable_bars=True)
    handle = module._SubscriptionHandle(service, config, None)
    handle.daily_chart_quotes = asyncio.Queue(maxsize=1)
    service._subscriptions[config.subscription_id] = handle
    published = asyncio.Queue()

    async def publish(channel, payload):
        assert channel.endswith("market_data.backfill.history")
        assert payload["source"] == "paxos_daily_chart"
        published.put_nowait(payload["bars"])

    monkeypatch.setattr(service, "_publish", publish)
    task = asyncio.create_task(service._run_paxos_daily_chart(handle, client, None, handle.daily_chart_quotes))
    try:
        completed, active = await asyncio.wait_for(published.get(), timeout=1)
        assert completed["timestamp"] == friday_label.isoformat()
        assert completed["close"] == 58353.25
        assert completed["is_closed"] is True
        assert active["timestamp"] == saturday_label.isoformat()
        assert active["end"] == saturday_close.isoformat()
        assert active["open"] == 58395.25
        assert active["close"] == 57702.25
        assert active["volume"] == 108
        assert active["is_closed"] is False

        service._offer_paxos_chart_price({
            "symbol": "BTCUSD", "timestamp": as_of.isoformat(), "price": 54800, "price_source": "last",
        })
        completed_after_quote, active_after_quote = await asyncio.wait_for(published.get(), timeout=1)
        assert completed_after_quote == completed
        assert active_after_quote["close"] == active_after_quote["low"] == 54800
        assert active_after_quote["volume"] == 108
        assert not service._latest_bar
        assert not service._bar_watermarks
        assert client.get_historical_data.await_count == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_daily_cache_does_not_offer_a_broker_bar_labelled_in_the_future(monkeypatch):
    as_of = datetime(2026, 11, 21, 7, tzinfo=UTC)
    future = {"timestamp": "2026-11-23T05:00:00+00:00", "close": 57890}
    previous = {"timestamp": "2026-11-20T05:00:00+00:00", "close": 58344.25}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return as_of.astimezone(tz)

    monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(market_routes, "datetime", Clock)
    service = module.MarketDataService(MarketDataServiceSettings())
    manager = SimpleNamespace(
        latest_bar=AsyncMock(return_value=future),
        read_bars=AsyncMock(return_value=[previous]),
    )
    service._history_cache_manager = manager
    latest = await service.get_latest_bar_by_symbol("BTCUSD", timeframe="bar_1d", ensure_snapshot=False)
    assert latest["timestamp"] == previous["timestamp"]
    assert manager.read_bars.await_args.kwargs["end"] == as_of

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(history_cache_manager=manager)))
    result = await market_routes.get_historical(
        request, symbol="BTCUSD", timeframe="bar_1d", start=None, end=None, source=None,
        timezone=None, stream=False, schedule_backfill=False, service=SimpleNamespace(),
        default_timeframe="bar_1m",
    )
    assert result["items"][0]["timestamp"] == previous["timestamp"]
    assert manager.read_bars.await_args.kwargs["end"] == as_of
