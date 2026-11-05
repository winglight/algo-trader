"""Order identifiers and orphan deadlines driven by committed record changes."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from ati_shared_sdk.common.change_workers import run_change_worker
from .models import OrderStatus

LOGGER = logging.getLogger(__name__)


class OrderLifecycleEvents:
    def __init__(self, service):
        self.service = service
        self.changed, self.any_record = asyncio.Event(), asyncio.Event()
        self.waiters, self.timers, self.fired = {}, {}, {}

    def notify(self, order_id=None):
        if order_id is None:
            self.fired.clear()
        else:
            self.fired.pop(order_id,None)
        event, self.any_record = self.any_record, asyncio.Event()
        event.set()
        for key in list(self.waiters):
            if order_id is None or key == order_id:
                self.waiters.pop(key).set()
        self.changed.set()

    def waiting(self, order_id):
        return self.waiters.setdefault(order_id,asyncio.Event())

    async def source(self, subjects=None):
        if subjects is None:
            self.notify()
        else:
            for subject in subjects:
                try:
                    self.notify(int(subject))
                except (TypeError, ValueError):
                    self.notify()

    async def process(self):
        now, wanted, candidates = datetime.now(timezone.utc), set(), set()
        for order in await self.service._repository.list_open_orders():
            if order.id is None or order.adapter_order_id or (order.filled_quantity or 0) > 0:
                continue
            if order.id in self.service._inflight_submission_ids:
                continue
            # An unacknowledged future may still exist at the broker. Age
            # alone cannot release its ledger reservation after a restart.
            if str(order.sec_type or "").upper() == "FUT":
                continue
            # Main's durable close admission retains unknown outcomes until
            # native reconciliation. The event-driven orphan monitor must
            # preserve the same protection without restoring its polling loop.
            is_exit = getattr(self.service, '_order_is_exit_submission', None)
            if getattr(order, 'reduce_only', False) or callable(is_exit) and is_exit(order):
                continue
            if order.status not in {OrderStatus.SUBMITTED,OrderStatus.PENDING_SUBMIT} or order.created_at is None:
                continue
            candidates.add(order.id)
            created = order.created_at.replace(tzinfo=timezone.utc) if order.created_at.tzinfo is None else order.created_at
            at = created+timedelta(seconds=self.service._zombie_age_threshold)
            token = (created, order.updated_at, order.status)
            if self.fired.get(order.id) == token:
                continue
            if at <= now:
                # The repository repeats the financial predicates atomically,
                # so a native identifier/fill racing this read wins.
                self.fired[order.id] = token
                try:
                    updated = await self.service._repository.deactivate_unidentified(order.id,
                        cutoff=now-timedelta(seconds=self.service._zombie_age_threshold))
                    if updated is not None and updated.status == OrderStatus.INACTIVE:
                        self.service._clear_fill_markers(order.id)
                except Exception:
                    LOGGER.exception('Unidentified order awaits another actual source | order_id=%s',order.id)
                continue
            wanted.add(order.id)
            previous = self.timers.get(order.id)
            if previous is not None and previous[0] == at:
                continue
            if previous is not None:
                previous[1].cancel()
            def reached(order_id=order.id):
                self.timers.pop(order_id,None)
                self.changed.set()
            self.timers[order.id] = (at,asyncio.get_running_loop().call_later((at-now).total_seconds()+.001,reached))
        for order_id, (_,timer) in list(self.timers.items()):
            if order_id not in wanted:
                timer.cancel()
                self.timers.pop(order_id,None)
        for order_id in set(self.fired)-candidates:
            self.fired.pop(order_id,None)

    async def run(self):
        source_task = None
        if self.service._change_signals is not None:
            source_task = asyncio.create_task(run_change_worker(self.service._change_signals,self.source,
                topics={'orders.cash.record','orders.cash.command','orders.cash.native'},logger=LOGGER,
                registry_services={'broker-runner'}))
        self.changed.set()
        try:
            while True:
                await self.changed.wait()
                self.changed.clear()
                try:
                    await self.process()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception('Order lifecycle awaits another actual source')
        finally:
            if source_task is not None:
                source_task.cancel()
                await asyncio.gather(source_task,return_exceptions=True)
            for _,timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
