"""Spot metal discovery must reach the broker with commodity coordinates."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["XAUUSD", "XAGUSD"])
async def test_metal_discovery_qualifies_full_commodity_symbol(symbol):
    async def qualify(contract):
        assert contract.symbol == symbol
        assert contract.secType == "CMDTY"
        assert contract.exchange == "SMART"
        assert contract.currency == "USD"
        return dict(symbol=symbol, secType="CMDTY", exchange="SMART", currency="USD", conId=123)

    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(qualify_contract=AsyncMock(side_effect=qualify))
    service._broker_manifest_cache = {"adapter_id": "ibkr_paper"}
    config = MarketDataSubscription(symbol=symbol)
    await service._prepare_latest_price_snapshot_contract(config)
    service._ib_client.qualify_contract.assert_awaited_once()
    assert config.symbol == symbol
    assert config.sec_type == "CMDTY"
    assert config.contract.conId == 123
    assert config.metadata["contractIdentity"]["secType"] == "CMDTY"
