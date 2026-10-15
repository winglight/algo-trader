from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market_data import service as module
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription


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
