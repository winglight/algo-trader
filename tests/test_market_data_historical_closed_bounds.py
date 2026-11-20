from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market_data import service as module
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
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
    await service._handle_bar_update(handle, bar, cme_daily=True)

    channel, payload = publish.await_args.args
    assert channel.endswith("market_data.backfill.history")
    assert payload["timeframe"] == "bar_1d"
    preview, = payload["bars"]
    assert preview["timestamp"] == stamp.isoformat()
    assert preview["close"] == 26430.5
    assert preview["is_closed"] is False
    assert config.subscription_id not in service._latest_bar
    assert config.subscription_id not in service._bar_watermarks
