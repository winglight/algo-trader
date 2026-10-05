"""A same-symbol option must never acquire a stock price or stock exit rule."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker import PositionItem
from ati_shared_sdk.common.market_data.pricing import PriceNormalizationContext
from src.account.config import AccountServiceSettings
from src.account.service import AccountDataService, PositionSnapshot
from src.risk_service.config import RiskServiceSettings
from src.risk_service.state import PositionState, PriceState, RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor, _extract_flat_position_symbols


def position(sec_type, contract_id=101):
    return PositionSnapshot.from_ib(PositionItem(
        account="paper-a", contract_id=contract_id, symbol="SPY", sec_type=sec_type,
        exchange="SMART", currency="USD", position=2.0, avg_cost=240.0,
    ), context=PriceNormalizationContext(scale=0.01, source="symbol_rule"))


@pytest.mark.parametrize("sec_type", ["OPT", "FOP", "BAG"])
def test_option_preserves_raw_cost_and_is_not_priced_by_legacy_path(sec_type):
    async def scenario():
        service = AccountDataService(AccountServiceSettings(), ib_client_factory=None)
        option, stock = position(sec_type), position("STK", 202)
        option.market_price = 2.4  # even a price does not prove the cost unit
        service._update_position_metrics(option)
        assert option.unrealized_pnl is None
        assert option.avg_cost == 240.0
        assert option.price_scale == 1.0
        assert option.price_scale_source == "raw_cost_unit_unknown"
        assert service._price_cache_keys_for_snapshot(option) == ()
        assert not service._price_payload_matches_position(
            {"symbol": "SPY", "last": 500.0}, option, allow_symbol_fallback=True,
        )
        await service._sync_price_state([option, stock])
        assert service._positions_by_symbol == {"SPY": (stock,)}
        helper = AsyncMock()
        helper.fetch_latest_price.return_value = {"symbol": "SPY", "price": 500.0}
        service._market_data_helper = helper
        await service._refresh_position_latest_prices([option])
        helper.fetch_latest_price.assert_not_called()
        await service._refresh_position_latest_prices([option, stock])
        helper.fetch_latest_price.assert_awaited_once()
        assert stock.market_price == 500.0
        await service._apply_price_update("SPY", {"symbol": "SPY", "sec_type": sec_type, "price": 2.5})
        assert stock.market_price == 500.0
        assert option.market_price == 2.4
        assert option.unrealized_pnl is None
    asyncio.run(scenario())


@pytest.mark.parametrize("asset_field,asset_value", [
    ("sec_type", "OPT"), ("secType", "FOP"), ("asset_class", "us_option"),
    ("sec_type", "BAG"),
])
def test_same_symbol_option_cannot_replace_stock_in_ee_or_clear_stock_stop(asset_field, asset_value):
    async def scenario():
        store = RiskStateStore()
        stock = {"symbol": "SPY", "sec_type": "STK", "contract_id": 202,
                 "position": 100, "avg_cost": 490, "mark_price": 500}
        option = {"symbol": "SPY", asset_field: asset_value, "contract_id": 101,
                  "position": 2, "avg_cost": 240, "mark_price": 2.5}
        payload = {"account": "paper-a", "positions": [stock, option]}
        positions = await store.update_positions(payload)
        prices = await store.update_account_prices(payload)
        assert [(p.contract_id, p.quantity) for p in positions] == [(202, 100)]
        assert [(p.contract_id, p.account_price) for p in prices] == [(202, 500)]
        assert await store.update_price({"symbol": "SPY", asset_field: asset_value, "last": 2.5}) is None
        assert _extract_flat_position_symbols({"positions": [dict(option, position=0)]}) == set()
        assert _extract_flat_position_symbols({"positions": [dict(stock, position=0)]}) == {"SPY"}
        # Replacing an account with option-only facts clears its legacy cache,
        # without passing its option lot to the stock/futures exit evaluator.
        assert await store.update_positions({"account": "paper-a", "positions": [option]}) == ()
    asyncio.run(scenario())


def test_monitor_never_evaluates_option_or_recovers_it_as_stock_fill():
    async def scenario():
        service = AsyncMock()
        monitor = RiskDataMonitor(RiskServiceSettings(), service, pubsub=None, state_store=RiskStateStore())
        await monitor._evaluate_position(
            PositionState("SPY", 2, 240, sec_type="OPT"), PriceState("SPY", last=500),
        )
        await monitor._recover_positions_after_fill({"symbol": "SPY", "sec_type": "OPT", "fill_delta": 2})
        assert service.mock_calls == []
    asyncio.run(scenario())
