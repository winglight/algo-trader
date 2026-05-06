import asyncio
from datetime import datetime, timezone

import pytest

from src.common.ib_gateway import IBGatewaySettings
from src.ib.client import IBAsyncClient


class _EventHook:
    def __init__(self) -> None:
        self._handlers = []

    def __iadd__(self, handler):
        self._handlers.append(handler)
        return self

    def __isub__(self, handler):
        self._handlers.remove(handler)
        return self

    def fire(self, bars, has_new_bar):
        for handler in list(self._handlers):
            handler(bars, has_new_bar)


class _Bars(list):
    def __init__(self, *items):
        super().__init__(items)
        self.updateEvent = _EventHook()
        self.reqId = 123


class _FakeIB:
    def __init__(self) -> None:
        self.bars = _Bars()

    async def reqHistoricalDataAsync(self, *args, **kwargs):
        return self.bars


@pytest.mark.asyncio
async def test_stream_historical_bars_yields_current_bar_updates(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake_ib = _FakeIB()

    async def fake_ensure_connected():
        return fake_ib

    async def fake_run_with_ib_async(func):
        return await func(fake_ib)

    async def fake_call_with_timeout(func, *args, **kwargs):
        return await func(*args, **kwargs)

    monkeypatch.setattr(client, "ensure_connected", fake_ensure_connected)
    monkeypatch.setattr(client, "_run_with_ib_async", fake_run_with_ib_async)
    monkeypatch.setattr(client, "_call_async_with_timeout", fake_call_with_timeout)

    stream = await client.stream_historical_bars(object(), emit_history=False)

    current_bar = type(
        "Bar",
        (),
        {
            "date": datetime(2026, 5, 6, 11, 35, tzinfo=timezone.utc),
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 10.0,
            "wap": None,
            "barCount": 4,
        },
    )()

    stream_task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    fake_ib.bars.append(current_bar)
    fake_ib.bars.updateEvent.fire(fake_ib.bars, False)

    payload = await asyncio.wait_for(stream_task, timeout=0.2)
    assert payload.close == 1.5
    assert payload.time == datetime(2026, 5, 6, 11, 35, tzinfo=timezone.utc)

    await stream.aclose()
