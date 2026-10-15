"""Replay ephemeral SPEC registrations only from actual dependency sources."""
import asyncio
import logging

from ati_shared_sdk.common.change_workers import run_change_worker

LOGGER = logging.getLogger(__name__)


async def run_spec_replay(signals, replay):
    if signals is not None:
        await run_change_worker(signals,replay,topics=set(),logger=LOGGER,
            registry_services={'strategy-spec','strategy-spec-service'})
    else:
        try:
            await replay(None)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception('SPEC replay awaits dependency recovery')
