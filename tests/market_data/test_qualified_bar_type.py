"""Qualified contract identity must select defaults after provisional discovery."""
import asyncio
from types import SimpleNamespace as N, MethodType

import pytest

from .test_commodity_bar_type import config, actual_method, gate


@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
@pytest.mark.parametrize("representation", ["mapping", "object"])
def test_qualified_commodity_overrides_provisional_stock_default(timeframe, representation):
    contract = dict(symbol="XAUUSD", secType="CMDTY", conId=69067924)
    if representation == "object":
        contract = N(**contract)
    provisional = config.MarketDataSubscription(
        symbol="XAUUSD", sec_type="STK", contract=contract,
        enable_bars=True, bar_timeframe=timeframe,
    )
    assert provisional.resolved_bar_what_to_show(config.MarketDataServiceSettings()) == "MIDPOINT"


@pytest.mark.parametrize("explicit", ["TRADES", "BID", "ASK", "MIDPOINT"])
def test_qualified_type_keeps_explicit_override(explicit):
    c = config.MarketDataSubscription(
        symbol="XAUUSD", contract={"secType": "CMDTY", "conId": 69067924},
        bar_what_to_show=explicit,
    )
    assert c.resolved_bar_what_to_show(config.MarketDataServiceSettings()) == explicit


@pytest.mark.parametrize("contract,expected", [
    ({"secType": "STK", "conId": 123}, "TRADES"),
    ({"secType": "FUT", "conId": 123}, "TRADES"),
    ({"secType": "CRYPTO", "conId": 123}, "AGGTRADES"),
    ({"secType": "CASH", "conId": 123}, "MIDPOINT"),
    ({"secType": ""}, "MIDPOINT"),
    ({"secType": "   "}, "MIDPOINT"),
    ({"sec_type": " crypto "}, "AGGTRADES"),
    (None, "MIDPOINT"),
])
def test_contract_default_falls_back_only_without_native_type(contract, expected):
    c = config.MarketDataSubscription(symbol="EXAMPLE", sec_type="CMDTY", contract=contract)
    assert c.resolved_bar_what_to_show(config.MarketDataServiceSettings()) == expected


@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
def test_direct_history_uses_contract_resolved_after_provisional_config(timeframe):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock
    from .test_commodity_bar_type import ProviderBoundary

    # Restored/default config can retain STK while its resolver discovers CMDTY.
    c = config.MarketDataSubscription(symbol="XAUUSD", sec_type="STK")
    seen = []
    async def resolve(candidate):
        candidate.contract = N(symbol="XAUUSD", secType="CMDTY", conId=69067924)
        return candidate.contract
    async def provider(contract, **kwargs):
        seen.append(kwargs)
        assert contract.secType == "CMDTY"
        raise ProviderBoundary()
    owner = N(
        settings=config.MarketDataServiceSettings(), _historical_gate=None,
        _ensure_ib_client=AsyncMock(return_value=N(get_historical_data=provider)),
        _resolve_subscription=AsyncMock(return_value=(c, False)),
        _resolve_contract=resolve, _claim_live_request=gate,
    )
    fn = MethodType(actual_method("fetch_direct_bars"), owner)
    with pytest.raises(ProviderBoundary):
        asyncio.run(fn("XAUUSD", timeframe=timeframe,
                       start=datetime(2026, 11, 10, tzinfo=UTC),
                       end=datetime(2026, 11, 11, tzinfo=UTC)))
    assert seen[0]["what_to_show"] == "MIDPOINT"


@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
def test_http_snapshot_resolves_native_type_and_populates_latest_cache(timeframe):
    """Isolated actual resolver/snapshot/HTTP functions; no Redis or real broker."""
    import ast
    import inspect
    from datetime import UTC, datetime
    from pathlib import Path
    from unittest.mock import AsyncMock
    from fastapi import FastAPI, Query, Depends, HTTPException, status
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.broker.instrument_query import BrokerContract, contract_descriptor

    root = Path(__file__).parents[2]
    source = ast.parse((root / "src/market_data/service.py").read_text())
    service = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "MarketDataService")
    scope = actual_method("_fetch_bar_snapshot").__globals__
    scope.update(
        asyncio=asyncio, inspect=inspect, Contract=BrokerContract, contract_descriptor=contract_descriptor,
        _is_default_index_future_root_config=lambda c: False,
        _is_broker_runner_request_unavailable=lambda exc: False,
    )
    names = {"_resolve_contract", "_fetch_bar_snapshot", "get_latest_bar"}
    nodes = [n for n in service.body if isinstance(n, ast.AsyncFunctionDef) and n.name in names]
    nodes += [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name in {"_bar_to_dict", "_to_iso"}]
    prelude = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[prelude, *nodes], type_ignores=[])), "<actual-owner-methods>", "exec"), scope)

    c = config.MarketDataSubscription(symbol="XAUUSD", enable_bars=True, bar_timeframe=timeframe,
                                      enable_dom=False, enable_ticker=False)
    stamp = datetime(2026, 11, 10, 14, tzinfo=UTC)
    bar = N(time=stamp, open=4001.0, high=4005.0, low=3999.0, close=4003.0,
            volume=-1.0, wap=None, count=None)
    seen = []
    async def provider(contract, **kwargs):
        seen.append(kwargs)
        assert contract.secType == "CMDTY" and contract.conId == 69067924
        # Mirrors the observed IB Last rejection instead of inventing success.
        if kwargs["what_to_show"] != "MIDPOINT":
            return []
        return [bar]
    owner = N(
        settings=config.MarketDataServiceSettings(), _state_lock=asyncio.Lock(),
        _latest_bar={}, _historical_bars={}, _historical_gate=None,
        _prepare_adapter_qualified_contract=AsyncMock(),
        _contract_resolver=lambda candidate: BrokerContract(symbol="XAUUSD", secType="CMDTY", conId=69067924),
        _ensure_ib_client=AsyncMock(return_value=N(get_historical_data=provider)),
        _get_subscription_config=AsyncMock(return_value=(c, True)),
        _normalization_context=lambda candidate: None,
        _normalise_bar_values=lambda candidate, record, **kw: (record, None),
        _enforce_bar_history_limit=lambda *a: None,
        _has_live_request_claim=lambda **kw: False,
        _claim_live_request=gate, _live_request_lock=gate,
        _build_placeholder_snapshot=lambda *a, **kw: {"reason": kw.get("reason")},
    )
    for name in names:
        setattr(owner, name, MethodType(scope[name], owner))

    route_source = ast.parse((root / "src/market_data/routes/subscription.py").read_text())
    route = next(n for n in route_source.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_latest_bar")
    route.decorator_list = []
    route_scope = dict(scope, Query=Query, Depends=Depends, HTTPException=HTTPException, status=status,
                       MarketDataService=N, _get_service=lambda: owner,
                       _LATEST_BAR_READ_TIMEOUT_SECONDS=2.0,
                       SymbolSubscriptionAmbiguousError=ValueError,
                       _resolve_symbol_params=lambda **kw: (kw["symbol"], kw["sec_type"], kw["exchange"], kw["currency"], kw["local_symbol"]))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[prelude, route], type_ignores=[])), "<actual-native-route>", "exec"), route_scope)
    app = FastAPI()
    app.get("/market/bar/latest")(route_scope["get_latest_bar"])
    params = dict(symbol="XAUUSD", subscription_id=c.subscription_id, timeframe=timeframe)
    with TestClient(app) as http:
        cold = http.get("/market/bar/latest", params=params)
        assert cold.status_code == 404
        assert not seen  # Cached reads cannot start provider work.
        response = http.get("/market/bar/latest", params={**params, "force_refresh": "true"})
        assert response.status_code == 200, response.text
        expected = dict(timestamp=stamp.isoformat(), open=4001.0, high=4005.0, low=3999.0,
                        close=4003.0, volume=-1.0, wap=None, count=None)
        assert response.json() == expected
        assert http.get("/market/bar/latest", params=params).json() == expected
    assert len(seen) == 1
    assert seen[0]["what_to_show"] == "MIDPOINT"
    assert seen[0]["bar_size"] == ("5 mins" if timeframe == "bar_5m" else "1 day")
    assert c.sec_type == "STK"  # Routing identity remains intact.
