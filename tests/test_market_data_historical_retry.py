import pytest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService


class _RetryingHistoricalClient:
    def __init__(self):
        self.calls = 0

    async def get_historical_data(
        self,
        contract,
        *,
        end_datetime=None,
        duration=None,
        bar_size=None,
        what_to_show=None,
        use_rth=None,
    ):
        self.calls += 1
        if self.calls == 1:
            return []
        end_dt = _parse_end_datetime(end_datetime)
        bar_time = end_dt - timedelta(minutes=1)
        return [
            SimpleNamespace(
                time=bar_time,
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=1.0,
                wap=None,
                count=None,
            )
        ]


def _parse_end_datetime(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        token = value.split(" ")[0]
        try:
            parsed = datetime.strptime(token, "%Y%m%d-%H:%M:%S")
        except ValueError:
            parsed = datetime.now(timezone.utc)
        return parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_historical_fetch_retries_with_smaller_windows(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)

    config = MarketDataSubscription(
        symbol="AAPL",
        sec_type="STK",
        exchange="SMART",
        enable_bars=False,
        enable_dom=False,
        enable_ticker=False,
    )

    async def fake_resolve_subscription(*args, **kwargs):
        return config, None

    async def fake_resolve_contract(cfg):
        return SimpleNamespace()

    client = _RetryingHistoricalClient()

    async def fake_ensure_ib_client():
        return client

    monkeypatch.setattr(service, "_resolve_subscription", fake_resolve_subscription)
    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    end = datetime(2026, 2, 4, tzinfo=timezone.utc)
    start = end - timedelta(days=10)
    result = await service.fetch_direct_bars(
        "AAPL",
        timeframe="bar_1m",
        start=start,
        end=end,
    )

    assert client.calls >= 2
    assert result
