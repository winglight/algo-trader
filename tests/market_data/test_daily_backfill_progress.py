"""Actual daily service/worker/cache integration; fake IB/Redis transports."""
import ast
import asyncio
import contextlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import logging
import math
from pathlib import Path
import re
import time
from types import MethodType, SimpleNamespace as N
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.market_data import ensure_utc_datetime, resolve_interval_spec
from ati_shared_sdk.common.broker.contracts import infer_security_type
from ati_shared_sdk.common.market_data.history_chunks import iter_chunk_ranges, iter_future_chunk_ranges
from ati_shared_sdk.common.market_data.timeframes import coerce_supported_bar_timeframe
from src.market_data.daily_sessions import native_daily_session
from src.market_data.history_cache import HistoryCacheManager
from src.market_data.query import MarketDataQueryService
from ..test_market_data_history_cache import _FakeRedis, _FakeRedisManager
from .test_commodity_bar_type import config, gate

ROOT = Path(__file__).parents[2]
START = datetime(2025, 3, 25, 15, 30, 49, tzinfo=UTC)
END = START + timedelta(days=600)


class ServiceError(RuntimeError):
    pass


def compile_nodes(nodes, scope):
    prelude = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[prelude, *nodes], type_ignores=[])),
                 "<actual-daily-history>", "exec"), scope)


def service_with(client, symbol):
    tree = ast.parse((ROOT / "src/market_data/service.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MarketDataService")
    names = {"_ensure_datetime", "_normalise_query_timeframe", "_historical_chunk_max_span",
             "_timeframe_to_ib_bar_size", "_duration_from_bounds", "_format_broker_timestamp",
             "_to_iso", "_bar_to_dict", "_parse_duration", "_normalize_ib_timezone", "_ib_timezone_alias"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    nodes += [n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "fetch_direct_bars"]
    scope = dict(datetime=datetime, timedelta=timedelta, UTC=UTC, math=math, replace=replace,
                 ZoneInfo=ZoneInfo, tzinfo=type(UTC), LOGGER=logging.getLogger(__name__),
                 MarketDataSubscription=config.MarketDataSubscription, SymbolSubscriptionError=ValueError,
                 MarketDataServiceError=ServiceError, _optional_historical_gate=gate,
                 _TIMEFRAME_TOKEN=re.compile(r"^(?:bar_)?(?P<value>\d+)(?P<unit>[smhdwSMHDW])$"),
                 _DURATION_PATTERN=re.compile(r"^\s*(?P<value>\d+)\s*(?P<unit>[A-Za-z]+)\s*$"),
                 normalize_contract_local_symbol=lambda x: x, is_index_future_symbol=lambda x: False,
                 iter_chunk_ranges=iter_chunk_ranges, iter_future_chunk_ranges=iter_future_chunk_ranges,
                 _is_historical_pacing_violation=lambda exc: False)
    compile_nodes(nodes, scope)
    candidate = config.MarketDataSubscription(symbol=symbol, sec_type="CRYPTO" if symbol == "BTCUSD" else "STK",
                                              enable_bars=False, enable_dom=False, enable_ticker=False)
    async def resolve(*a, **kw):
        return candidate, False
    async def contract(c):
        c.contract = {"secType": c.sec_type}
        return c.contract
    async def get_client():
        return client
    async def active_adapter_id():
        return "fixture-feed"
    service = N(symbol=symbol, settings=config.MarketDataServiceSettings(), _resolve_subscription=resolve,
                _resolve_contract=contract, _ensure_ib_client=get_client,
                _active_broker_adapter_id=active_adapter_id,
                _historical_gate=None, _claim_live_request=gate,
                _normalization_context=lambda c: None, _normalise_bar_values=lambda *a, **kw: None)
    service.fetch_direct_bars = MethodType(scope["fetch_direct_bars"], service)
    return service, scope


def source_bars(symbol):
    rows = []
    stamp = START.replace(hour=5, minute=0, second=0, microsecond=0)
    while stamp <= END:
        if stamp >= START and (symbol == "BTCUSD" or stamp.weekday() < 5):
            rows.append(N(time=stamp, open=101.0, high=105.0, low=99.0,
                          close=103.0, volume=1729.0, wap=None, count=5))
        stamp += timedelta(days=1)
    return rows


class Provider:
    def __init__(self, symbol, *, block_second=False):
        self.bars = source_bars(symbol)
        self.calls = []
        self.block_second = block_second
        self.parse_duration = None
    async def get_historical_data(self, contract, **kw):
        self.calls.append(dict(kw))
        if self.block_second and len(self.calls) == 2:
            await asyncio.Event().wait()
        end = datetime.fromisoformat(kw["end_datetime"])
        start = end - self.parse_duration(kw["duration"])
        return [row for row in self.bars if start <= row.time <= end]


def worker_with(service, manager):
    tree = ast.parse((ROOT / "src/market_data/routes/market.py").read_text())
    names = {"_historical_backfill_task_key", "_run_historical_backfill_task", "_daily_backfill_ranges",
             "_fetch_ib_bars_uncached", "_normalize_ib_cache_records", "_cache_ib_historical_records",
             "_resolve_bar_interval", "_parse_record_timestamp", "_detect_historical_gap_ranges",
             "_schedule_historical_backfill_tasks"}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    service_tree = ast.parse((ROOT / "src/market_data/service.py").read_text())
    span = next(n for n in service_tree.body if isinstance(n, ast.FunctionDef) and n.name == "_historical_chunk_max_span")
    @dataclass
    class Result:
        items: list
        timed_out: bool = False
    requests, notices = [], []
    async def publish(channel, payload):
        notices.append(payload)
        if scope.get("_on_push"):
            await scope["_on_push"](request)
    async def simulated(request):
        return False
    scope = dict(asyncio=asyncio, datetime=datetime, timedelta=timedelta, UTC=UTC, time=time,
                 LOGGER=logging.getLogger(__name__), ensure_utc_datetime=ensure_utc_datetime,
                 resolve_interval_spec=resolve_interval_spec, _IBHistoricalFetchResult=Result,
                 _coerce_supported_bar_timeframe=coerce_supported_bar_timeframe,
                 _get_market_service=lambda request: service, _resolve_ib_timeout=lambda service: 0.03,
                 _ib_historical_symbol_timeframe_lock=lambda *a: asyncio.Lock(),
                 _historical_backoff_next_allowed=lambda *a: 0.0,
                 _advance_historical_backoff=lambda *a, **kw: 0.0, _reset_historical_backoff=lambda *a: None,
                 _IB_HISTORICAL_BACKFILL_PENDING={}, _IB_HISTORICAL_BACKFILL_ACTIVE={},
                 _IB_HISTORICAL_BACKFILL_TASKS={}, _is_non_trading_backfill_range=lambda **kw: False,
                 _broker_adapter_is_simulated=simulated, MarketDataServiceError=ServiceError,
                 SymbolSubscriptionError=ValueError, IBError=ConnectionError)
    compile_nodes([span, *nodes], scope)
    async def fetch(request, **kw):
        requests.append(kw)
        return await scope["_fetch_ib_bars_uncached"](request, **kw)
    scope["_fetch_ib_bars"] = fetch
    request = N(app=N(state=N(history_cache_manager=manager,
                               resources=N(redis_pubsub=N(publish=publish),
                                           market_data_service_settings=N(channel_name=lambda name: name)))))
    async def run(start=START, end=END, timeframe="bar_1d", timezone=None):
        key = scope["_historical_backfill_task_key"](service.symbol, timeframe)
        scope["_IB_HISTORICAL_BACKFILL_PENDING"][key] = [(start, end, timezone)]
        scope["_IB_HISTORICAL_BACKFILL_TASKS"][key] = asyncio.current_task()
        await scope["_run_historical_backfill_task"](request, symbol=service.symbol, timeframe=timeframe)
        assert not scope["_IB_HISTORICAL_BACKFILL_PENDING"]
        assert not scope["_IB_HISTORICAL_BACKFILL_ACTIVE"]
        assert not scope["_IB_HISTORICAL_BACKFILL_TASKS"]
    return run, requests, notices, scope


def setup(symbol="QQQ", *, block_second=False, max_bars=50_000):
    provider = Provider(symbol, block_second=block_second)
    service, scope = service_with(provider, symbol)
    provider.parse_duration = scope["_parse_duration"]
    redis = _FakeRedis()
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis), max_bars=max_bars)
    run, requests, notices, route = worker_with(service, manager)
    return provider, manager, run, requests, notices, route


@pytest.mark.parametrize("symbol", ["QQQ", "BTCUSD"])
def test_later_provider_timeout_preserves_completed_daily_history(symbol):
    async def check():
        provider, manager, run, requests, notices, _ = setup(symbol, block_second=True)
        await run()
        cached = await manager.read_bars(symbol=symbol, timeframe="bar_1d")
        assert cached, "Completed first provider chunk was lost when a later chunk timed out"
        assert len(requests) == 2
        assert cached[0]["timestamp"] < "2026-06-29"
        assert notices and notices[0]["source"] == "historical_backfill"
        assert all(row["close"] == 103.0 and row["volume"] == 1729.0 for row in cached)
        assert len(provider.calls) == 2
    asyncio.run(check())


@pytest.mark.parametrize("symbol", ["QQQ", "BTCUSD"])
def test_600_day_backfill_accumulates_and_deduplicates_all_provider_chunks(symbol):
    async def check():
        provider, manager, run, requests, notices, _ = setup(symbol)
        await run(timezone="UTC")
        cached = await MarketDataQueryService(manager).fetch_range(symbol, timeframe="bar_1d", start=START, end=END)
        assert [row["timestamp"] for row in cached] == [row.time.isoformat() for row in provider.bars]
        assert len(cached) > 400
        assert len(provider.calls) == 2
        assert len(requests) == len(notices)
        if len(requests) > 1:
            assert requests[0]["end"] == requests[1]["start"]
        assert all(call["bar_size"] == "1 day" for call in provider.calls)
        assert all(call["what_to_show"] == ("AGGTRADES" if symbol == "BTCUSD" else "TRADES") for call in provider.calls)
        assert requests[0]["start"] == START and requests[-1]["end"] == END
        assert all(call["timezone"] == "UTC" for call in requests)
    asyncio.run(check())


def test_explicit_gap_request_completes_after_partial_timeout_without_replacing_old_data():
    async def check():
        provider, manager, run, _, _, route = setup(block_second=True)
        await run()
        partial = await manager.read_bars(symbol="QQQ", timeframe="bar_1d")
        assert partial
        provider.block_second = False
        gaps = route["_detect_historical_gap_ranges"](timeframe="bar_1d", items=partial,
                                                     request_start=START, request_end=END)
        tail = next((bounds for bounds in gaps if bounds[1] == END), None)
        assert tail is not None
        await run(*tail)
        final = await manager.read_bars(symbol="QQQ", timeframe="bar_1d")
        assert [row["timestamp"] for row in final] == [row.time.isoformat() for row in provider.bars]
        assert set(row["timestamp"] for row in partial) <= set(row["timestamp"] for row in final)
    asyncio.run(check())


@pytest.mark.parametrize("timeframe", ["bar_1d", "1d", "1D"])
def test_daily_work_units_share_boundaries_without_exceeding_provider_span(timeframe):
    _, _, _, _, _, route = setup()
    ranges = route["_daily_backfill_ranges"](timeframe=timeframe, start=START, end=END)
    assert ranges[0][0] == START and ranges[-1][1] == END
    assert len(ranges) == 2
    assert all(timedelta(0) < end - start <= timedelta(days=365) for start, end in ranges)
    assert ranges[0][1] == ranges[1][0]


@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1h", "bar_1w", "unknown"])
def test_other_timeframes_keep_original_work_unit(timeframe):
    _, _, _, _, _, route = setup()
    assert route["_daily_backfill_ranges"](timeframe=timeframe, start=START, end=END) == [(START, END)]


def test_push_triggered_reads_do_not_enqueue_overlapping_work():
    async def check():
        _, manager, run, requests, notices, route = setup()
        observed = []
        async def on_push(request):
            cached = await manager.read_bars(symbol="QQQ", timeframe="bar_1d")
            await route["_schedule_historical_backfill_tasks"](
                request, symbol="QQQ", timeframe="bar_1d",
                ranges=[(START, END), (datetime.fromisoformat(cached[-1]["timestamp"]), END)],
            )
            observed.append(dict(route["_IB_HISTORICAL_BACKFILL_PENDING"]))
        route["_on_push"] = on_push
        await run()
        assert len(requests) == len(notices) == len(observed) == 2
        assert all(not pending for pending in observed)
    asyncio.run(check())


def test_cancellation_keeps_already_persisted_daily_prefix():
    async def check():
        provider, manager, run, _, notices, route = setup(block_second=True)
        first_written = asyncio.Event()
        async def on_push(request):
            first_written.set()
        route["_on_push"] = on_push
        task = asyncio.create_task(run())
        await asyncio.wait_for(first_written.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await manager.read_bars(symbol="QQQ", timeframe="bar_1d")
        assert len(notices) == 1 and len(provider.calls) <= 2
        assert not route["_IB_HISTORICAL_BACKFILL_PENDING"]
        assert not route["_IB_HISTORICAL_BACKFILL_ACTIVE"]
        assert not route["_IB_HISTORICAL_BACKFILL_TASKS"]
    asyncio.run(check())


def test_shared_cache_retains_600_daily_bars_with_default_limit_and_merges_small_updates():
    async def check():
        provider, manager, run, _, _, _ = setup("BTCUSD")
        await run()
        full = await manager.read_bars(symbol="BTCUSD", timeframe="bar_1d")
        assert len(full) == len(provider.bars) == 600
        await manager.store_bars(symbol="BTCUSD", timeframe="bar_1d", bars=[{**full[-1], "close": 104.0}])
        after = await manager.read_bars(symbol="BTCUSD", timeframe="bar_1d")
        assert len(after) == 600
        assert after[0] == full[0]
        assert after[-1]["close"] == 104.0
    asyncio.run(check())


@pytest.mark.parametrize("symbol", ["QQQ", "BTCUSD"])
def test_native_kline_http_reads_all_600_day_cache_without_tail_truncation(symbol):
    from fastapi import FastAPI, Query, Depends, HTTPException, Request, status
    from fastapi.testclient import TestClient
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.market_data import aggregate_records, floor_timestamp, normalize_interval_token
    from src.market_data.query import MarketDataQueryError
    provider, manager, run, _, _, scope = setup(symbol)
    asyncio.run(run())
    before_calls = len(provider.calls)
    query = MarketDataQueryService(manager)
    scope.update(contextlib=contextlib, FastAPI=FastAPI, Query=Query, Depends=Depends, HTTPException=HTTPException,
                 Request=Request, status=status, MarketDataQueryService=MarketDataQueryService,
                 MarketDataQueryError=MarketDataQueryError, _get_query_service=lambda: query,
                 _get_default_timeframe=lambda: "bar_1d", aggregate_records=aggregate_records,
                 floor_timestamp=floor_timestamp, normalize_interval_token=normalize_interval_token,
                 native_daily_session=native_daily_session, infer_security_type=infer_security_type)
    names = {"get_kline", "get_historical", "_coerce_query_timeframe", "_build_historical_response",
             "_build_kline_response", "_aggregate_fallback_records", "_record_in_window",
             "_merge_bar_records", "_decorate_bar_records"}
    tree = ast.parse((ROOT / "src/market_data/routes/market.py").read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    for node in nodes:
        node.decorator_list = []
    compile_nodes(nodes, scope)
    scope["_schedule_historical_backfill_tasks"] = AsyncMock()
    app = FastAPI()
    app.state.history_cache_manager = manager
    app.get("/market/kline")(scope["get_kline"])
    with TestClient(app) as http:
        response = http.get("/market/kline", params={
            "symbol": symbol, "timeframe": "bar_1d", "interval_seconds": 86400,
            "duration_seconds": 600 * 86400, "end": END.isoformat(),
        })
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["count"] == len(provider.bars)
    assert [row["timestamp"] for row in payload["items"]] == [row.time.isoformat() for row in provider.bars]
    assert payload["items"][0]["timestamp"] < "2026-06-29"
    assert all(row["close"] == 103.0 and row["volume"] == 1729.0 for row in payload["items"])
    assert len(provider.calls) == before_calls
