from datetime import datetime

import pytest

from src.risk_service.state import RiskStateStore


@pytest.mark.asyncio
async def test_get_price_prefers_contract_id_and_local_symbol_match():
    store = RiskStateStore()
    await store.update_price(
        {
            "symbol": "MES",
            "sec_type": "FUT",
            "local_symbol": "MESM6",
            "contract_id": 1001,
            "last": 6807.0,
            "timestamp": "2026-03-18T10:00:00+00:00",
        }
    )
    await store.update_account_prices(
        {
            "updated_at": "2026-03-18T10:00:01+00:00",
            "positions": [
                {
                    "symbol": "MES",
                    "sec_type": "FUT",
                    "local_symbol": "MESH6",
                    "contract_id": 2002,
                    "mark_price": 6756.25,
                }
            ],
        }
    )

    matched = await store.get_price("MES", local_symbol="MESH6", contract_id=2002)
    assert matched is not None
    assert matched.account_price == 6756.25
    assert matched.local_symbol == "MESH6"
    assert matched.contract_id == 2002

    other = await store.get_price("MES", local_symbol="MESM6", contract_id=1001)
    assert other is not None
    assert other.last == 6807.0
    assert other.local_symbol == "MESM6"
    assert other.contract_id == 1001


@pytest.mark.asyncio
async def test_update_positions_keeps_local_symbol_and_contract_id():
    store = RiskStateStore()
    positions = await store.update_positions(
        {
            "updated_at": "2026-03-18T10:00:01+00:00",
            "positions": [
                {
                    "symbol": "MES",
                    "sec_type": "FUT",
                    "position": 2,
                    "avg_cost": 6756.124,
                    "local_symbol": "mes h6",
                    "contract_id": 2529,
                }
            ],
        }
    )
    assert len(positions) == 1
    position = positions[0]
    assert position.local_symbol == "MESH6"
    assert position.contract_id == 2529


@pytest.mark.asyncio
async def test_update_positions_keeps_distinct_contract_months_for_same_symbol():
    store = RiskStateStore()
    positions = await store.update_positions(
        {
            "updated_at": "2026-03-18T10:00:01+00:00",
            "positions": [
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "position": 1,
                    "avg_cost": 24400.0,
                    "local_symbol": "MNQM6",
                    "contract_id": 3003,
                },
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "position": -2,
                    "avg_cost": 24650.0,
                    "local_symbol": "MNQU6",
                    "contract_id": 4004,
                },
            ],
        }
    )

    assert len(positions) == 2
    cached = await store.list_positions()
    assert {item.contract_id for item in cached} == {3003, 4004}
    assert {item.local_symbol for item in cached} == {"MNQM6", "MNQU6"}


@pytest.mark.asyncio
async def test_update_positions_partitions_atomic_multi_account_snapshots():
    store = RiskStateStore()

    positions = await store.update_positions(
        {
            "account": "okx-demo",
            "updated_at": "2026-08-16T19:00:00+00:00",
            "positions": [
                {
                    "account": "okx-demo",
                    "symbol": "BTC/USDT",
                    "sec_type": "CRYPTO_SPOT",
                    "position": 1,
                    "avg_cost": 63000,
                }
            ],
        }
    )
    assert [(item.account, item.symbol) for item in positions] == [
        ("okx-demo", "BTC/USDT")
    ]

    positions = await store.update_positions(
        {
            "account": "okx-demo-perpetual",
            "updated_at": "2026-08-16T19:00:01+00:00",
            "positions": [],
        }
    )
    assert [(item.account, item.symbol) for item in positions] == [
        ("okx-demo", "BTC/USDT")
    ]

    positions = await store.update_positions(
        {
            "account": "okx-demo-perpetual",
            "updated_at": "2026-08-16T19:00:02+00:00",
            "positions": [
                {
                    "account": "okx-demo-perpetual",
                    "symbol": "BTC/USDT",
                    "sec_type": "CRYPTO_PERPETUAL",
                    "position": 0.01,
                    "avg_cost": 63100,
                }
            ],
        }
    )
    assert {(item.account, item.sec_type) for item in positions} == {
        ("okx-demo", "CRYPTO_SPOT"),
        ("okx-demo-perpetual", "CRYPTO_PERPETUAL"),
    }

    positions = await store.update_positions(
        {
            "account": "okx-demo",
            "updated_at": "2026-08-16T19:00:03+00:00",
            "positions": [],
        }
    )
    assert [(item.account, item.sec_type) for item in positions] == [
        ("okx-demo-perpetual", "CRYPTO_PERPETUAL")
    ]


@pytest.mark.asyncio
async def test_multi_account_position_lookup_keeps_contract_and_local_identity():
    store = RiskStateStore()
    await store.update_positions(
        {
            "account": "account-a",
            "positions": [
                {
                    "account": "account-a",
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 24000,
                    "local_symbol": "MNQM6",
                    "contract_id": 3003,
                }
            ],
        }
    )

    by_contract = await store.get_position("MNQ", contract_id=3003)
    by_local = await store.get_position("MNQ", local_symbol="MNQM6")

    assert by_contract is not None
    assert by_contract.account == "account-a"
    assert by_local is by_contract


@pytest.mark.asyncio
async def test_full_snapshot_keeps_same_symbol_from_distinct_accounts():
    store = RiskStateStore()
    positions = await store.update_positions(
        {
            "positions": [
                {
                    "account": "spot-account",
                    "symbol": "BTC/USDT",
                    "position": 1,
                    "avg_cost": 62000,
                },
                {
                    "account": "perpetual-account",
                    "symbol": "BTC/USDT",
                    "position": -0.01,
                    "avg_cost": 63000,
                },
            ]
        }
    )

    assert {(item.account, item.quantity) for item in positions} == {
        ("spot-account", 1),
        ("perpetual-account", -0.01),
    }


@pytest.mark.asyncio
async def test_update_account_prices_uses_item_market_price_timestamp():
    store = RiskStateStore()
    await store.update_account_prices(
        {
            "updated_at": "2026-03-18T10:05:00+00:00",
            "positions": [
                {
                    "symbol": "MNQ",
                    "sec_type": "FUT",
                    "local_symbol": "MNQM6",
                    "contract_id": 3003,
                    "mark_price": 24383.25,
                    "market_price_updated_at": "2026-03-18T09:58:00+00:00",
                }
            ],
        }
    )

    matched = await store.get_price("MNQ", local_symbol="MNQM6", contract_id=3003)
    assert matched is not None
    assert matched.account_price == 24383.25
    assert matched.account_timestamp is not None
    assert matched.account_timestamp.isoformat() == "2026-03-18T09:58:00+00:00"


@pytest.mark.asyncio
async def test_update_price_uses_observed_at_for_latest_price_freshness():
    store = RiskStateStore()
    await store.update_price(
        {
            "symbol": "MNQ",
            "sec_type": "FUT",
            "local_symbol": "MNQM6",
            "contract_id": 3003,
            "price": 29812.0,
            "timestamp": "2026-03-18T09:58:00+00:00",
            "observed_at": "2026-03-18T10:05:00+00:00",
        }
    )

    matched = await store.get_price("MNQ", local_symbol="MNQM6", contract_id=3003)
    assert matched is not None
    assert matched.latest_price == 29812.0
    assert matched.timestamp is not None
    assert matched.timestamp.isoformat() == "2026-03-18T10:05:00+00:00"


@pytest.mark.asyncio
async def test_update_price_from_bar_preserves_bar_extremes_and_contract_identity():
    store = RiskStateStore()
    await store.update_price(
        {
            "symbol": "MNQ",
            "sec_type": "FUT",
            "local_symbol": "MNQM6",
            "contract_id": 3003,
            "last": 29220.5,
            "timestamp": "2026-07-08T15:00:00+00:00",
        }
    )

    price = await store.update_price_from_bar(
        "MNQ",
        {
            "timestamp": "2026-07-08T15:05:00+00:00",
            "start": "2026-07-08T15:00:00+00:00",
            "end": "2026-07-08T15:05:00+00:00",
            "high": 29226.0,
            "low": 29036.0,
            "close": 29183.0,
            "volume": 34860,
        },
        timeframe="5m",
    )
    matched = await store.get_price("MNQ", local_symbol="MNQM6", contract_id=3003)

    assert price is not None
    assert matched is price
    assert matched.latest_price == 29183.0
    assert matched.high == 29226.0
    assert matched.low == 29036.0
    assert matched.timeframe == "5m"
    assert matched.is_bar_close is True
    assert matched.bar_start_timestamp is not None
    assert matched.bar_start_timestamp.isoformat() == "2026-07-08T15:00:00+00:00"
    assert matched.bar_end_timestamp is not None
    assert matched.bar_end_timestamp.isoformat() == "2026-07-08T15:05:00+00:00"
    assert matched.local_symbol == "MNQM6"
    assert matched.contract_id == 3003


@pytest.mark.asyncio
async def test_update_price_keeps_ticker_session_extremes_out_of_bar_extremes():
    store = RiskStateStore()

    price = await store.update_price(
        {
            "symbol": "MNQ",
            "price": 28706.5,
            "price_source": "last",
            "high": 29220.0,
            "low": 28554.75,
            "observed_at": "2026-07-17T09:40:02+00:00",
        }
    )

    assert price is not None
    assert price.high is None
    assert price.low is None
    assert price.session_high == 29220.0
    assert price.session_low == 28554.75


@pytest.mark.asyncio
async def test_update_price_recognizes_latest_price_bar_payload_extremes():
    store = RiskStateStore()

    price = await store.update_price(
        {
            "symbol": "MNQ",
            "price": 28740.25,
            "price_source": "bar_close_1s",
            "high": 28748.25,
            "low": 28738.5,
            "metadata": {"timeframe": "1s"},
            "timestamp": "2026-07-17T11:59:59+00:00",
            "start": "2026-07-17T11:59:58+00:00",
            "end": "2026-07-17T11:59:59+00:00",
            "observed_at": "2026-07-17T12:00:00+00:00",
        }
    )

    assert price is not None
    assert price.high == 28748.25
    assert price.low == 28738.5
    assert price.session_high is None
    assert price.session_low is None
    assert price.timeframe == "1s"
    assert price.is_bar_close is True
    assert price.bar_timestamp is not None
    assert price.bar_timestamp.isoformat() == "2026-07-17T11:59:59+00:00"
    assert price.bar_start_timestamp is not None
    assert price.bar_start_timestamp.isoformat() == "2026-07-17T11:59:58+00:00"
    assert price.bar_end_timestamp is not None
    assert price.bar_end_timestamp.isoformat() == "2026-07-17T11:59:59+00:00"


@pytest.mark.asyncio
async def test_replayed_bar_close_keeps_source_timestamp_for_freshness():
    store = RiskStateStore()

    price = await store.update_price(
        {
            "symbol": "MNQ",
            "price": 29506.75,
            "price_source": "bar_close_5s",
            "last": 29506.75,
            "metadata": {"timeframe": "5s"},
            "timestamp": "2026-08-31T19:55:00+00:00",
            # Subscription recovery republishes cached data now.  This is a
            # transport timestamp, not evidence that the price is current.
            "observed_at": "2026-08-31T20:00:03+00:00",
        }
    )

    assert price is not None
    assert price.timestamp is not None
    assert price.timestamp.isoformat() == "2026-08-31T19:55:00+00:00"
    assert price.best_live_price(
        now=datetime.fromisoformat("2026-08-31T20:00:03+00:00"),
        ticker_stale_seconds=3.0,
        account_stale_seconds=15.0,
    ) is None
