"""Recover outbound receipts/research only from committed sources."""
import asyncio
import logging
from datetime import datetime, timezone

from ati_shared_sdk.common.change_workers import run_change_worker


class LocalExchangeRuntime:
    def __init__(self, service, *, observed=None):
        self.service, self.observed = service, observed
        self.signals = service.repository.events.signals
        self.deadline, self.timer = None, None

    async def process(self, keys):
        if self.service.delivery is not None:
            try:
                await self.service.delivery.run_once(drain=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.getLogger(__name__).exception('Receipt replay awaits another committed source change')
        deadline = None
        if self.service.research is not None:
            deadline = await self.service.research.run_once(drain=True)
        if deadline != self.deadline:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            self.deadline = deadline
            if deadline is not None:
                def expired():
                    self.timer = None
                    self.signals.notify('options.exchange', '*')
                self.timer = asyncio.get_running_loop().call_later(
                    max(0, (deadline-datetime.now(timezone.utc)).total_seconds())+.01, expired)
        if self.observed is not None:
            self.observed('exchange', 'CYCLE_COMPLETED')

    async def run(self):
        try:
            await run_change_worker(self.signals, self.process, topics={'options.exchange', 'orders.options.facts'},
                registry_services={'options', 'orders'}, logger=logging.getLogger(__name__))
        finally:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
