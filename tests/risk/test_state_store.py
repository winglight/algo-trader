from datetime import datetime, timezone

import pytest

from src.market_data.pricing import PriceNormalizer
from src.risk import (
    PositionRiskContext,
    RiskActionType,
    RiskEngine,
    RiskEventLevel,
    RiskRule,
)
from src.risk_service.state import (
    PositionState,
    PriceState,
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
                "price_scale": 1.0,
                "price_scale_source": "default",
                "account": "DU12345",
                "sec_type": "FUT",
                "exchange": "CME",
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
        "price_scale": 1.0,
        "price_scale_source": "default",
    }
    price_state = await store.update_price(price_payload)
    assert price_state is not None
    cached_price = await store.get_price("ES")
    assert cached_price is not None
    assert cached_price.best_price() == pytest.approx(4101.25)
    assert cached_price.price_scale is None
    assert cached_price.price_scale_source is None

    unrealized = compute_unrealized_pnl(
        state.quantity,
        state.avg_cost,
        cached_price.best_price(),
        symbol=state.symbol,
        price_scale=state.price_scale,
    )
    assert unrealized == pytest.approx((4101.25 - 4100.5) * 2 * 50)


@pytest.mark.anyio
async def test_state_store_preserves_normalized_values_with_scale_metadata() -> None:
    normalizer = PriceNormalizer(rules={"FUT:MNQ": 0.5})
    store = RiskStateStore(normalizer=normalizer)

    positions = await store.update_positions(
        {
            "updated_at": "2024-05-31T13:00:00+00:00",
            "positions": [
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "position": 1,
                    "avg_cost": 200.0,
                    "price_scale": 0.5,
                    "price_scale_source": "account.snapshot",
                }
            ],
        }
    )
    assert positions
    mnq = positions[0]
    assert isinstance(mnq, PositionState)
    assert mnq.avg_cost == pytest.approx(200.0)
    assert mnq.price_scale == pytest.approx(0.5)
    assert mnq.price_scale_source == "account.snapshot"

    price_state = await store.update_price(
        {
            "symbol": "MNQ",
            "sec_type": "FUT",
            "mid_price": 150.0,
            "timestamp": "2024-05-31T13:00:05+00:00",
            "price_scale": 0.5,
            "price_scale_source": "market.snapshot",
        }
    )
    assert isinstance(price_state, PriceState)
    assert price_state.mid_price == pytest.approx(150.0)
    assert price_state.price_scale is None
    assert price_state.price_scale_source is None


@pytest.mark.anyio
async def test_state_store_applies_scale_for_legacy_payloads() -> None:
    store = RiskStateStore()

    positions = await store.update_positions(
        {
            "updated_at": "2024-05-31T13:30:00+00:00",
            "positions": [
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "position": 1,
                    "avg_cost": 200.0,
                    "price_scale": 0.5,
                    "price_scale_source": "account.snapshot",
                    "legacy_price_payload": True,
                }
            ],
        }
    )
    assert positions
    mnq = positions[0]
    assert isinstance(mnq, PositionState)
    assert mnq.avg_cost == pytest.approx(100.0)
    assert mnq.price_scale == pytest.approx(0.5)

    price_state = await store.update_price(
        {
            "symbol": "MNQ",
            "sec_type": "FUT",
            "mid_price": 150.0,
            "timestamp": "2024-05-31T13:30:05+00:00",
            "price_scale": 0.5,
            "price_scale_source": "market.snapshot",
            "legacy_price_payload": True,
        }
    )
    assert isinstance(price_state, PriceState)
    assert price_state.mid_price == pytest.approx(75.0)
    assert price_state.price_scale is None
    assert price_state.price_scale_source is None


@pytest.mark.anyio
async def test_state_store_drops_dust_positions() -> None:
    store = RiskStateStore(position_epsilon=1e-4)

    payload = {
        "positions": [
            {"symbol": "ES", "position": 5e-5, "avg_cost": 100.0},
            {"symbol": "NQ", "position": 2e-4, "avg_cost": 150.0},
        ]
    }

    positions = await store.update_positions(payload)
    assert len(positions) == 1
    assert positions[0].symbol == "NQ"
    cached = await store.get_position("ES")
    assert cached is None


@pytest.mark.anyio
async def test_state_store_clear() -> None:
    store = RiskStateStore()
    await store.update_positions({"positions": [{"symbol": "ES", "position": 1, "avg_cost": 100.0}]})
    await store.update_price({"symbol": "ES", "last": 105.0})
    await store.clear()
    assert await store.get_position("ES") is None
    assert await store.get_price("ES") is None


def test_best_price_prefers_live_quotes_over_stale_close() -> None:
    price = PriceState(symbol="BTC", close=26000.0, bid=24918.25, ask=24918.75)

    assert price.best_price() == pytest.approx(24918.25)


def test_best_price_prefers_last_trade_for_static_take_profit() -> None:
    price = PriceState(
        symbol="ES",
        mid_price=99.0,
        last=101.0,
        bid=98.75,
        ask=99.25,
    )

    best = price.best_price()
    assert best == pytest.approx(101.0)

    engine = RiskEngine()
    rule = RiskRule(id="tp-last", symbol="ES", take_profit_price=100.0)
    engine.upsert_rule(rule)

    context = PositionRiskContext(
        symbol="ES",
        quantity=1,
        avg_cost=95.0,
        market_price=best,
    )

    events = engine.evaluate_position(context)
    assert events
    event = events[0]
    assert event.level is RiskEventLevel.WARNING
    assert event.actions[0].action is RiskActionType.CLOSE_POSITION
    assert "take-profit price" in event.message


def test_compute_unrealized_pnl_crypto_multiplier() -> None:
    # MET is Micro Ether futures; multiplier should be 0.1 ETH per $1 move
    qty = -1.0
    avg = 3758.0
    price = 3782.5
    unrealized = compute_unrealized_pnl(
        qty,
        avg,
        price,
        symbol="MET",
        price_scale=1.0,
    )
    assert unrealized == pytest.approx((price - avg) * qty * 0.1)
