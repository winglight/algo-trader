"""Connection-event cold-history recovery using actual owner methods.

Broker, Redis transports and publishing are isolated; this is not live IB E2E.
"""
import ast
import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
import re
from types import MethodType, SimpleNamespace as N
from unittest.mock import AsyncMock, Mock

import pytest

from .test_commodity_bar_type import actual_method, config, gate


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 11, 15, 7, tzinfo=UTC)


def make_owner(symbol="NVDA", timeframe="bar_5m", *, warm=None, bars=True, stopped=True):
    source = ast.parse((Path(__file__).parents[2] / "src/market_data/service.py").read_text())
    service = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "MarketDataService")
    names = {"_resubscribe_active_streams", "_ensure_bootstrap_task", "_bootstrap_subscription",
             "_maybe_start_bar_stream_after_bootstrap", "_subscription_has_bar_data",
             "_cancel_bootstrap_task", "get_latest_bar"}
    helpers = {"_bar_to_dict", "_to_iso", "_parse_duration", "_timeframe_interval",
               "_parse_iso_timestamp", "_merge_bar_history", "_bars_require_backfill"}
    nodes = [n for n in service.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    nodes += [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name in helpers]
    scope = actual_method("_bootstrap_subscription").__globals__
    scope.update(asyncio=asyncio, datetime=Clock, suppress=suppress,
                 _TIMEFRAME_REGEX=re.compile(r"^bar_(?P<value>\d+)(?P<unit>[smhdw])$", re.I),
                 _DURATION_PATTERN=re.compile(r"^\s*(?P<value>\d+)\s*(?P<unit>[A-Za-z]+)\s*$"),
                 historical_bar_is_complete=lambda *a, **kw: True)
    prelude = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[prelude, *nodes], type_ignores=[])), "<actual-reconnect-owner>", "exec"), scope)
    c = config.MarketDataSubscription(symbol=symbol, sec_type="STK", enable_bars=bars,
                                      enable_dom=False, enable_ticker=False,
                                      bar_timeframe=timeframe, bar_duration="7 D")
    stamp = datetime(2026, 11, 13, 20, 50, tzinfo=UTC)
    bar = N(time=stamp, open=160.0, high=162.0, low=159.0, close=161.0,
            volume=37.0, wap=None, count=4)
    record = scope["_bar_to_dict"](bar)
    persisted = [record] if warm == "manager" else []
    client = N(connected=False, get_historical_data=AsyncMock(return_value=[bar]))
    client.connection_state_snapshot = lambda: {"connected": client.connected}
    async def store(**kw):
        persisted[:] = [dict(row) for row in kw["bars"]]
    manager = N(read_bars=AsyncMock(side_effect=lambda **kw: list(persisted)),
                store_bars=AsyncMock(side_effect=store))
    owner = N(settings=config.MarketDataServiceSettings(),
              _subscriptions_lock=asyncio.Lock(), _state_lock=asyncio.Lock(),
              _subscriptions={}, _bootstrap_tasks={}, _contract_qualification_epoch=0,
              _broker_manifest_cache={"adapter_id": "ibkr_paper"},
              _broker_health_changed=asyncio.Event(), _deadlines=N(reset=Mock(), notify=Mock()),
              _ib_client=client, _ensure_ib_client=AsyncMock(return_value=client),
              _history_cache_manager=manager, _historical_gate=None,
              _latest_bar={}, _historical_bars={}, _bar_watermarks={}, _stream_push_marks={},
              _load_redis_bars=AsyncMock(return_value=[record] if warm == "redis" else []),
              _write_bars_to_redis=AsyncMock(), _broker_adapter_is_simulated=AsyncMock(return_value=False),
              _bootstrap_history_timeout_seconds=lambda: 2.0,
              _normalization_context=lambda candidate: None,
              _normalise_bar_values=lambda candidate, row, **kw: (row, None),
              _claim_live_request=gate, _ensure_stream_watchdog=Mock(),
              _builtin_indicators=N(update_bars=lambda *a: {}),
              _serialize_bar_snapshot=lambda handle, rows: {"bars": rows},
              _publish=AsyncMock(), _indicator_channel=lambda symbol: "indicators-"+symbol,
              _mark_stream_push=AsyncMock(), _get_subscription_config=AsyncMock(return_value=(c, True)))
    def enforce(candidate, rows=None):
        if rows is not None:
            owner._historical_bars[candidate.subscription_id] = list(rows)
        return owner._historical_bars.get(candidate.subscription_id, [])
    owner._enforce_bar_history_limit = enforce
    handle = N(config=c, bar_task=None, ensure_contract=AsyncMock(return_value=N(secType="STK")))
    async def start():
        handle.bar_task = N()
    async def stop(**kw):
        handle.bar_task = None
        return stopped
    handle.start = AsyncMock(side_effect=start)
    handle.stop = AsyncMock(side_effect=stop)
    handle.ensure_bar_stream_started = Mock(side_effect=lambda: setattr(handle, "bar_task", N()))
    owner._subscriptions[c.subscription_id] = handle
    for name in names:
        setattr(owner, name, MethodType(scope[name], owner))
    if warm == "memory":
        owner._latest_bar[c.subscription_id] = dict(record)
        owner._historical_bars[c.subscription_id] = [dict(record)]
    return owner, handle, client, manager, record


async def drain(owner):
    tasks = list(owner._bootstrap_tasks.values())
    if tasks:
        await asyncio.gather(*tasks)


@pytest.mark.parametrize("symbol", ["NVDA", "TSLA"])
@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
def test_offline_first_bootstrap_recovers_history_on_connection_event(symbol, timeframe):
    async def run():
        owner, handle, client, manager, record = make_owner(symbol, timeframe)
        owner._ensure_bootstrap_task(handle, reason="subscription_start")
        await drain(owner)
        assert not owner._latest_bar
        client.get_historical_data.assert_not_awaited()
        client.connected = True
        await owner._resubscribe_active_streams()
        await drain(owner)
        assert await owner.get_latest_bar(handle.config.subscription_id) == record
        client.get_historical_data.assert_awaited_once()
        manager.store_bars.assert_awaited_once()
        assert manager.store_bars.await_args.kwargs["bars"] == [record]
        owner._mark_stream_push.assert_awaited_once_with(handle.config.subscription_id, "bars", delivery_kind="READ")
        assert not owner._bootstrap_tasks
        await owner._resubscribe_active_streams()
        await drain(owner)
        client.get_historical_data.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("warm", ["memory", "redis", "manager"])
def test_reconnect_reuses_warm_history_without_provider_reread(warm):
    async def run():
        owner, handle, client, manager, record = make_owner(warm=warm)
        client.connected = True
        await owner._resubscribe_active_streams()
        await drain(owner)
        assert owner._latest_bar[handle.config.subscription_id] == record
        client.get_historical_data.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("bars,stopped", [(False, True), (True, False)])
def test_quote_only_or_failed_stop_does_not_start_history(bars, stopped):
    async def run():
        owner, handle, client, manager, record = make_owner(bars=bars, stopped=stopped)
        client.connected = True
        await owner._resubscribe_active_streams()
        await drain(owner)
        client.get_historical_data.assert_not_awaited()
        assert not owner._bootstrap_tasks
    asyncio.run(run())


def test_reconnect_replaces_old_source_bootstrap_without_blocking_new_fetch():
    async def run():
        owner, handle, client, manager, record = make_owner()
        cancelled = asyncio.Event()
        entered = asyncio.Event()
        release = asyncio.Event()
        old_entered = asyncio.Event()
        attempts = 0
        async def provider(*a, **kw):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                old_entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            entered.set()
            await release.wait()
            return [N(time=datetime.fromisoformat(record["timestamp"]), open=160., high=162.,
                      low=159., close=161., volume=37., wap=None, count=4)]
        client.connected = True
        client.get_historical_data.side_effect = provider
        owner._ensure_bootstrap_task(handle, reason="subscription_start")
        await asyncio.wait_for(old_entered.wait(), timeout=0.5)
        await owner._resubscribe_active_streams()
        assert cancelled.is_set()
        await asyncio.wait_for(entered.wait(), timeout=0.5)
        assert not owner._latest_bar
        release.set()
        await drain(owner)
        assert owner._latest_bar[handle.config.subscription_id] == record
    asyncio.run(run())


def test_old_push_mark_without_cached_bars_does_not_suppress_recovery():
    async def run():
        owner, handle, client, manager, record = make_owner()
        owner._stream_push_marks[handle.config.subscription_id] = {"bars": Clock.now(UTC)}
        client.connected = True
        await owner._resubscribe_active_streams()
        await drain(owner)
        assert owner._latest_bar[handle.config.subscription_id] == record
    asyncio.run(run())


def test_replaced_handle_during_stop_is_not_restarted_or_bootstrapped():
    async def run():
        owner, handle, client, manager, record = make_owner()
        async def replace(**kw):
            owner._subscriptions[handle.config.subscription_id] = N(config=handle.config)
            return True
        handle.stop.side_effect = replace
        client.connected = True
        await owner._resubscribe_active_streams()
        await drain(owner)
        handle.start.assert_not_awaited()
        client.get_historical_data.assert_not_awaited()
    asyncio.run(run())


def test_ordinary_bootstrap_still_fetches_missing_redis_history():
    async def run():
        owner, handle, client, manager, record = make_owner(warm="redis")
        client.connected = True
        await owner._bootstrap_subscription(handle)
        client.get_historical_data.assert_awaited_once()
        assert owner._latest_bar[handle.config.subscription_id] == record
    asyncio.run(run())
