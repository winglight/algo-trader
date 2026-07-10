import pytest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import (
    IBMarketDataError,
    MarketDataService,
    MarketDataServiceError,
    _format_broker_timestamp,
)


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


class _RecordingHistoricalClient:
    def __init__(self):
        self.calls: list[dict[str, object]] = []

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
        self.calls.append(
            {
                "end_datetime": end_datetime,
                "duration": duration,
                "bar_size": bar_size,
                "what_to_show": what_to_show,
                "use_rth": use_rth,
            }
        )
        end_dt = _parse_end_datetime(end_datetime)
        return [
            SimpleNamespace(
                time=end_dt - timedelta(days=1),
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=1.0,
                wap=None,
                count=None,
            )
        ]


class _PacingHistoricalClient:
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
        raise IBMarketDataError("Historical data request pacing violation")


def _parse_end_datetime(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        token = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(token)
        except ValueError:
            parsed = datetime.now(timezone.utc)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc)
        return parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def test_broker_historical_timestamp_uses_iso_payload() -> None:
    value = datetime(2026, 7, 1, 3, 1, 37, tzinfo=timezone.utc)

    assert _format_broker_timestamp(value) == "2026-07-01T03:01:37+00:00"
    assert _format_broker_timestamp(value, tz="UTC") == "2026-07-01T03:01:37+00:00"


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


@pytest.mark.asyncio
async def test_daily_historical_fetch_uses_single_chunk_for_quarter_window(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)

    config = MarketDataSubscription(
        symbol="TSLA",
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

    client = _RecordingHistoricalClient()

    async def fake_ensure_ib_client():
        return client

    monkeypatch.setattr(service, "_resolve_subscription", fake_resolve_subscription)
    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    start = datetime(2026, 1, 31, 15, 30, 49, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 15, 30, 49, tzinfo=timezone.utc)
    result = await service.fetch_direct_bars(
        "TSLA",
        timeframe="bar_1d",
        start=start,
        end=end,
    )

    assert result
    assert len(client.calls) == 1
    assert client.calls[0]["bar_size"] == "1 day"


@pytest.mark.asyncio
async def test_historical_fetch_stops_chunks_after_pacing_violation(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)

    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_bars=False,
        enable_dom=False,
        enable_ticker=False,
    )

    async def fake_resolve_subscription(*args, **kwargs):
        return config, None

    async def fake_resolve_contract(cfg):
        return SimpleNamespace()

    client = _PacingHistoricalClient()

    async def fake_ensure_ib_client():
        return client

    monkeypatch.setattr(service, "_resolve_subscription", fake_resolve_subscription)
    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    end = datetime(2026, 7, 3, tzinfo=timezone.utc)
    start = end - timedelta(days=120)

    with pytest.raises(MarketDataServiceError, match="pacing"):
        await service.fetch_direct_bars(
            "MNQ",
            timeframe="bar_1m",
            start=start,
            end=end,
        )

    assert client.calls == 1
