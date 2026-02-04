import pytest
from types import SimpleNamespace
from datetime import datetime, timezone

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService


class _EmptyHistoricalClient:
    async def get_historical_data(self, *args, **kwargs):
        return []


@pytest.mark.asyncio
async def test_historical_fetch_clears_future_local_symbol(monkeypatch):
    settings = MarketDataServiceSettings()
    service = MarketDataService(settings)

    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        local_symbol="MNQM5",
        enable_bars=False,
        enable_dom=False,
        enable_ticker=False,
        metadata={
            "localSymbol": "MNQM5",
            "lastTradeDateOrContractMonth": "20250620",
        },
    )

    async def fake_resolve_subscription(*args, **kwargs):
        return config, None

    captured: dict[str, object] = {}

    async def fake_resolve_contract(cfg):
        captured["local_symbol"] = cfg.local_symbol
        captured["metadata"] = dict(cfg.metadata or {})
        return SimpleNamespace()

    async def fake_ensure_ib_client():
        return _EmptyHistoricalClient()

    monkeypatch.setattr(service, "_resolve_subscription", fake_resolve_subscription)
    monkeypatch.setattr(service, "_resolve_contract", fake_resolve_contract)
    monkeypatch.setattr(service, "_ensure_ib_client", fake_ensure_ib_client)

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 10, tzinfo=timezone.utc)
    await service.fetch_direct_bars("MNQ", timeframe="bar_1h", start=start, end=end)

    assert captured.get("local_symbol") is None
    metadata = captured.get("metadata", {})
    assert isinstance(metadata, dict)
    assert "localSymbol" not in metadata
    assert "lastTradeDateOrContractMonth" not in metadata
    assert "reference_date" in metadata
    assert metadata.get("include_expired") is True
