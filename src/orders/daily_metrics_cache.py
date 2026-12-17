"""Event-owned SPEC daily snapshots. HTTP reads never replay executions."""

from __future__ import annotations

import asyncio
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from .performance_service import MANIFEST_TIMEOUT_SECONDS, PerformanceScopeError, PerformanceService
from src.performance_cache import CachedPerformanceLedger
from src.account_scope_diagnostics import log_account_scope_failure

LOGGER = logging.getLogger(__name__)
MARKET_TZ = ZoneInfo("America/New_York")
BINDING_TIMEOUT_CLEANUP_GRACE_SECONDS = 0.25


def day_bounds(now):
    start = now.astimezone(MARKET_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


@dataclass(frozen=True)
class BindingVersion:
    profile_id: str
    adapter_id: str
    account_id: str
    revision: int

    @classmethod
    def from_scope(cls, scope):
        return cls(scope.profile_id, scope.adapter_id, scope.broker_account_id, scope.profile_revision)


def binding_version_provider(repository, selection_provider):
    """Read existing non-secret binding metadata, not Runner or account credentials."""
    inflight = None

    async def read_binding():
        stage, started = "binding.selection.read", monotonic()
        try:
            async with asyncio.timeout(MANIFEST_TIMEOUT_SECONDS):
                selected = await selection_provider()
                if not selected:
                    raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "ACTIVE_PROFILE_MISSING")
                stage, started = "binding.database.checkout", monotonic()
                async with repository.session_factory() as session:
                    checkout = getattr(session, "acquire_connection", None)
                    if checkout is not None:
                        await checkout()
                    stage, started = "binding.database.query", monotonic()
                    result = await session.execute(
                        "SELECT p.profile_id, p.adapter_type, p.current_broker_account_id, p.revision, "
                        "a.id AS account_id, a.deleted_at AS account_deleted_at "
                        "FROM broker_adapter_profiles p LEFT JOIN broker_accounts a "
                        "ON a.id = p.current_broker_account_id AND a.profile_id = p.id "
                        "WHERE p.profile_id = ? AND p.deleted_at IS NULL",
                        (selected,),
                    )
                    row = result.mappings().first()
                    stage, started = "binding.database.release", monotonic()
                if not row:
                    raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "PROFILE_NOT_FOUND")
                if not row.get("current_broker_account_id"):
                    raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "ACCOUNT_UNBOUND")
                if not row.get("account_id"):
                    raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "ACCOUNT_NOT_FOUND")
                if row.get("account_deleted_at") is not None:
                    raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "ACCOUNT_DELETED")
                revision = row.get("revision")
                if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
                    raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "PROFILE_REVISION_INVALID")
                values = [row.get(k) for k in ("profile_id", "adapter_type", "current_broker_account_id")]
                if any(not isinstance(v, str) or not v or v != v.strip() for v in values):
                    raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE")
                stage, started = "binding.selection.recheck", monotonic()
                if values[0] != selected or selected != await selection_provider():
                    raise PerformanceScopeError("ACCOUNT_SCOPE_CHANGED", "ACTIVE_PROFILE_CHANGED")
                return BindingVersion(*values, revision)
        except PerformanceScopeError:
            raise
        except Exception as error:
            log_account_scope_failure(LOGGER, error, stage=stage, elapsed_ms=round((monotonic() - started) * 1000))
            reason = "PROVIDER_TIMEOUT" if isinstance(error, (TimeoutError, PoolTimeoutError)) else "DATABASE_UNAVAILABLE"
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", reason) from None

    async def read():
        nonlocal inflight
        if inflight is None or inflight.done():
            inflight = asyncio.create_task(read_binding())
            # A request can disconnect before its shared check completes.
            inflight.add_done_callback(observe_result)
        # The SQL session may still be cleaning up after the read deadline.
        # Bound each caller while keeping that cleanup as the only in-flight check.
        try:
            async with asyncio.timeout(MANIFEST_TIMEOUT_SECONDS + BINDING_TIMEOUT_CLEANUP_GRACE_SECONDS):
                return await asyncio.shield(inflight)
        except TimeoutError:
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "PROVIDER_TIMEOUT") from None

    def observe_result(task):
        if not task.cancelled():
            task.exception()

    return read


class DailyMetricsCache:
    def __init__(self, repository, binding_provider, *, clock=None):
        self.repository = repository
        self.binding_provider = binding_provider
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._snapshot = None
        self._error = None
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._pending = set()
        self._generation = 0
        self._known_ids = set()
        self._ownership_refresh_revision = None

    def notify(self, identifiers):
        """Coalesce committed order events without blocking the execution callback."""
        self._pending.update(identifiers)
        self._known_ids.update(identifiers)
        self._generation += 1
        self._wake.set()

    def recover_missing_ownership(self, ledger, *, symbol, instrument, quantity):
        """Give a missed fill notification one chance to catch up for this ledger."""
        snapshot = self._snapshot
        if snapshot is None or snapshot[5] is not ledger:
            return
        revision = (snapshot[0], ledger.revision)
        if self._ownership_refresh_revision != revision:
            self._ownership_refresh_revision = revision
            LOGGER.warning(
                "Strategy position flat boundary missing; refreshing committed fills",
                extra={"event": "strategy_position.flat_boundary_missing", "symbol": symbol,
                       "instrument": instrument, "broker_quantity": str(quantity), "ledger_revision": ledger.revision},
            )
            self._wake.set()

    async def _binding(self):
        try:
            return await self.binding_provider()
        except PerformanceScopeError:
            raise
        except TimeoutError as error:
            log_account_scope_failure(LOGGER, error, stage='binding.read')
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "PROVIDER_TIMEOUT") from None
        except Exception as error:
            log_account_scope_failure(LOGGER, error, stage='binding.read')
            raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "DATABASE_UNAVAILABLE") from None

    async def refresh(self):
        """Called only by committed order events and service lifecycle events."""
        async with self._lock:
            try:
                start, end = day_bounds(self.clock())
                provider = self.repository.performance_account_scope_provider
                async def read_scope():
                    try:
                        return await asyncio.wait_for(provider(), timeout=MANIFEST_TIMEOUT_SECONDS)
                    except PerformanceScopeError:
                        raise
                    except TimeoutError:
                        raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE", "PROVIDER_TIMEOUT") from None
                    except Exception:
                        raise PerformanceScopeError("ACCOUNT_SCOPE_UNAVAILABLE") from None

                scope = await read_scope()
                binding = BindingVersion.from_scope(scope)
                service = PerformanceService(self.repository)
                manifest_before = await service._reporting_manifest()
                ledger = await service.ledger(
                    adapter_id=scope.adapter_id, account=scope.account,
                )
                manifest_after = await service._reporting_manifest()
                reporting = copy(ledger)
                if (manifest_before is not None and manifest_before == manifest_after
                        and manifest_before["environment"] == "PAPER"
                        and manifest_before["profile_id"] == scope.adapter_id
                        and manifest_before["adapter_id"] == scope.adapter_id
                        and all(str(row.get("adapter_id") or "") == scope.adapter_id
                                for row in getattr(ledger, "_source_rows", []))):
                    reporting.reporting_policy = "paper_matched_only"
                ledger = CachedPerformanceLedger(ledger)
                reporting = CachedPerformanceLedger(reporting)
                # Preserve the original double-read, cryptographically verified identity contract.
                if scope != await read_scope() or binding != await self._binding():
                    raise PerformanceScopeError("ACCOUNT_SCOPE_CHANGED", "LEDGER_SCOPE_CHANGED")
                owners = {str(item.get("owner") or "") for item in [*ledger.events, *ledger.issues]}
                identifiers = {int(owner.split(":", 1)[1]) for owner in owners
                               if owner.startswith("spec-deployment:") and owner.split(":", 1)[1].isdigit()}

                def project(identifier):
                    result = ledger.snapshot(start=start, end=end, owners={f"spec-deployment:{identifier}"})
                    metrics = result["metrics"]
                    pnl = metrics["netRealizedPnl"]
                    return {"daily_pnl": float(pnl) if pnl is not None else None,
                            "daily_trades": metrics["tradeCount"],
                            "ledger_revision": result["ledgerRevision"],
                            "calculation_version": result["calculationVersion"], "quality": result["quality"]}

                items = {identifier: project(identifier) for identifier in identifiers if identifier > 0}
                self._known_ids.update(items)
                # A verified complete ledger proves absence; a cold/failed cache never supplies this zero.
                empty = project(0)
                if day_bounds(self.clock()) != (start, end):
                    raise PerformanceScopeError("DAILY_METRICS_NOT_READY")
                self._snapshot = (binding, start, end, items, empty, ledger, reporting)
                self._error = None
            except BaseException as exc:
                self._snapshot = None
                self._error = exc if isinstance(exc, PerformanceScopeError) else None
                raise

    async def read(self, identifiers, *, start_at, end_at):
        identifiers = sorted({int(value) for value in identifiers if int(value) > 0})
        if not identifiers:
            return []
        snapshot = await self._read_snapshot(start_at=start_at, end_at=end_at)
        result = [{"deployment_id": identifier, **deepcopy(snapshot[3].get(identifier, snapshot[4]))}
                  for identifier in identifiers]
        if snapshot is not self._snapshot or snapshot[1:3] != day_bounds(self.clock()):
            raise PerformanceScopeError("ACCOUNT_SCOPE_CHANGED")
        return result

    async def read_ledger(self, scope, *, matched_reporting=False):
        """Reuse the event-built replay; requests may only verify identity metadata."""
        start, end = day_bounds(self.clock())
        snapshot = await self._read_snapshot(start_at=start, end_at=end)
        ledger = snapshot[6 if matched_reporting else 5]
        if (snapshot[0] != BindingVersion.from_scope(scope)
                or ledger.account_scope != {"adapterId": scope.adapter_id, "accountId": scope.account}):
            raise PerformanceScopeError("ACCOUNT_SCOPE_CHANGED", "LEDGER_SCOPE_CHANGED")
        return ledger

    async def _read_snapshot(self, *, start_at, end_at):
        snapshot = self._snapshot
        if snapshot is None:
            if self._error is not None:
                raise self._error
            raise PerformanceScopeError("DAILY_METRICS_NOT_READY")
        if (snapshot[1:3] != (start_at, end_at)
                or snapshot[1:3] != day_bounds(self.clock())):
            raise PerformanceScopeError("DAILY_METRICS_NOT_READY")
        before = await self._read_snapshot_binding(snapshot)
        snapshot = self._snapshot
        if snapshot is None or snapshot[0] != before or snapshot[1:3] != (start_at, end_at):
            raise PerformanceScopeError("DAILY_METRICS_NOT_READY")
        after = await self._read_snapshot_binding(snapshot)
        current = self._snapshot
        # An event refresh can publish a newer immutable replay while metadata
        # is being verified. That is not an account switch. Use the newest
        # snapshot only when its binding, day and actual account still agree.
        if (before != after or current is None or current[0] != before
                or current[1:3] != snapshot[1:3]
                or current[1:3] != day_bounds(self.clock())):
            raise PerformanceScopeError("ACCOUNT_SCOPE_CHANGED")
        if current is not snapshot:
            account_scope = getattr(snapshot[5], "account_scope", None)
            if not account_scope or getattr(current[5], "account_scope", None) != account_scope:
                raise PerformanceScopeError("ACCOUNT_SCOPE_CHANGED")
        return current

    async def _read_snapshot_binding(self, snapshot):
        try:
            return await self._binding()
        except PerformanceScopeError as error:
            if self._snapshot is snapshot:
                # Let the worker recover once instead of turning every reader
                # into another checkout while the binding is unavailable.
                self._snapshot = None
                self._error = error
                self._wake.set()
            raise

    async def run(self, pubsub=None, *, binding_channel="broker_runner.account_binding.changed", publish=None,
                  order_channels=(), metadata_interval=30.0, changes=None):
        """Warm once per process, after binding events, and at NY midnight; no GET work."""
        wake = self._wake

        async def listen(channels, *, invalidate):
            while True:
                listener = None
                try:
                    listener = await pubsub.listen(channels)
                    # Reconnect may have missed a binding event. Refresh before reusing a snapshot.
                    self._snapshot = None
                    wake.set()
                    async for _ in listener:
                        if invalidate:
                            self._snapshot = None
                            self._error = None
                        # Ordinary order events keep the last verified snapshot readable
                        # while the worker updates it, just like local notify() calls.
                        self.notify(set())
                except Exception:
                    self._snapshot = None
                    wake.set()
                    LOGGER.exception("SPEC daily snapshot binding subscription unavailable")
                    await asyncio.sleep(1)
                finally:
                    if listener is not None:
                        await listener.aclose()

        listener_tasks = []
        if pubsub is not None:
            listener_tasks.append(asyncio.create_task(listen(
                ["broker.adapter.changed", binding_channel], invalidate=True,
            )))
            if order_channels:
                listener_tasks.append(asyncio.create_task(listen(order_channels, invalidate=False)))
        change_task = None
        if changes is not None:
            from ati_shared_sdk.common.change_workers import run_change_worker
            async def changed(_subjects):
                self.notify(set())
            change_task = asyncio.create_task(run_change_worker(
                changes, changed, topics={"runner.profiles.changed", "orders.cash.record", "orders.cash.native"},
                logger=LOGGER,
            ))
        needs_refresh = True
        try:
            while True:
                wake.clear()
                cycle_day = day_bounds(self.clock())
                try:
                    if needs_refresh:
                        await self.refresh()
                        self._pending.update(self._known_ids)
                    if publish is not None and self._snapshot is not None and self._pending:
                        identifiers, generation = set(self._pending), self._generation
                        # Keep retries, removed owners and zero corrections until publication succeeds.
                        await publish(identifiers)
                        if generation == self._generation:
                            self._pending.difference_update(identifiers)
                except PerformanceScopeError as exc:
                    reason = exc.detail.get('reason')
                    if (exc is self._error and str(exc) == 'ACCOUNT_SCOPE_UNAVAILABLE'
                            and reason in {'UPSTREAM_UNAVAILABLE', 'PROVIDER_TIMEOUT', 'SERVICE_UNAVAILABLE'}):
                        LOGGER.warning('SPEC daily snapshot awaits account scope: %s', reason)
                    else:
                        LOGGER.exception('SPEC daily snapshot refresh unavailable')
                except Exception:
                    LOGGER.exception("SPEC daily snapshot refresh unavailable")
                # Only cheap binding metadata is checked on a deadline: pub/sub can lose
                # a rebind during transport reconnection. Never poll/replay executions.
                now = self.clock()
                current_day = day_bounds(now)
                if current_day != cycle_day:
                    # A refresh or publication can cross midnight before the
                    # worker starts waiting for the next boundary.
                    needs_refresh = True
                    continue
                timeout = min(metadata_interval, max(0.01, (current_day[1] - now).total_seconds()))
                try:
                    await asyncio.wait_for(wake.wait(), timeout=timeout)
                    needs_refresh = True
                except TimeoutError:
                    try:
                        needs_refresh = (self._snapshot is None
                                         or self._snapshot[1:3] != day_bounds(self.clock())
                                         or self._snapshot[0] != await self._binding()
                                         or wake.is_set())
                    except PerformanceScopeError as exc:
                        self._snapshot = None
                        self._error = exc
                        needs_refresh = True
        finally:
            for task in listener_tasks:
                task.cancel()
            await asyncio.gather(*listener_tasks, return_exceptions=True)
            if change_task is not None:
                change_task.cancel()
                await asyncio.gather(change_task, return_exceptions=True)
