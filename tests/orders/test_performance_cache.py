"""Requests reuse event-owned replays and revision-scoped strategy projections."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from src.orders.daily_metrics_cache import BindingVersion, DailyMetricsCache
from src.orders.performance_service import CurrentPerformanceAccountScope, PerformanceService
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
