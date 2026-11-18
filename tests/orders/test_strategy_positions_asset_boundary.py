"""BUG-880: option inventory cannot block stock strategy exit ownership."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from algo_trader_broker_sdk.dto import PositionItem
from src.orders.routes.orders import router
from tests.orders.performance_fixtures import FactsRepository, execution


def position(sec_type="STK", *, contract_id=320227571, quantity=-40, account="DU1"):
    return PositionItem(
        account=account, contract_id=contract_id, symbol="QQQ", sec_type=sec_type,
        exchange="SMART", currency="USD", position=quantity, avg_cost=655.45,
        local_symbol="QQQ" if sec_type == "STK" else "QQQ option contract",
    )


async def request_positions(positions, *, fill_quantity=40):
    row = execution("entry-execution", 1634, "SELL", fill_quantity, 655.45,
                    "spec-deployment:43", 1.54)
    row.update(symbol="QQQ", instrument_id="conid:320227571",
               contract_fingerprint="conid:320227571", local_symbol="QQQ",
               position_effect="OPEN", workflow_id="workflow", spec_hash="spec",
               raw_payload={"contract_id": 320227571, "position_effect": "OPEN"})
    app = FastAPI()
    app.state.order_repository = FactsRepository([row])
    app.state.order_service = SimpleNamespace(_ensure_ib_client=AsyncMock(
        return_value=SimpleNamespace(get_positions=AsyncMock(return_value=positions))))
    app.include_router(router)
    async with httpx.AsyncClient(base_url="http://orders", transport=httpx.ASGITransport(app=app)) as client:
        return await client.get("/orders/strategy-positions", params={"symbol": "QQQ"})


@pytest.mark.parametrize("sec_type", ["OPT", "FOP", "BAG", "OPTION", "OPTIONS", "US_OPTION"])
@pytest.mark.parametrize("option_first", [True, False])
def test_same_symbol_option_inventory_does_not_hide_owned_stock_position(sec_type, option_first):
    stock = position()
    option = position(sec_type, contract_id=942271691, quantity=1)
    positions = [option, stock] if option_first else [stock, option]
    response = asyncio.run(request_positions(positions))
    assert response.status_code == 200, response.text
    rows = response.json()["positions"]
    assert len(rows) == 1
    assert rows[0]["ownerId"] == "spec-deployment:43"
    assert rows[0]["contractId"] == 320227571
    assert rows[0]["side"] == "SHORT"
    assert float(rows[0]["quantity"]) == 40
    assert rows[0]["entryLinks"] == [{"order_id": "1634", "quantity": "40"}]
    assert rows[0]["issues"] == []


def test_options_only_are_outside_legacy_strategy_position_projection():
    response = asyncio.run(request_positions([position("OPT", contract_id=942271691, quantity=1)]))
    assert response.status_code == 200, response.text
    assert response.json()["positions"] == []


def test_missing_stock_execution_boundary_still_fails_closed_with_options_present():
    response = asyncio.run(request_positions([
        position("OPT", contract_id=942271691, quantity=1), position(quantity=-41),
    ]))
    assert response.status_code == 503
    assert response.json() == {"detail": "strategy_position_flat_boundary_unavailable"}


def test_other_account_stock_cannot_borrow_current_account_owner():
    response = asyncio.run(request_positions([position(account="OTHER", quantity=-41), position()]))
    assert response.status_code == 200, response.text
    assert len(response.json()["positions"]) == 1
    assert response.json()["positions"][0]["account"] == "DU1"
