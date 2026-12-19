"""Gateway status snapshots from actual dependency transitions and user refresh."""
import logging

from ati_shared_sdk.common.change_workers import run_change_worker
from ati_shared_sdk.common.change_signals import ChangeSignals

LOGGER = logging.getLogger(__name__)


async def run_service_status_events(redis_manager, refresh, *, registry_key="services:registry", signals=None):
    if signals is None and redis_manager is not None:
        signals = ChangeSignals(redis_manager, listen_keys=(f"{registry_key}:changes",))
    async def capture(_subjects=None):
        await refresh()
    if signals is not None:
        await run_change_worker(signals, capture, topics={'service.registry', 'service.ready',
            'runner.connection', 'runner.options.context', 'market.subscription.lost'}, logger=LOGGER)
    else:
        await capture()
