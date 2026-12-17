import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.orders.daily_metrics_cache import (
    BindingVersion, DailyMetricsCache, binding_version_provider, day_bounds,
)
from src.orders.performance_service import CurrentPerformanceAccountScope, PerformanceScopeError, PerformanceService


def binding_repository(fetch_one, *, acquire=None, release=None, explicit_checkout=True):
    @asynccontextmanager
    async def session_factory():
        async def checkout():
            if acquire is not None:
                await acquire()

        async def execute(sql, parameters):
            row = await fetch_one(sql, parameters)
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))

        session = SimpleNamespace(execute=execute)
        if explicit_checkout:
            session.acquire_connection = checkout
        try:
            yield session
        finally:
            if release is not None:
                await release()

    return SimpleNamespace(session_factory=session_factory)


def fixture(monkeypatch):
    state = SimpleNamespace(now=datetime(2026, 10, 21, 12, tzinfo=timezone.utc),
                            revision=1, profile="paper", account="logical-a", pnl=10.0,
                            reads=0, projects=0, scope_reads=0, ready=asyncio.Event())

    async def scope():
        state.scope_reads += 1
        return CurrentPerformanceAccountScope("ib", state.profile, state.account, "private-account", state.revision)

    async def binding():
        return BindingVersion(state.profile, "ib", state.account, state.revision)

    class Ledger:
        events = [{"owner": "spec-deployment:7"}]
        issues = []

        def snapshot(self, *, start, end, owners):
            state.projects += 1
            return {"metrics": {"netRealizedPnl": state.pnl if owners == {"spec-deployment:7"} else 0,
                                "tradeCount": 1 if owners == {"spec-deployment:7"} else 0},
                    "ledgerRevision": str(state.pnl), "calculationVersion": "test", "quality": {"status": "COMPLETE"}}

    async def ledger(self, **kwargs):
        state.reads += 1
        assert kwargs == {"adapter_id": "ib", "account": "private-account"}
        state.ready.set()
        return Ledger()

    monkeypatch.setattr(PerformanceService, "ledger", ledger)
    cache = DailyMetricsCache(SimpleNamespace(performance_account_scope_provider=scope), binding,
                              clock=lambda: state.now)
    return cache, state


def test_cold_cache_does_not_fabricate_zero_or_compute_on_read(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        async def unexpected_binding():
            pytest.fail('A cold snapshot must not use a database connection')
        cache.binding_provider = unexpected_binding
        start, end = day_bounds(state.now)
        with pytest.raises(PerformanceScopeError, match="DAILY_METRICS_NOT_READY"):
            await cache.read([7], start_at=start, end_at=end)
        assert (state.reads, state.projects, state.scope_reads) == (0, 0, 0)
    asyncio.run(run())


def test_cached_reads_and_commission_correction_are_event_owned(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        start, end = day_bounds(state.now)
        await cache.refresh()
        counts = (state.reads, state.projects, state.scope_reads)
        for _ in range(3):
            rows = await cache.read([7, 8], start_at=start, end_at=end)
            assert [r["daily_pnl"] for r in rows] == [10.0, 0.0]
            rows[0]["quality"]["status"] = "mutated"
        assert counts == (state.reads, state.projects, state.scope_reads)
        state.pnl = 8.0  # A fee-only event replaces, rather than adds, the projection.
        await cache.refresh()
        rows = await cache.read([7], start_at=start, end_at=end)
        assert rows[0]["daily_pnl"] == 8.0
        assert rows[0]["quality"]["status"] == "COMPLETE"
        await cache.refresh()  # Replayed event is idempotent.
        assert (await cache.read([7], start_at=start, end_at=end))[0]["daily_pnl"] == 8.0
    asyncio.run(run())


@pytest.mark.parametrize("field,value", [("revision", 2), ("account", "logical-b"), ("profile", "live")])
def test_rebind_and_switch_never_return_previous_scope(monkeypatch, field, value):
    async def run():
        cache, state = fixture(monkeypatch)
        start, end = day_bounds(state.now)
        await cache.refresh()
        setattr(state, field, value)
        with pytest.raises(PerformanceScopeError, match="DAILY_METRICS_NOT_READY"):
            await cache.read([7], start_at=start, end_at=end)
        assert state.reads == 1
        state.pnl = 3.0
        await cache.refresh()
        assert (await cache.read([7], start_at=start, end_at=end))[0]["daily_pnl"] == 3.0
    asyncio.run(run())


def test_midnight_does_not_return_yesterday_and_restart_rebuilds(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        await cache.refresh()
        state.now = day_bounds(state.now)[1]
        start, end = day_bounds(state.now)
        with pytest.raises(PerformanceScopeError, match="DAILY_METRICS_NOT_READY"):
            await cache.read([7], start_at=start, end_at=end)
        state.pnl = 0
        await cache.refresh()
        assert (await cache.read([7], start_at=start, end_at=end))[0]["daily_pnl"] == 0
        restarted = DailyMetricsCache(cache.repository, cache.binding_provider, clock=lambda: state.now)
        task = asyncio.create_task(restarted.run())
        try:
            for _ in range(10):
                await asyncio.sleep(0)
                if restarted._snapshot is not None:
                    break
            assert (await restarted.read([7], start_at=start, end_at=end))[0]["daily_pnl"] == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_binding_race_discards_projection_and_failed_refresh_clears_cache(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        await cache.refresh()
        async def changed():
            return BindingVersion("paper", "ib", "other-account", 2)
        cache.binding_provider = changed
        with pytest.raises(PerformanceScopeError, match="ACCOUNT_SCOPE_CHANGED"):
            await cache.refresh()
        assert cache._snapshot is None
    asyncio.run(run())


@pytest.mark.parametrize("explicit_checkout", [True, False])
def test_binding_read_uses_only_nonsecret_metadata_and_detects_selection_race(explicit_checkout):
    async def run():
        calls = []
        async def selected():
            return "paper"
        async def row(sql, params):
            calls.append(sql)
            assert params == ("paper",)
            assert "secret" not in sql and "broker_account_ref" not in sql and "enabled" not in sql
            return {"profile_id": "paper", "adapter_type": "ib", "current_broker_account_id": "logical", "revision": 1,
                    "account_id": "logical", "account_status": "verified", "account_deleted_at": None}
        repository = binding_repository(row, explicit_checkout=explicit_checkout)
        provider = binding_version_provider(repository, selected)
        assert await provider() == BindingVersion("paper", "ib", "logical", 1)
        sequence = iter(["paper", "live"])
        async def racing():
            return next(sequence)
        with pytest.raises(PerformanceScopeError, match="ACCOUNT_SCOPE_CHANGED"):
            await binding_version_provider(repository, racing)()
    asyncio.run(run())


@pytest.mark.parametrize("changes,reason", [
    ({"current_broker_account_id": None, "account_id": None}, "ACCOUNT_UNBOUND"),
    ({"account_id": None}, "ACCOUNT_NOT_FOUND"),
    ({"account_deleted_at": "deleted"}, "ACCOUNT_DELETED"),
])
def test_binding_metadata_retains_safe_failure_reason(changes, reason):
    async def run():
        async def selected():
            return "paper"
        async def row(sql, params):
            assert "LEFT JOIN" in sql
            return {"profile_id": "paper", "adapter_type": "ib", "current_broker_account_id": "logical",
                    "revision": 1, "account_id": "logical", "account_status": "verified",
                    "account_deleted_at": None, **changes}
        provider = binding_version_provider(binding_repository(row), selected)
        with pytest.raises(PerformanceScopeError) as error:
            await provider()
        assert error.value.detail == {"code": "ACCOUNT_SCOPE_UNAVAILABLE", "reason": reason,
                                      "message": f"ACCOUNT_SCOPE_UNAVAILABLE: {reason}"}
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["selection.read", "database.checkout", "database.query", "database.release",
                                  "selection.recheck"])
async def test_binding_timeout_reports_the_waiting_phase_and_recovers(monkeypatch, caplog, phase):
    from src.orders import daily_metrics_cache

    monkeypatch.setattr(daily_metrics_cache, "MANIFEST_TIMEOUT_SECONDS", 0.02)
    fail = False
    reads = 0
    checkouts = 0

    async def wait_if_failed(current):
        if phase == current and fail:
            await asyncio.Event().wait()

    async def selected():
        nonlocal reads
        reads += 1
        await wait_if_failed("selection.read" if reads % 2 else "selection.recheck")
        return "paper"

    async def checkout():
        nonlocal checkouts
        checkouts += 1
        await wait_if_failed("database.checkout")

    async def fetch(_, __):
        await wait_if_failed("database.query")
        return {"profile_id": "paper", "adapter_type": "ib", "current_broker_account_id": "logical",
                "revision": 1, "account_id": "logical"}

    async def release():
        await wait_if_failed("database.release")

    cache, state = fixture(monkeypatch)
    cache.binding_provider = binding_version_provider(binding_repository(fetch, acquire=checkout, release=release),
                                                     selected)
    state.account = "logical"
    await cache.refresh()
    fail = True
    start, end = day_bounds(state.now)
    with pytest.raises(PerformanceScopeError) as exc:
        await cache.read([7], start_at=start, end_at=end)
    assert exc.value.detail["reason"] == "PROVIDER_TIMEOUT"
    record, = caplog.records
    assert record.stage == f"binding.{phase}"
    assert record.elapsed_ms >= 0
    assert record.database_error_code is None
    counts = (reads, checkouts)
    with pytest.raises(PerformanceScopeError) as repeated:
        await cache.read([7], start_at=start, end_at=end)
    assert repeated.value.detail['reason'] == 'PROVIDER_TIMEOUT'
    assert (reads, checkouts) == counts
    assert cache._wake.is_set()
    fail = False
    await cache.refresh()
    assert (await cache.read([7], start_at=start, end_at=end))[0]["daily_pnl"] == 10


@pytest.mark.asyncio
async def test_binding_callers_time_out_while_shared_checkout_cleans_up(monkeypatch, caplog):
    from src.orders import daily_metrics_cache

    monkeypatch.setattr(daily_metrics_cache, "MANIFEST_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(daily_metrics_cache, "BINDING_TIMEOUT_CLEANUP_GRACE_SECONDS", 0.03)
    cleaning, released = asyncio.Event(), asyncio.Event()
    checkouts = 0
    row = {"profile_id": "paper", "adapter_type": "ib", "current_broker_account_id": "logical",
           "revision": 1, "account_id": "logical"}

    async def selected():
        return "paper"

    async def fetch(_, __):
        return row

    async def checkout():
        nonlocal checkouts
        checkouts += 1
        if checkouts == 1:
            await asyncio.Future()

    async def release():
        if checkouts == 1:
            cleaning.set()
            await released.wait()

    provider = binding_version_provider(binding_repository(fetch, acquire=checkout, release=release), selected)
    first = asyncio.create_task(provider())
    try:
        await asyncio.wait_for(cleaning.wait(), 1)
        second = asyncio.create_task(provider())
        results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 0.3)
        assert all(isinstance(error, PerformanceScopeError) and error.detail.get("reason") == "PROVIDER_TIMEOUT"
                   for error in results)
        assert not released.is_set() and checkouts == 1
    finally:
        released.set()
        await asyncio.gather(first, return_exceptions=True)

    await eventually(lambda: any(getattr(record, "stage", None) == "binding.database.checkout"
                                 for record in caplog.records))
    assert (await provider()).account_id == "logical"
    assert checkouts == 2


@pytest.mark.asyncio
async def test_concurrent_daily_reads_share_only_active_binding_checkouts(monkeypatch):
    cache, state = fixture(monkeypatch)
    await cache.refresh()
    entered, release = asyncio.Event(), asyncio.Event()
    checkouts = 0
    revision = 1

    async def selected():
        return "paper"

    async def checkout():
        nonlocal checkouts
        checkouts += 1
        entered.set()
        await release.wait()

    async def fetch(_, __):
        return {"profile_id": "paper", "adapter_type": "ib", "current_broker_account_id": "logical-a",
                "revision": revision, "account_id": "logical-a"}

    cache.binding_provider = binding_version_provider(binding_repository(fetch, acquire=checkout), selected)
    start, end = day_bounds(state.now)
    initiating = asyncio.create_task(cache.read([7], start_at=start, end_at=end))
    readers = [asyncio.create_task(cache.read([7], start_at=start, end_at=end)) for _ in range(24)]
    await entered.wait()
    initiating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await initiating
    assert checkouts == 1
    release.set()
    assert all(rows[0]["daily_pnl"] == 10 for rows in await asyncio.gather(*readers))
    assert checkouts == 2  # Each request still uses two successive observations.

    revision = 2
    with pytest.raises(PerformanceScopeError, match="DAILY_METRICS_NOT_READY"):
        await cache.read([7], start_at=start, end_at=end)
    assert checkouts == 3


@pytest.mark.asyncio
async def test_late_binding_failure_does_not_invalidate_a_newer_snapshot(monkeypatch):
    cache, state = fixture(monkeypatch)
    await cache.refresh()
    original_binding = cache.binding_provider
    started, finish = asyncio.Event(), asyncio.Event()

    async def blocked_binding():
        started.set()
        await finish.wait()
        raise TimeoutError

    cache.binding_provider = blocked_binding
    start, end = day_bounds(state.now)
    read = asyncio.create_task(cache.read([7], start_at=start, end_at=end))
    await started.wait()
    cache.binding_provider = original_binding
    state.pnl = 20
    await cache.refresh()
    finish.set()
    with pytest.raises(PerformanceScopeError):
        await read
    assert (await cache.read([7], start_at=start, end_at=end))[0]['daily_pnl'] == 20


def test_ny_dst_day_boundaries():
    start, end = day_bounds(datetime(2026, 11, 1, 12, tzinfo=timezone.utc))
    assert end - start == timedelta(hours=25)


async def eventually(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize('reason, level', [
    ('UPSTREAM_UNAVAILABLE', 'WARNING'),
    ('UPSTREAM_AUTHENTICATION_REQUIRED', 'ERROR'),
])
def test_worker_keeps_scope_unavailable_until_a_successful_source_read(monkeypatch, caplog, reason, level):
    async def run():
        cache, state = fixture(monkeypatch)
        scope = cache.repository.performance_account_scope_provider
        start, end = day_bounds(state.now)
        await cache.refresh()

        async def unavailable():
            raise PerformanceScopeError('ACCOUNT_SCOPE_UNAVAILABLE', reason)

        cache.repository.performance_account_scope_provider = unavailable
        task = asyncio.create_task(cache.run())
        try:
            await eventually(lambda: cache._error is not None)
            with pytest.raises(PerformanceScopeError, match='ACCOUNT_SCOPE_UNAVAILABLE'):
                await cache.read([7], start_at=start, end_at=end)
            record, = caplog.records
            assert record.levelname == level
            assert bool(record.exc_info) == (level == 'ERROR')

            cache.repository.performance_account_scope_provider = scope
            cache.notify({7})
            await eventually(lambda: cache._snapshot is not None)
            assert (await cache.read([7], start_at=start, end_at=end))[0]['daily_pnl'] == 10.0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_worker_coalesces_events_and_checks_only_metadata_while_idle(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        published = []
        async def publish(ids):
            published.append(set(ids))
        cache.notify({7, 8})
        cache.notify({7})
        assert state.reads == 0
        task = asyncio.create_task(cache.run(publish=publish, metadata_interval=0.01))
        try:
            await eventually(lambda: len(published) == 1)
            assert published == [{7, 8}] and state.reads == 1
            await asyncio.sleep(0.035)
            assert state.reads == 1  # No periodic ledger replay.
            state.revision = 2  # Simulate a missed binding event during transport reconnect.
            state.pnl = 4.0
            await eventually(lambda: len(published) == 2)
            assert state.reads == 2
            assert cache._snapshot[0].revision == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_worker_rebuilds_immediately_when_publication_crosses_midnight(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        published = []

        async def publish(ids):
            published.append(set(ids))
            if len(published) == 1:
                state.now = day_bounds(state.now)[1]
                state.pnl = 0

        task = asyncio.create_task(cache.run(publish=publish, metadata_interval=30))
        try:
            await eventually(lambda: len(published) == 2)
            start, end = day_bounds(state.now)
            assert (await cache.read([7], start_at=start, end_at=end))[0]['daily_pnl'] == 0
            assert state.reads == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_publish_retry_retains_zero_owner_without_replaying_ledger(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        calls = []
        async def publish(ids):
            calls.append(set(ids))
            if len(calls) == 1:
                raise RuntimeError("transport unavailable")
        cache.notify({8})
        task = asyncio.create_task(cache.run(publish=publish, metadata_interval=0.01))
        try:
            await eventually(lambda: len(calls) == 2)
            assert calls == [{7, 8}, {7, 8}]
            assert state.reads == 1
            assert not cache._pending
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_midnight_during_read_never_returns_yesterday(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        start, end = day_bounds(state.now)
        await cache.refresh()
        calls = 0
        async def binding():
            nonlocal calls
            calls += 1
            if calls == 2:
                state.now = end
            return BindingVersion(state.profile, "ib", state.account, state.revision)
        cache.binding_provider = binding
        with pytest.raises(PerformanceScopeError, match="ACCOUNT_SCOPE_CHANGED"):
            await cache.read([7], start_at=start, end_at=end)
    asyncio.run(run())


def test_binding_unavailable_is_redacted_and_never_recomputes(monkeypatch):
    async def run():
        cache, state = fixture(monkeypatch)
        await cache.refresh()
        async def failure():
            raise RuntimeError("private database connection")
        cache.binding_provider = failure
        start, end = day_bounds(state.now)
        with pytest.raises(PerformanceScopeError) as error:
            await cache.read([7], start_at=start, end_at=end)
        assert str(error.value) == "ACCOUNT_SCOPE_UNAVAILABLE"
        assert "private" not in str(error.value.detail)
        assert state.reads == 1
    asyncio.run(run())


@pytest.mark.parametrize("channel", ["orders.status", "orders.fill", "orders.sync",
                                    "broker.adapter.changed", "broker_runner.account_binding.changed",
                                    "orders.disconnect"])
def test_pubsub_orders_keep_verified_snapshot_but_binding_and_disconnect_invalidate(monkeypatch, channel):
    async def run():
        cache, state = fixture(monkeypatch)
        start, end = day_bounds(state.now)
        queues = {}

        class Pubsub:
            async def listen(self, channels):
                queue = asyncio.Queue()
                for name in channels:
                    queues[name] = queue

                async def events():
                    while True:
                        payload = await queue.get()
                        if isinstance(payload, Exception):
                            raise payload
                        yield payload  # Real SDK yields payload only, without source channel.
                return events()

        task = asyncio.create_task(cache.run(
            Pubsub(), order_channels=("orders.status", "orders.fill", "orders.sync"),
        ))
        blocked, release = asyncio.Event(), asyncio.Event()
        try:
            await eventually(lambda: len(queues) == 5 and cache._snapshot is not None)
            await asyncio.sleep(0.01)  # Drain initial subscription wakeups.
            reads_before = state.reads
            refresh = cache.refresh

            async def delayed_refresh():
                blocked.set()
                await release.wait()
                await refresh()
            cache.refresh = delayed_refresh
            state.pnl = 8.0  # Committed execution/fee correction.
            disconnected = channel == "orders.disconnect"
            await queues["orders.fill" if disconnected else channel].put(
                RuntimeError("disconnected") if disconnected else {"deployment_id": 7},
            )
            await asyncio.wait_for(blocked.wait(), 2)
            if channel in {"orders.status", "orders.fill", "orders.sync"}:
                assert (await cache.read([7], start_at=start, end_at=end))[0]["daily_pnl"] == 10.0
                state.account = "logical-b"
                with pytest.raises(PerformanceScopeError, match="DAILY_METRICS_NOT_READY"):
                    await cache.read([7], start_at=start, end_at=end)
                state.account = "logical-a"
            else:
                with pytest.raises(PerformanceScopeError, match="DAILY_METRICS_NOT_READY"):
                    await cache.read([7], start_at=start, end_at=end)
            assert state.reads == reads_before  # GET does not replay executions.
            release.set()
            await eventually(lambda: cache._snapshot is not None and cache._snapshot[3][7]["daily_pnl"] == 8.0)
            assert (await cache.read([7], start_at=start, end_at=end))[0]["daily_pnl"] == 8.0
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())
