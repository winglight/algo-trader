import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from src.ib.client import IBAsyncClient
from src.ib import client as ib_client_module
from src.common.ib_gateway import IBGatewaySettings
from src.ib.exceptions import IBConnectionError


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


class _ConnectedIB:
    def isConnected(self) -> bool:
        return True


class _DisconnectedIB:
    def isConnected(self) -> bool:
        return False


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
