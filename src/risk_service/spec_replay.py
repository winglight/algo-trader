"""Replay ephemeral SPEC registrations only from actual dependency sources."""

import asyncio
import logging
from types import SimpleNamespace

from ati_shared_sdk.common.change_signals import RESYNC_TOPIC
from ati_shared_sdk.common.change_workers import run_change_worker

LOGGER = logging.getLogger(__name__)
_REGISTRY_SERVICES = {"strategy-spec", "strategy-spec-service"}
_COMMITTED_REGISTRY = "risk.spec.committed_registry"
_RUNNER_CONNECTION = "runner.connection"


class _SpecReplaySignals:
    """Retain whether a full replay came from a committed SPEC registration."""

    def __init__(self, signals):
        self._signals = signals

    async def open(self):
        cursor = await self._signals.open()

        async def wait():
            hints = await cursor.wait()
            if any(topic in {"service.registry", "service.ready"} and subject in _REGISTRY_SERVICES
                   for topic, subject in hints):
                # Coalesce committed topology and usable-service evidence into
                # a single replay if a stream resync is also present.
                return [(_COMMITTED_REGISTRY, "strategy-spec")]
            if any(topic == RESYNC_TOPIC for topic, _ in hints):
                return [(RESYNC_TOPIC, "*")]
            if ("service.ready", "risk") in hints:
                # SPEC calls back into Risk during reload. Its listener may
                # not have been bound when the initial replay ran.
                return [("service.ready", "risk")]
            if any(topic == _RUNNER_CONNECTION for topic, _ in hints):
                return [(_RUNNER_CONNECTION, "broker-runner")]
            return []

        return SimpleNamespace(wait=wait)


async def run_spec_replay(signals, replay):
    if signals is not None:
        pending = False

        async def process(subjects):
            nonlocal pending
            if subjects in ({"broker-runner"}, {"risk"}) and not pending:
                return
            try:
                if subjects == {"strategy-spec"}:
                    accepted = await replay(None, fresh_discovery=True)
                else:
                    accepted = await replay(None)
            except Exception:
                # Registrations can call Runner to qualify calendar identities.
                # A reconnect can finish a failed replay while SPEC stays up.
                pending = True
                raise
            pending = accepted is False

        await run_change_worker(_SpecReplaySignals(signals), process,
                                topics={_COMMITTED_REGISTRY, _RUNNER_CONNECTION, "service.ready"}, logger=LOGGER)
    else:
        try:
            await replay(None)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("SPEC replay awaits dependency recovery")
