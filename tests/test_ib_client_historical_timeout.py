import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from algo_trader_broker_adapter_ibkr_paper.client import IBAsyncClient
from algo_trader_broker_adapter_ibkr_paper import client as ib_client_module
from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings
from algo_trader_broker_adapter_ibkr_paper.exceptions import IBConnectionError, IBMarketDataError


def test_ib_historical_datetime_uses_explicit_utc_format() -> None:
    value = datetime(2026, 7, 1, 3, 1, 37, tzinfo=timezone.utc)

    assert ib_client_module._coerce_ib_datetime(value) == "20260701-03:01:37"
    assert (
        ib_client_module._coerce_ib_datetime("20260701-03:01:37")
        == "20260701-03:01:37"
    )


class _Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def emit(self, *args):
        for handler in list(self.handlers):
            handler(*args)


class _IBWithTimeout:
    def __init__(self):
        self.timeout_values = []

    async def reqHistoricalDataAsync(self, *args, **kwargs):
        self.timeout_values.append(kwargs.get("timeout"))
        return []


class _IBWithoutTimeout:
    def __init__(self):
        self.calls = 0

    async def reqHistoricalDataAsync(
        self,
        contract,
        endDateTime=None,
        durationStr=None,
        barSizeSetting=None,
        whatToShow=None,
        useRTH=None,
    ):
        self.calls += 1
        return []


class _IBWithHistoricalPacing:
    def __init__(self):
        self.errorEvent = _Event()
        self.calls = 0

    async def reqHistoricalDataAsync(self, *args, **kwargs):
        self.calls += 1
        self.errorEvent.emit(
            1484,
            162,
            "Historical Market Data Service error message:Historical data request pacing violation",
            None,
        )
        return []


class _IBWithInvalidHistoricalDatetime:
    def __init__(self):
        self.errorEvent = _Event()
        self.calls = 0
        self.end_values: list[object] = []

    async def reqHistoricalDataAsync(self, *args, **kwargs):
        self.calls += 1
        self.end_values.append(kwargs.get("endDateTime"))
        self.errorEvent.emit(
            4,
            10314,
            "End Date/Time: The date, time, or time-zone entered is invalid.",
            None,
        )
        return []


class _ConnectedIB:
    def isConnected(self) -> bool:
        return True


class _DisconnectedIB:
    def isConnected(self) -> bool:
        return False


class _HistoricalBars(list):
    def __init__(self, *items, req_id: int = 1, ib=None):
        super().__init__(items)
        self.reqId = req_id
        self.ib = ib
        self.updateEvent = _Event()


class _IBWithHistoricalStream:
    def __init__(self):
        self.errorEvent = _Event()
        self.bars = _HistoricalBars(
            SimpleNamespace(
                time=datetime(2026, 7, 1, 4, 45, tzinfo=timezone.utc),
                open=1.0,
                high=2.0,
                low=0.5,
                close=1.5,
                volume=10,
                wap=None,
                barCount=None,
            ),
            req_id=77,
            ib=self,
        )
        self.cancelled = False

    def isConnected(self) -> bool:
        return True

    async def reqHistoricalDataAsync(self, *args, **kwargs):
        return self.bars

    def cancelHistoricalData(self, _bars):
        self.cancelled = True


@pytest.mark.asyncio
async def test_historical_timeout_passed_when_supported(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake = _IBWithTimeout()

    async def fake_run(func):
        return await func(fake)

    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)
    await client.get_historical_data(object())

    assert fake.timeout_values
    assert fake.timeout_values[0] == client._settings.historical_timeout


@pytest.mark.asyncio
async def test_historical_timeout_falls_back_when_unsupported(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake = _IBWithoutTimeout()

    async def fake_run(func):
        return await func(fake)

    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)
    await client.get_historical_data(object())

    assert fake.calls == 1


@pytest.mark.asyncio
async def test_historical_pacing_error_is_raised_from_error_event(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake = _IBWithHistoricalPacing()

    async def fake_run(func):
        return await func(fake)

    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)

    with pytest.raises(IBMarketDataError, match="pacing violation"):
        await client.get_historical_data(object())

    assert fake.calls == 1
    assert fake.errorEvent.handlers == []


@pytest.mark.asyncio
async def test_historical_invalid_datetime_error_includes_requested_value(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake = _IBWithInvalidHistoricalDatetime()

    async def fake_run(func):
        return await func(fake)

    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)

    with pytest.raises(IBMarketDataError, match="20260701-03:01:37"):
        await client.get_historical_data(
            object(),
            end_datetime=datetime(2026, 7, 1, 3, 1, 37, tzinfo=timezone.utc),
        )

    assert fake.calls == 1
    assert fake.end_values == ["20260701-03:01:37"]
    assert fake.errorEvent.handlers == []


@pytest.mark.asyncio
async def test_async_timeout_does_not_force_reconnect_when_connection_is_healthy(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    client._connected.set()
    reconnect_reasons: list[str] = []

    async def fake_ensure_connected():
        return _ConnectedIB()

    async def fake_schedule_reconnect(*, reason: str | None = None):
        reconnect_reasons.append(reason or "")

    async def timeout_call(_ib):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(client, "ensure_connected", fake_ensure_connected)
    monkeypatch.setattr(client, "_schedule_reconnect", fake_schedule_reconnect)

    with pytest.raises(asyncio.TimeoutError):
        await client._execute_with_reconnect_async(timeout_call)

    assert reconnect_reasons == []


@pytest.mark.asyncio
async def test_async_timeout_reconnects_when_client_is_disconnected(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    reconnect_reasons: list[str] = []

    async def fake_ensure_connected():
        return _DisconnectedIB()

    async def fake_schedule_reconnect(*, reason: str | None = None):
        reconnect_reasons.append(reason or "")
        raise RuntimeError("stop retry loop")

    async def timeout_call(_ib):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(client, "ensure_connected", fake_ensure_connected)
    monkeypatch.setattr(client, "_schedule_reconnect", fake_schedule_reconnect)

    with pytest.raises(RuntimeError, match="stop retry loop"):
        await client._execute_with_reconnect_async(timeout_call)

    assert reconnect_reasons == ["async_call_timeout:timeout_call"]


@pytest.mark.asyncio
async def test_historical_stream_raises_when_live_updates_disconnect(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake = _IBWithHistoricalStream()

    async def fake_ensure_connected():
        client._ib = fake
        return fake

    async def fake_run(func):
        return await func(fake)

    monkeypatch.setattr(client, "ensure_connected", fake_ensure_connected)
    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)

    stream = await client.stream_historical_bars(object(), keep_up_to_date=True)
    first = await asyncio.wait_for(stream.__anext__(), timeout=1)
    assert first.close == 1.5

    fake.errorEvent.emit(77, 10182, "Failed to request live updates (disconnected).", None)

    with pytest.raises(IBMarketDataError, match="live updates disconnected"):
        await asyncio.wait_for(stream.__anext__(), timeout=1)

    assert fake.cancelled is True


@pytest.mark.asyncio
async def test_historical_stream_keep_up_to_date_omits_end_datetime(monkeypatch):
    client = IBAsyncClient(IBGatewaySettings())
    fake = _IBWithHistoricalStream()
    end_values: list[object] = []

    async def fake_ensure_connected():
        client._ib = fake
        return fake

    async def fake_run(func):
        original = fake.reqHistoricalDataAsync

        async def record_end(*args, **kwargs):
            end_values.append(kwargs.get("endDateTime"))
            return await original(*args, **kwargs)

        fake.reqHistoricalDataAsync = record_end
        try:
            return await func(fake)
        finally:
            fake.reqHistoricalDataAsync = original

    monkeypatch.setattr(client, "ensure_connected", fake_ensure_connected)
    monkeypatch.setattr(client, "_run_with_ib_async", fake_run)

    stream = await client.stream_historical_bars(
        object(),
        end_datetime=datetime(2026, 7, 1, 3, 1, 37, tzinfo=timezone.utc),
        keep_up_to_date=True,
    )
    await stream.aclose()

    assert end_values == [""]


def test_build_historical_bar_falls_back_to_time_attribute() -> None:
    bar = SimpleNamespace(
        time="20260501",
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10,
        wap=None,
        barCount=None,
    )

    payload = ib_client_module._build_historical_bar(bar)

    assert payload.time == datetime(2026, 5, 1, 4, 0, tzinfo=timezone.utc)
    assert payload.close == 1.5


def test_build_historical_bar_parses_date_objects() -> None:
    bar = SimpleNamespace(
        date=date(2026, 4, 2),
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10,
        wap=None,
        barCount=None,
    )

    payload = ib_client_module._build_historical_bar(bar)

    assert payload.time == datetime(2026, 4, 2, 4, 0, tzinfo=timezone.utc)
    assert payload.close == 1.5
