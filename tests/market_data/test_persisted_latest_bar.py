"""Actual symbol lookup and shared cache; no provider requests or live freshness."""
import asyncio
from types import MethodType, SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.market_data.history_cache import HistoryCacheManager, redis_bar_key
from ..test_market_data_history_cache import _FakeRedis, _FakeRedisManager
from .test_commodity_bar_type import actual_method, config


class Unavailable(RuntimeError):
    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


def lookup_owner(manager, *, matching=False, symbol="NVDA", timeframe="bar_5m"):
    fn = actual_method("get_latest_bar_by_symbol")
    fn.__globals__.update(
        SymbolSubscriptionNotFoundError=LookupError,
        RealTimeDataUnavailableError=Unavailable,
        _coerce_supported_bar_timeframe=config._coerce_supported_bar_timeframe,
    )
    c = config.MarketDataSubscription(symbol=symbol, enable_bars=True, bar_timeframe=timeframe)
    owner = N(_history_cache_manager=manager,
              _resolve_subscription=AsyncMock(return_value=(c, True)) if matching else AsyncMock(side_effect=LookupError()),
              get_latest_bar=AsyncMock(return_value=None),
              _fetch_bar_snapshot=AsyncMock(return_value={"close": 888.0}))
    owner.lookup = MethodType(fn, owner)
    return owner


async def saved_cache(symbol="NVDA", timeframe="bar_5m"):
    redis = _FakeRedis()
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
    rows = [dict(timestamp="2026-11-13T20:45:00+00:00", open=160., high=162., low=159., close=160.5, volume=24.),
            dict(timestamp="2026-11-13T20:50:00+00:00", open=160.5, high=163., low=160., close=161., volume=37.)]
    await manager.store_bars(symbol=symbol, timeframe=timeframe, bars=rows)
    return manager, redis, rows[-1]


@pytest.mark.parametrize("symbol", ["NVDA", "TSLA"])
@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
@pytest.mark.parametrize("matching", [True, False])
def test_symbol_latest_reads_persisted_bar_without_provider_or_subscription(symbol, timeframe, matching):
    async def run():
        manager, redis, expected = await saved_cache(symbol, timeframe)
        owner = lookup_owner(manager, matching=matching, symbol=symbol, timeframe=timeframe)
        result = await owner.lookup(symbol, timeframe=timeframe, ensure_snapshot=False)
        assert result is not None
        for key, value in expected.items():
            assert result[key] == value
        assert result["symbol"] == symbol
        assert "observed_at" not in result
        assert result.get("delivery_kind") != "PUSH"
        owner._fetch_bar_snapshot.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("selector,value", [("sec_type", "STK"), ("exchange", "SMART"),
                                            ("currency", "USD"), ("local_symbol", "NVDA"),
                                            ("sec_type", ""), ("exchange", ""),
                                            ("currency", ""), ("local_symbol", "")])
def test_identity_selectors_cannot_fall_back_to_symbol_only_cache(selector, value):
    async def run():
        manager, redis, expected = await saved_cache()
        manager.latest_bar = AsyncMock(side_effect=AssertionError("identity-filtered request cannot use symbol-only history"))
        owner = lookup_owner(manager)
        assert await owner.lookup("NVDA", timeframe="bar_5m", ensure_snapshot=False,
                                  **{selector: value}) is None
        manager.latest_bar.assert_not_awaited()
        owner._fetch_bar_snapshot.assert_not_awaited()
    asyncio.run(run())


def test_missing_timeframe_does_not_guess_a_cached_interval():
    async def run():
        manager, redis, expected = await saved_cache()
        manager.latest_bar = AsyncMock()
        owner = lookup_owner(manager)
        assert await owner.lookup("NVDA", ensure_snapshot=False) is None
        manager.latest_bar.assert_not_awaited()
    asyncio.run(run())


def test_subscription_ambiguity_is_not_hidden_by_persisted_cache():
    async def run():
        manager, redis, expected = await saved_cache()
        owner = lookup_owner(manager)
        owner._resolve_subscription.side_effect = ValueError("ambiguous subscription")
        with pytest.raises(ValueError, match="ambiguous"):
            await owner.lookup("NVDA", timeframe="bar_5m", ensure_snapshot=False)
    asyncio.run(run())


def test_memory_bar_retains_priority_and_explicit_snapshot_remains_explicit():
    async def run():
        manager, redis, expected = await saved_cache()
        owner = lookup_owner(manager, matching=True)
        owner.get_latest_bar.return_value = {"close": 777.0}
        assert await owner.lookup("NVDA", timeframe="bar_5m", ensure_snapshot=False) == {"close": 777.0}
        assert await owner.lookup("NVDA", timeframe="bar_5m", ensure_snapshot=True) == {"close": 888.0}
        owner._fetch_bar_snapshot.assert_awaited_once()
    asyncio.run(run())


def test_latest_shared_cache_reads_one_tail_record_only():
    class CountRedis(_FakeRedis):
        def __init__(self):
            super().__init__()
            self.reads = []
        async def lrange(self, key, start, end):
            self.reads.append((key, start, end))
            return await super().lrange(key, start, end)
    async def run():
        redis = CountRedis()
        manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
        await manager.store_bars(symbol="NVDA", timeframe="bar_5m", bars=[{
            "timestamp": "2026-11-13T20:50:00+00:00", "close": 161., "open":160., "high":162., "low":159., "volume":37.}])
        redis.reads.clear()
        result = await manager.latest_bar(symbol="NVDA", timeframe="bar_5m")
        assert result["timestamp"] == "2026-11-13T20:50:00+00:00"
        assert result["start"] == result["timestamp"]
        assert result["end"] == "2026-11-13T20:55:00+00:00"
        assert redis.reads == [(redis_bar_key("NVDA", "bar_5m"), -1, -1)]
    asyncio.run(run())


@pytest.mark.parametrize("payloads", [[], [b"not-json"], [b'{}']])
def test_missing_or_corrupt_tail_remains_missing(payloads):
    async def run():
        manager, redis, expected = await saved_cache()
        redis.lists[redis_bar_key("NVDA", "bar_5m")] = payloads
        assert await lookup_owner(manager).lookup("NVDA", timeframe="bar_5m", ensure_snapshot=False) is None
    asyncio.run(run())


def http_app(owner):
    import ast
    from pathlib import Path
    from fastapi import FastAPI, Query, Depends, HTTPException, status
    owner.get_latest_bar_by_symbol = owner.lookup
    source = ast.parse((Path(__file__).parents[2] / "src/market_data/routes/subscription.py").read_text())
    names = {"get_latest_bar", "_resolve_symbol_params", "_parse_subscription_components", "_raise_realtime_unavailable_http"}
    nodes = [n for n in source.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    for node in nodes:
        node.decorator_list = []
    scope = dict(asyncio=asyncio, Query=Query, Depends=Depends, HTTPException=HTTPException,
                 status=status, MarketDataService=N, _get_service=lambda: owner,
                 _LATEST_BAR_READ_TIMEOUT_SECONDS=2.0, SymbolSubscriptionAmbiguousError=ValueError,
                 RealTimeDataUnavailableError=Unavailable)
    prelude = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[prelude, *nodes], type_ignores=[])), "<actual-cached-bar-route>", "exec"), scope)
    app = FastAPI()
    app.get("/market/bar/latest")(scope["get_latest_bar"])
    return app


@pytest.mark.parametrize("symbol", ["NVDA", "TSLA"])
@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
def test_native_http_reads_shared_cache_and_keeps_selector_and_ambiguity_errors(symbol, timeframe):
    from fastapi.testclient import TestClient
    manager, redis, expected = asyncio.run(saved_cache(symbol, timeframe))
    owner = lookup_owner(manager, symbol=symbol, timeframe=timeframe)
    owner.get_latest_bar_by_symbol = owner.lookup
    app = http_app(owner)
    params = {"symbol": symbol, "timeframe": timeframe}
    with TestClient(app) as http:
        result = http.get("/market/bar/latest", params=params)
        assert result.status_code == 200, result.text
        for key, value in expected.items():
            assert result.json()[key] == value
        assert http.get("/market/bar/latest", params={**params, "exchange": "SMART"}).status_code == 404
        owner._resolve_subscription.side_effect = ValueError("ambiguous")
        assert http.get("/market/bar/latest", params=params).status_code == 409
        owner._resolve_subscription.side_effect = LookupError()
        redis.lists.clear()
        assert http.get("/market/bar/latest", params=params).status_code == 404
        manager.latest_bar = AsyncMock(side_effect=OSError("cache disconnected"))
        assert http.get("/market/bar/latest", params=params).status_code == 503
    owner._fetch_bar_snapshot.assert_not_awaited()


def test_cache_failure_is_not_reported_as_missing_or_replaced_by_provider():
    async def run():
        manager, redis, expected = await saved_cache()
        manager.latest_bar = AsyncMock(side_effect=OSError("cache disconnected"))
        owner = lookup_owner(manager)
        with pytest.raises(Unavailable) as failure:
            await owner.lookup("NVDA", timeframe="bar_5m", ensure_snapshot=False)
        assert failure.value.reason == "cache_unavailable"
        owner._fetch_bar_snapshot.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["raises", "none"])
def test_real_manager_redis_acquisition_failure_is_http_503(failure):
    from fastapi.testclient import TestClient
    client_reader = AsyncMock(side_effect=OSError("Redis disconnected")) if failure == "raises" else AsyncMock(return_value=None)
    manager = HistoryCacheManager(redis_manager=N(get_client=client_reader))
    owner = lookup_owner(manager)
    with TestClient(http_app(owner)) as http:
        response = http.get("/market/bar/latest", params={"symbol": "NVDA", "timeframe": "bar_5m"})
        assert response.status_code == 503
        assert response.json()["detail"]["reason"] == "cache_unavailable"
    owner._fetch_bar_snapshot.assert_not_awaited()
