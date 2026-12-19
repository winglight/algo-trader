"""Gateway status snapshots from actual dependency transitions and user refresh."""
import logging

from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.change_signals import ChangeSignals

LOGGER = logging.getLogger(__name__)


class _StatusSignals:
    """Preserve the Orders hint before wildcard/resync coalescing."""

    def __init__(self, signals, orders_ready):
        self.signals = signals
        self.orders_ready = orders_ready

    async def open(self):
        cursor = await self.signals.open()
        orders_ready = self.orders_ready

        class Cursor:
            async def wait(self):
                hints = await cursor.wait()
                if ("service.ready", "orders") in hints:
                    await orders_ready()
                return hints
        return Cursor()


async def run_service_status_events(redis_manager, refresh, *, registry_key="services:registry",
                                    signals=None, orders_ready=None):
    if signals is None and redis_manager is not None:
        signals = ChangeSignals(redis_manager, listen_keys=(f"{registry_key}:changes",))
    async def capture(_subjects=None):
        await refresh()
    if signals is not None:
        if orders_ready is not None:
            signals = _StatusSignals(signals, orders_ready)
        await run_change_worker(signals, capture, topics={'service.registry', 'service.ready',
            'runner.connection', 'runner.options.context', 'market.subscription.lost'}, logger=LOGGER)
    else:
        await capture()
