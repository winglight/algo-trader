import pytest

from src.ib.client import IBAsyncClient
from src.common.ib_gateway import IBGatewaySettings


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
