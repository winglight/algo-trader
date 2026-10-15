"""Acquire and replay broker evidence independently of HTTP readers."""

import asyncio
import logging
from datetime import timedelta, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerCapabilityError, BrokerConnectionError
from algo_trader_broker_sdk.options import ReconcileOptionsRequest
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.activity_backfill import ActivityBackfillRequest, ActivityInterpretRequest
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError

from .options_journal import _payload, _row
from .options_recovery import recovery_policy

LOGGER = logging.getLogger(__name__)
SCAN_PREFIX = "runner-auto:"


class RunnerOptionActivityWorker:
    def __init__(self, runtime, backfill, interpreter, dispatch_repository):
        self.runtime, self.backfill, self.interpreter = runtime, backfill, interpreter
        self.dispatch_repository = dispatch_repository
        self._recovered_target = None

    async def _activity_request(self, target):
        # Reuse the immutable scan and durable page cursor after a restart.
        # Initial/current reads overlap one day; a long outage is caught up in
        # bounded daily windows, without dropping the intervening interval.
        async with self.backfill.sessions() as session:
            await self.backfill.journal._lock(session, target)
            clock = await _row(session, "SELECT UTC_TIMESTAMP(6) AS now", {})
            now = clock["now"].replace(tzinfo=timezone.utc, microsecond=0)
            scan = await _row(session, """SELECT scan_key FROM broker_option_activity_scan
                WHERE account_key=:key AND scan_id LIKE :prefix
                ORDER BY created_at DESC, scan_id DESC LIMIT 1""",
                {"key": account_key(target), "prefix": SCAN_PREFIX + "%"})
            if scan is not None:
                scan = await self.backfill._scan(session, scan["scan_key"])
                query = _payload(scan["query_payload"])
                if not scan["pagination_exhausted"]:
                    return ActivityBackfillRequest(context=target, scan_id=scan["scan_id"],
                        range_start=query["range_start"], range_end=query["range_end"], page_budget=2)
                previous_end = utc_datetime(query["range_end"])
                if now < previous_end + timedelta(seconds=30):
                    return None
                start = previous_end - timedelta(days=1)
                end = min(now, previous_end + timedelta(days=1))
            else:
                start, end = now - timedelta(days=1), now
        return ActivityBackfillRequest(context=target, scan_id=SCAN_PREFIX + utc_string(end),
            range_start=utc_string(start), range_end=utc_string(end), page_budget=2)

    async def run_once(self):
        target = await self.runtime.current_target()
        if target is None:
            return None
        scope = self.runtime.scope(target)
        adapter, verified = await self.runtime.verified_account(scope)
        adapter.bind_option_account(verified)
        policy = recovery_policy(adapter, target)
        progress = {}
        try:
            if policy.mode == "ACTIVITY_PAGES":
                request = await self._activity_request(target)
                if request is not None:
                    progress["backfill"] = await self.backfill.collect(request, self.runtime)
            elif policy.mode == "CALLBACK_RECONCILIATION":
                if self._recovered_target != target:
                    async def resolve_order(reference):
                        return await self.dispatch_repository.native_request(scope, reference)
                    # Existing native recovery routes each downloaded callback
                    # into the captured durable sink; it never sends an order.
                    progress["reconciliation"] = await adapter.reconcile_options(
                        ReconcileOptionsRequest(**dataclass_to_payload(scope), since=None, cursor=None),
                        resolve_order=resolve_order)
                    await self.runtime.guard(scope)
                    # Recover once per connection. Live order/execution
                    # callbacks own subsequent changes; repeatedly downloading
                    # the same completed orders bloats the durable journal and
                    # competes with current account/entry reads.
                    self._recovered_target = target
        except Exception:
            # Failed acquisition must not strand saved evidence. Cancellation
            # propagates directly so shutdown does not start more broker reads.
            await self._replay(target, adapter, progress)
            raise
        await self._replay(target, adapter, progress)
        return progress

    async def _replay(self, target, adapter, progress):
        scope = self.runtime.scope(target)
        await self.runtime.guard(scope)
        if recovery_policy(adapter, target).mode == "ACTIVITY_PAGES":
            progress["interpretation"] = await self.interpreter.replay(
                ActivityInterpretRequest(context=target, limit=10), self.runtime)
        if self.runtime.normalizer is not None:
            progress["normalized"] = await self.runtime.normalizer.replay(adapter, target, limit=100)
        await self.runtime.guard(scope)

    async def run(self):
        while True:
            try:
                await self.run_once()
            except (OptionDomainError, BrokerCapabilityError, BrokerConnectionError) as exc:
                LOGGER.debug("Option activity acquisition waiting: %s", exc)
            except Exception:
                LOGGER.exception("Unable to acquire or replay option broker activities")
            await asyncio.sleep(5)
