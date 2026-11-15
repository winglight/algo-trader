"""Real config and service request-boundary tests; no broker or account IO."""

import ast
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import importlib.util
import logging
from pathlib import Path
import re
import sys
from types import SimpleNamespace as N, MethodType
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location(
    "config801_real", ROOT / "src/market_data/config.py"
)
config = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = config
spec.loader.exec_module(config)


@pytest.mark.parametrize("symbol", ["XAUUSD", "XAGUSD"])
@pytest.mark.parametrize("timeframe", ["bar_5s", "bar_5m", "bar_1d"])
def test_commodity_uses_broker_quoted_bars(symbol, timeframe):
    c = config.MarketDataSubscription(
        symbol=symbol, sec_type="CMDTY", bar_timeframe=timeframe
    )
    assert c.resolved_bar_what_to_show(config.MarketDataServiceSettings()) == "MIDPOINT"


@pytest.mark.parametrize(
    "sec_type,expected",
    [
        ("STK", "TRADES"),
        ("FUT", "TRADES"),
        ("CRYPTO", "AGGTRADES"),
        ("CASH", "MIDPOINT"),
        ("FX", "MIDPOINT"),
    ],
)
def test_other_instruments_unchanged(sec_type, expected):
    c = config.MarketDataSubscription(symbol="EXAMPLE", sec_type=sec_type)
    assert c.resolved_bar_what_to_show(config.MarketDataServiceSettings()) == expected


@pytest.mark.parametrize("value", ["TRADES", "BID", "ASK", "MIDPOINT"])
def test_explicit_data_type_is_not_silently_changed(value):
    c = config.MarketDataSubscription(
        symbol="XAUUSD", sec_type="CMDTY", bar_what_to_show=value
    )
    assert c.resolved_bar_what_to_show(config.MarketDataServiceSettings()) == value


class ProviderBoundary(BaseException):
    pass


@asynccontextmanager
async def gate(*a, **kw):
    yield


def actual_method(name):
    tree = ast.parse((ROOT / "src/market_data/service.py").read_text())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "MarketDataService"
    )
    method = next(
        n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name
    )
    helpers = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_latest_price_bar_config"
    ]
    scope = dict(
        Any=object,
        Mapping=dict,
        MarketDataSubscription=config.MarketDataSubscription,
        replace=replace,
        datetime=datetime,
        timedelta=timedelta,
        UTC=UTC,
        tzinfo=object,
        LOGGER=logging.getLogger(__name__),
        ContractQualificationServiceUnavailableError=RuntimeError,
        MarketDataServiceError=RuntimeError,
        SymbolSubscriptionError=ValueError,
        _LATEST_PRICE_BAR_TIMEFRAME="bar_5s",
        _optional_historical_gate=gate,
        _TIMEFRAME_TOKEN=re.compile(r"^bar_(?P<value>\d+)(?P<unit>[smhdw])$"),
        _ensure_datetime=lambda x: x,
        _normalise_query_timeframe=lambda x: x,
        normalize_contract_local_symbol=lambda x: x,
        is_index_future_symbol=lambda x: False,
        _historical_chunk_max_span=lambda x: timedelta(days=30),
        _timeframe_to_ib_bar_size=lambda x: x,
        _duration_from_bounds=lambda a, b: "1 D",
        _format_broker_timestamp=lambda x, **kw: x.isoformat(),
        intraday_history_request_bounds=lambda a, b, *args, **kw: (a, b),
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations")], level=0
            ),
            *helpers,
            method,
        ],
        type_ignores=[],
    )
    exec(
        compile(ast.fix_missing_locations(module), "<real-market-service>", "exec"),
        scope,
    )
    return scope[name]


@pytest.mark.parametrize(
    "method,timeframe",
    [
        ("_fetch_latest_price_bar_snapshot", "bar_5s"),
        ("fetch_direct_bars", "bar_5m"),
        ("fetch_direct_bars", "bar_1d"),
    ],
)
def test_real_request_boundary_requests_midpoint(method, timeframe):
    c = config.MarketDataSubscription(
        symbol="XAUUSD", sec_type="CMDTY", exchange="SMART", currency="USD"
    )
    seen = []

    async def provider(contract, **kwargs):
        seen.append(kwargs)
        assert contract is c.contract
        raise ProviderBoundary()

    c.contract = N(symbol="XAUUSD", secType="CMDTY")
    owner = N(
        settings=config.MarketDataServiceSettings(),
        _historical_gate=None,
        _ensure_ib_client=AsyncMock(return_value=N(get_historical_data=provider)),
        _resolve_subscription=AsyncMock(return_value=(c, False)),
        _prepare_adapter_qualified_contract=AsyncMock(),
        _resolve_contract=AsyncMock(return_value=c.contract),
        _uses_latest_price_snapshot=lambda x: False,
        _has_live_request_claim=lambda **kw: False,
        _claim_live_request=gate,
        _live_request_lock=gate,
    )
    fn = MethodType(actual_method(method), owner)
    with pytest.raises(ProviderBoundary):
        if method == "fetch_direct_bars":
            asyncio.run(
                fn(
                    "XAUUSD",
                    timeframe=timeframe,
                    start=datetime(2026, 11, 10, tzinfo=UTC),
                    end=datetime(2026, 11, 11, tzinfo=UTC),
                )
            )
        else:
            asyncio.run(
                fn(
                    config=c,
                    is_active=False,
                    symbol="XAUUSD",
                    sec_type=None,
                    exchange=None,
                    currency=None,
                    local_symbol=None,
                )
            )
    assert len(seen) == 1
    assert seen[0]["what_to_show"] == "MIDPOINT"
