"""Replay ephemeral SPEC registrations only from actual dependency sources."""

import asyncio
import logging
from types import SimpleNamespace

from ati_shared_sdk.common.change_signals import RESYNC_TOPIC
from ati_shared_sdk.common.change_workers import run_change_worker

LOGGER = logging.getLogger(__name__)
_REGISTRY_SERVICES = {"strategy-spec", "strategy-spec-service"}
_COMMITTED_REGISTRY = "risk.spec.committed_registry"


class _SpecReplaySignals:
    """Retain whether a full replay came from a committed SPEC registration."""

    def __init__(self, signals):
        self._signals = signals

    async def open(self):
        cursor = await self._signals.open()

        async def wait():
            hints = await cursor.wait()
            if any(topic == "service.registry" and subject in _REGISTRY_SERVICES for topic, subject in hints):
                # This causes one full SPEC replay, even if a stream resync
                # was delivered in the same batch.
                return [(_COMMITTED_REGISTRY, "strategy-spec")]
            return [hint for hint in hints if hint[0] == RESYNC_TOPIC]

        return SimpleNamespace(wait=wait)


async def run_spec_replay(signals, replay):
    if signals is not None:
        async def process(subjects):
            if subjects is None:
                await replay(None)
            else:
                await replay(None, fresh_discovery=True)

        await run_change_worker(_SpecReplaySignals(signals), process,
                                topics={_COMMITTED_REGISTRY}, logger=LOGGER)
    else:
        try:
            await replay(None)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("SPEC replay awaits dependency recovery")
