import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings
from algo_trader_broker_adapter_ibkr_paper.client import IBAsyncClient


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


@pytest.mark.asyncio
async def test_stream_historical_bars_initial_emit_prefers_closed_bar(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake_ib = _FakeIB()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    closed_bar_time = now - timedelta(minutes=10)
    open_bar_time = now + timedelta(minutes=1)
    closed_bar = type(
        "Bar",
        (),
        {
            "date": closed_bar_time,
            "open": 30440.0,
            "high": 30446.0,
            "low": 30438.0,
            "close": 30443.0,
            "volume": 100.0,
            "wap": None,
            "barCount": 20,
        },
    )()
    open_bar = type(
        "Bar",
        (),
        {
            "date": open_bar_time,
            "open": 30443.25,
            "high": 30443.25,
            "low": 30443.25,
            "close": 30443.25,
            "volume": 0.0,
            "wap": None,
            "barCount": 0,
        },
    )()
    fake_ib.bars.extend([closed_bar, open_bar])

    async def fake_ensure_connected():
        return fake_ib

    async def fake_run_with_ib_async(func):
        return await func(fake_ib)

    async def fake_call_with_timeout(func, *args, **kwargs):
        return await func(*args, **kwargs)

    monkeypatch.setattr(client, "ensure_connected", fake_ensure_connected)
    monkeypatch.setattr(client, "_run_with_ib_async", fake_run_with_ib_async)
    monkeypatch.setattr(client, "_call_async_with_timeout", fake_call_with_timeout)

    stream = await client.stream_historical_bars(
        object(),
        bar_size="5 mins",
        keep_up_to_date=True,
        emit_history=False,
    )

    payload = await asyncio.wait_for(anext(stream), timeout=0.2)
    assert payload.close == 30443.0
    assert payload.time == closed_bar_time

    await stream.aclose()


@pytest.mark.asyncio
async def test_stream_historical_bars_yields_closed_bar_when_new_bar_opens(monkeypatch):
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
    now = datetime.now(timezone.utc).replace(microsecond=0)
    closed_bar_time = now - timedelta(minutes=10)
    open_bar_time = now + timedelta(minutes=1)

    closed_bar = type(
        "Bar",
        (),
        {
            "date": closed_bar_time,
            "open": 30440.0,
            "high": 30446.0,
            "low": 30438.0,
            "close": 30443.0,
            "volume": 100.0,
            "wap": None,
            "barCount": 20,
        },
    )()
    newly_opened_bar = type(
        "Bar",
        (),
        {
            "date": open_bar_time,
            "open": 30443.25,
            "high": 30443.25,
            "low": 30443.25,
            "close": 30443.25,
            "volume": 0.0,
            "wap": None,
            "barCount": 0,
        },
    )()

    stream_task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    fake_ib.bars.extend([closed_bar, newly_opened_bar])
    fake_ib.bars.updateEvent.fire(fake_ib.bars, True)

    payload = await asyncio.wait_for(stream_task, timeout=0.2)
    assert payload.close == 30443.0
    assert payload.time == closed_bar_time

    await stream.aclose()


@pytest.mark.asyncio
async def test_stream_historical_bars_skips_open_minute_bar_updates(monkeypatch):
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

    stream = await client.stream_historical_bars(
        object(),
        bar_size="5 mins",
        keep_up_to_date=True,
        emit_history=False,
    )

    open_bar = type(
        "Bar",
        (),
        {
            "date": datetime.now(timezone.utc).replace(microsecond=0),
            "open": 30436.0,
            "high": 30438.25,
            "low": 30432.75,
            "close": 30436.25,
            "volume": 351.0,
            "wap": None,
            "barCount": 192,
        },
    )()

    fake_ib.bars.append(open_bar)
    fake_ib.bars.updateEvent.fire(fake_ib.bars, False)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(anext(stream), timeout=0.05)

    await stream.aclose()


@pytest.mark.asyncio
async def test_stream_historical_bars_emits_previous_bar_on_timestamp_rollover(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake_ib = _FakeIB()
    first_open_time = datetime.now(timezone.utc).replace(microsecond=0)
    first_open_bar = type(
        "Bar",
        (),
        {
            "date": first_open_time,
            "open": 30430.0,
            "high": 30438.25,
            "low": 30428.75,
            "close": 30436.25,
            "volume": 351.0,
            "wap": None,
            "barCount": 192,
        },
    )()
    fake_ib.bars.append(first_open_bar)

    async def fake_ensure_connected():
        return fake_ib

    async def fake_run_with_ib_async(func):
        return await func(fake_ib)

    async def fake_call_with_timeout(func, *args, **kwargs):
        return await func(*args, **kwargs)

    monkeypatch.setattr(client, "ensure_connected", fake_ensure_connected)
    monkeypatch.setattr(client, "_run_with_ib_async", fake_run_with_ib_async)
    monkeypatch.setattr(client, "_call_async_with_timeout", fake_call_with_timeout)

    stream = await client.stream_historical_bars(
        object(),
        bar_size="5 mins",
        keep_up_to_date=True,
        emit_history=False,
    )

    next_open_bar = type(
        "Bar",
        (),
        {
            "date": first_open_time + timedelta(minutes=5),
            "open": 30436.25,
            "high": 30440.0,
            "low": 30435.5,
            "close": 30437.0,
            "volume": 10.0,
            "wap": None,
            "barCount": 4,
        },
    )()
    fake_ib.bars.append(next_open_bar)
    fake_ib.bars.updateEvent.fire(fake_ib.bars, False)

    payload = await asyncio.wait_for(anext(stream), timeout=0.2)
    assert payload.time == first_open_time
    assert payload.close == 30436.25

    await stream.aclose()
