from datetime import datetime, timezone

import pytest

from src.risk_service.state import (
    PositionState,
    RiskStateStore,
    compute_unrealized_pnl,
)


@pytest.mark.anyio
async def test_state_store_updates_positions_and_prices() -> None:
    store = RiskStateStore()

    payload = {
        "updated_at": "2024-05-31T12:00:00+00:00",
        "positions": [
            {
                "symbol": "ES",
                "position": 2,
                "avg_cost": 4100.5,
                "account": "DU12345",
                "sec_type": "FUT",
                "exchange": "GLOBEX",
                "currency": "USD",
            },
            {
                "symbol": "NQ",
                "position": 0,
                "avg_cost": 15000,
            },
        ],
    }

    positions = await store.update_positions(payload)
    assert len(positions) == 1
    state = await store.get_position("ES")
    assert isinstance(state, PositionState)
    assert state.quantity == 2
    assert state.avg_cost == pytest.approx(4100.5)
    assert state.account == "DU12345"
    assert state.updated_at == datetime(2024, 5, 31, 12, tzinfo=timezone.utc)

    price_payload = {
        "symbol": "ES",
        "bid": 4101.0,
        "ask": 4101.5,
        "last": 4101.25,
        "mid_price": 4101.25,
        "timestamp": "2024-05-31T12:00:02+00:00",
    }
    price_state = await store.update_price(price_payload)
    assert price_state is not None
    cached_price = await store.get_price("ES")
    assert cached_price is not None
    assert cached_price.best_price() == pytest.approx(4101.25)

    unrealized = compute_unrealized_pnl(state.quantity, state.avg_cost, cached_price.best_price())
    assert unrealized == pytest.approx((4101.25 - 4100.5) * 2)


@pytest.mark.anyio
async def test_state_store_clear() -> None:
    store = RiskStateStore()
    await store.update_positions({"positions": [{"symbol": "ES", "position": 1, "avg_cost": 100.0}]})
    await store.update_price({"symbol": "ES", "last": 105.0})
    await store.clear()
    assert await store.get_position("ES") is None
    assert await store.get_price("ES") is None
