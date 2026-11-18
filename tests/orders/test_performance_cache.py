"""Requests reuse event-owned replays and revision-scoped strategy projections."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from src.orders.daily_metrics_cache import BindingVersion, DailyMetricsCache
from src.orders.performance_service import CurrentPerformanceAccountScope, PerformanceScopeError, PerformanceService
from src.performance_cache import CachedPerformanceLedger
from src.strategy_spec_service.performance import load_performance_ledger
from tests.orders.performance_fixtures import FactsRepository, performance_client, shared_close


def installed_cache():
    repository = FactsRepository(shared_close())
    state = SimpleNamespace(account="DU1", revision=1)

    async def scope():
        return CurrentPerformanceAccountScope("ib", "paper", "logical", state.account, state.revision)

    async def binding():
        return BindingVersion.from_scope(await scope())

    repository.performance_account_scope_provider = scope
    repository.daily_metrics_cache = DailyMetricsCache(repository, binding)
    return repository, state


@pytest.mark.parametrize("reader", ["ledger", "daily", "strategy"])
def test_same_scope_event_refresh_during_read_uses_latest_snapshot(monkeypatch, reader):
    async def run():
        from unittest.mock import AsyncMock
        import httpx
        from fastapi import FastAPI
        from src.orders.daily_metrics_cache import day_bounds
        from src.orders.routes.orders import router

        repository, _ = installed_cache()
        cache = repository.daily_metrics_cache
        cache.clock = lambda: datetime(2026, 10, 1, 15, tzinfo=timezone.utc)
        await cache.refresh()
        previous = cache._snapshot
        original_binding = cache._binding
        wake, published = asyncio.Event(), asyncio.Event()
        reads = 0

        async def worker():
            await wake.wait()
            repository.rows[-1]["execution_commission"] += 1
            await cache.refresh()
            published.set()

        async def binding():
            nonlocal reads
            reads += 1
            if reads == 2:
                wake.set()
                await published.wait()
            return await original_binding()

        monkeypatch.setattr(cache, "_binding", binding)
        task = asyncio.create_task(worker())
        try:
            if reader == "ledger":
                result = await PerformanceService(repository).current_account_ledger()
                assert result is cache._snapshot[5]
                assert result.revision != previous[5].revision
            elif reader == "daily":
                start, end = day_bounds(cache.clock())
                result = await cache.read([1], start_at=start, end_at=end)
                assert result[0]["daily_pnl"] == 197.0
            else:
                app = FastAPI()
                app.state.order_repository = repository
                broker = SimpleNamespace(get_positions=AsyncMock(return_value=[SimpleNamespace(
                    symbol="AAPL", account="DU1", sec_type="STK", contract_id=None,
                    local_symbol="stk:AAPL", position=10,
                )]))
                app.state.order_service = SimpleNamespace(_ensure_ib_client=AsyncMock(return_value=broker))
                app.include_router(router)
                async with httpx.AsyncClient(base_url="http://orders", transport=httpx.ASGITransport(app=app)) as client:
                    response = await client.get("/orders/strategy-positions", params={"symbol": "AAPL"})
                assert response.status_code == 200, response.text
                assert response.json()["ledgerRevision"] == cache._snapshot[5].revision
                assert [(p["ownerId"], p["quantity"]) for p in response.json()["positions"]] == [
                    ("spec-deployment:2", "10"),
                ]
            assert cache._snapshot is not previous
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


@pytest.mark.parametrize("change", ["binding", "account", "invalidated", "day"])
@pytest.mark.parametrize("reader", ["ledger", "daily"])
def test_refresh_during_read_still_rejects_changed_or_unavailable_scope(monkeypatch, change, reader):
    async def run():
        from src.orders.daily_metrics_cache import day_bounds

        repository, state = installed_cache()
        cache = repository.daily_metrics_cache
        now = datetime(2026, 10, 1, 15, tzinfo=timezone.utc)
        cache.clock = lambda: now
        await cache.refresh()
        start, end = day_bounds(now)
        original_binding = cache._binding
        reads = 0

        async def binding():
            nonlocal reads, now
            reads += 1
            if reads == 2:
                if change == "invalidated":
                    cache._snapshot = None
                else:
                    if change == "binding":
                        state.revision += 1
                    elif change == "account":
                        state.account = "OTHER"
                    else:
                        now += timedelta(days=1)
                    await cache.refresh()
            return await original_binding()

        monkeypatch.setattr(cache, "_binding", binding)
        with pytest.raises(PerformanceScopeError, match="ACCOUNT_SCOPE_CHANGED"):
            if reader == "ledger":
                await PerformanceService(repository).current_account_ledger()
            else:
                await cache.read([1], start_at=start, end_at=end)
    asyncio.run(run())


def test_repeated_strategy_requests_do_not_read_fills_replay_or_aggregate(monkeypatch):
    async def run():
        repository, _ = installed_cache()
        await repository.daily_metrics_cache.refresh()
        client = performance_client(repository)
        calls = []
        original = PerformanceLedger.snapshot

        def snapshot(self, **filters):
            calls.append(filters)
            return original(self, **filters)

        monkeypatch.setattr(PerformanceLedger, "snapshot", snapshot)
        try:
            first = await load_performance_ledger(client)
            bounds = dict(start=datetime(2026, 10, 1, tzinfo=timezone.utc),
                          end=datetime(2026, 10, 2, tzinfo=timezone.utc), owners={"spec-deployment:1"})
            result = first.snapshot(**bounds)
            assert float(result["metrics"]["netRealizedPnl"]) == 197.5
            reads, aggregations = len(repository.calls), len(calls)
            result["metrics"]["netRealizedPnl"] = "corrupted"
            for _ in range(3):
                second = await load_performance_ledger(client)
                assert second is first
                # Advancing 'now' without crossing a fact boundary does no work.
                result = second.snapshot(**{**bounds, "end": bounds["end"] + timedelta(minutes=1)})
                assert float(result["metrics"]["netRealizedPnl"]) == 197.5
            assert (len(repository.calls), len(calls)) == (reads, aggregations)
            # A fee-only correction invalidates both the replay and projection.
            repository.rows[-1]["execution_commission"] += 1
            await repository.daily_metrics_cache.refresh()
            corrected = await load_performance_ledger(client)
            assert corrected is not first
            assert float(corrected.snapshot(**bounds)["metrics"]["netRealizedPnl"]) == 197.0
        finally:
            await client.aclose()
    asyncio.run(run())


def test_cold_or_changed_scope_never_rebuilds_from_http():
    async def run():
        repository, state = installed_cache()
        client = performance_client(repository)
        try:
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as cold:
                await load_performance_ledger(client)
            assert cold.value.status_code == 409
            assert not repository.calls
            await repository.daily_metrics_cache.refresh()
            await load_performance_ledger(client)
            reads = len(repository.calls)
            state.account, state.revision = "OTHER", 2
            with pytest.raises(HTTPException):
                await load_performance_ledger(client)
            assert len(repository.calls) == reads
            await repository.daily_metrics_cache.refresh()
            assert (await load_performance_ledger(client)).events == []
        finally:
            await client.aclose()
    asyncio.run(run())


def test_snapshot_api_uses_event_replay_without_requerying_executions():
    async def run():
        repository, _ = installed_cache()
        await repository.daily_metrics_cache.refresh()
        reads = len(repository.calls)
        for _ in range(3):
            result = await PerformanceService(repository).query(owners={"spec-deployment:1"})
            assert float(result["metrics"]["netRealizedPnl"]) == 197.5
        assert len(repository.calls) == reads
    asyncio.run(run())


def test_reporting_policy_is_captured_by_events_and_never_changes_strict_daily_pnl():
    async def run():
        repository, _ = installed_cache()
        orphan = dict(shared_close()[-1], id=99, adapter_execution_id="orphan",
                      entry_order_links=[], position_effect="CLOSE", execution_quantity=1)
        repository.rows.append(orphan)
        state = SimpleNamespace(environment="PAPER", reads=0)

        async def manifest():
            state.reads += 1
            return {"adapter_id":"ib", "profile_id":"ib", "environment":state.environment}

        repository.performance_manifest_provider = manifest
        await repository.daily_metrics_cache.refresh()
        service = PerformanceService(repository)
        strict = await service.current_account_ledger()
        reporting = await service.current_account_ledger(matched_reporting=True)
        assert strict.reporting_policy is None
        assert reporting.reporting_policy == "paper_matched_only"
        reads = state.reads
        await service.current_account_ledger(matched_reporting=True)
        assert state.reads == reads, "request reads no reporting manifest or executions"
        state.environment = "LIVE"
        await repository.daily_metrics_cache.refresh()
        assert (await service.current_account_ledger(matched_reporting=True)).reporting_policy is None
    asyncio.run(run())


def test_projection_keys_preserve_exact_execution_boundaries_and_lru_limit():
    ledger = PerformanceLedger([])
    ledger.events = [{"at": datetime(2026, 10, 1, 14, tzinfo=timezone.utc)}]
    calls = []

    def project(**filters):
        calls.append(filters)
        end = filters.get("end")
        return {"selected": end is None or ledger.events[0]["at"] < end}

    ledger.snapshot = project
    cached = CachedPerformanceLedger(ledger, capacity=2)
    at = ledger.events[0]["at"]
    assert not cached.snapshot(end=at)["selected"]
    assert cached.snapshot(end=at + timedelta(microseconds=1))["selected"]
    assert cached.snapshot(end=at + timedelta(hours=1))["selected"]
    assert len(calls) == 2
    cached.snapshot(owners={"second"})
    cached.snapshot(end=at)
    assert len(calls) == 4
