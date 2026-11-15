"""Exact production method regressions without starting broker/network services."""

import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace as N
from typing import Any, Mapping
from unittest.mock import AsyncMock

import pytest

SOURCE = Path(__file__).parents[2] / "src/market_data/service.py"


def functions():
    tree = ast.parse(SOURCE.read_text())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "MarketDataService"
    )
    methods = [
        n
        for n in cls.body
        if isinstance(n, ast.AsyncFunctionDef)
        and n.name
        in {
            "_prepare_adapter_qualified_contract",
            "_resolve_subscription",
            "get_latest_bar_by_symbol",
            "get_latest_bar",
        }
    ]
    funcs = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_config_matches"
    ]

    class Contract(dict):
        pass

    scope = dict(
        Mapping=Mapping,
        Any=Any,
        Contract=Contract,
        MarketDataSubscription=N,
        _subscription_contract_hint=lambda config: None,
        infer_security_type=lambda *a: "CRYPTO",
        contract_descriptor=lambda x: x,
        LOGGER=logging.getLogger(__name__),
        _coerce_supported_bar_timeframe=lambda x: x,
        ContractQualificationServiceUnavailableError=RuntimeError,
        SymbolSubscriptionNotFoundError=LookupError,
        SymbolSubscriptionAmbiguousError=ValueError,
        RealTimeDataUnavailableError=RuntimeError,
        normalize_contract_local_symbol=lambda s: s.upper() if s else None,
        _format_not_found_message=lambda *a: "missing",
        _format_ambiguous_message=lambda *a: "ambiguous",
    )
    exec(
        compile(
            ast.fix_missing_locations(
                ast.Module(
                    body=[
                        ast.ImportFrom(
                            module="__future__",
                            names=[ast.alias(name="annotations")],
                            level=0,
                        ),
                        *methods,
                        *funcs,
                    ],
                    type_ignores=[],
                )
            ),
            str(SOURCE),
            "exec",
        ),
        scope,
    )
    return scope


def test_crypto_qualification_keeps_pair_routing_but_native_contract():
    f = functions()
    client = N()
    owner = N(
        _ib_client=client,
        _contract_qualification_epoch=0,
        _ensure_ib_client=AsyncMock(return_value=client),
        _broker_manifest_cache={},
        _qualify_adapter_contract=AsyncMock(
            return_value=dict(
                symbol="BTC",
                secType="CRYPTO",
                currency="USD",
                exchange="PAXOS",
                localSymbol="BTC.USD",
                conId=9,
            )
        ),
    )
    client.qualify_contract = lambda _: None
    config = N(
        symbol="BTCUSD",
        sec_type="STK",
        exchange=None,
        currency=None,
        local_symbol=None,
        metadata={},
        contract=None,
    )
    asyncio.run(f["_prepare_adapter_qualified_contract"](owner, config))
    assert config.symbol == "BTCUSD"
    assert config.contract["symbol"] == "BTC" and config.contract["conId"] == 9
    assert config.sec_type == "CRYPTO" and config.currency == "USD"


@pytest.mark.parametrize(
    "sec_type,currency,query_symbol,expected",
    [
        ("CRYPTO", "USD", "BTCUSD", True),
        ("CRYPTO", "EUR", "BTCUSD", False),
        ("STK", "USD", "BTCUSD", False),
        ("FUT", "USD", "BTCUSD", False),
        ("CRYPTO", None, "BTCUSD", False),
        ("CRYPTO", "USD", "BTCUSDT", False),
        ("CRYPTO", "USD", "BTC", True),
    ],
)
def test_existing_native_pair_lookup_is_exact(
    sec_type, currency, query_symbol, expected
):
    match = functions()["_config_matches"]
    config = N(
        symbol="BTC",
        sec_type=sec_type,
        currency=currency,
        exchange="PAXOS",
        local_symbol="BTC.USD",
        bar_timeframe="bar_1d",
    )
    assert match(config, query_symbol, "bar_1d", None, None, None, None) is expected
    assert match(config, query_symbol, "bar_5m", None, None, None, None) is False
    assert match(config, query_symbol, "bar_1d", None, "OTHER", None, None) is False


def test_pair_cache_read_uses_exact_daily_subscription_without_broker_request():
    from types import MethodType

    f = functions()
    config = N(
        symbol="BTC",
        sec_type="CRYPTO",
        currency="USD",
        exchange="PAXOS",
        local_symbol="BTC.USD",
        bar_timeframe="bar_1d",
        subscription_id="BTC|bar_1d",
        enable_bars=True,
    )
    payload = {"symbol": "BTC", "timestamp": "2026-11-14T00:00:00Z", "close": 42}
    owner = N(
        _subscriptions_lock=asyncio.Lock(),
        _state_lock=asyncio.Lock(),
        _subscriptions={"BTC|bar_1d": N(config=config)},
        _passive_configs={},
        _latest_bar={"BTC|bar_1d": payload},
        _historical_bars={},
        _fetch_bar_snapshot=AsyncMock(side_effect=AssertionError("must not fetch")),
    )
    for name in ("_resolve_subscription", "get_latest_bar", "get_latest_bar_by_symbol"):
        setattr(owner, name, MethodType(f[name], owner))
    assert (
        asyncio.run(
            owner.get_latest_bar_by_symbol(
                "BTCUSD", timeframe="bar_1d", ensure_snapshot=False
            )
        )
        is payload
    )
    assert (
        asyncio.run(
            owner.get_latest_bar_by_symbol(
                "BTCUSD", timeframe="bar_5m", ensure_snapshot=False
            )
        )
        is None
    )
    owner._fetch_bar_snapshot.assert_not_awaited()


from types import MethodType


@pytest.mark.parametrize(
    "field,value",
    [
        ("sec_type", "STK"),
        ("currency", "EUR"),
        ("local_symbol", "BTC.EUR"),
        ("exchange", "OTHER"),
    ],
)
def test_explicit_conflicts_remain_rejected(field, value):
    f = functions()
    c = N(
        symbol="BTC",
        sec_type="CRYPTO",
        currency="USD",
        exchange="PAXOS",
        local_symbol="BTC.USD",
        bar_timeframe="bar_1d",
    )
    kw = dict(sec_type=None, currency=None, local_symbol=None, exchange=None)
    kw[field] = value
    assert not f["_config_matches"](c, "BTCUSD", "bar_1d", **kw)


def test_legacy_and_exact_duplicate_are_ambiguous_not_first_match():
    f = functions()
    cs = [
        N(
            symbol=s,
            sec_type="CRYPTO",
            currency="USD",
            exchange="PAXOS",
            local_symbol="BTC.USD",
            bar_timeframe="bar_1d",
            subscription_id=s,
            enable_bars=True,
        )
        for s in ["BTC", "BTCUSD"]
    ]
    owner = N(
        _subscriptions_lock=asyncio.Lock(),
        _subscriptions={c.subscription_id: N(config=c) for c in cs},
        _passive_configs={},
    )
    owner._resolve_subscription = MethodType(f["_resolve_subscription"], owner)
    with pytest.raises(ValueError, match="ambiguous"):
        asyncio.run(
            owner._resolve_subscription(
                "BTCUSD",
                timeframe="bar_1d",
                require_active=True,
                required_capability="bars",
            )
        )


def test_distinct_venues_still_ambiguous_without_qualifier():
    f = functions()
    cs = [
        N(
            symbol="BTC",
            sec_type="CRYPTO",
            currency="USD",
            exchange=e,
            local_symbol="BTC.USD",
            bar_timeframe="bar_1d",
            subscription_id=e,
            enable_bars=True,
        )
        for e in ["PAXOS", "OTHER"]
    ]
    owner = N(
        _subscriptions_lock=asyncio.Lock(),
        _subscriptions={c.subscription_id: N(config=c) for c in cs},
        _passive_configs={},
    )
    owner._resolve_subscription = MethodType(f["_resolve_subscription"], owner)
    with pytest.raises(ValueError):
        asyncio.run(owner._resolve_subscription("BTCUSD", require_active=True))
    got = asyncio.run(
        owner._resolve_subscription("BTCUSD", exchange="PAXOS", require_active=True)
    )
    assert got[0] is cs[0]
