"""Collect inactive funds on startup and committed profile changes."""
import asyncio
import logging
from ati_shared_sdk.common.change_workers import run_change_worker

LOGGER = logging.getLogger(__name__)


class ProfileChanges:
    """In-process notification transport for a Runner without Redis."""
    def __init__(self):
        self.changed, self.pending = asyncio.Event(), set()

    def notify(self, topic, subject='*'):
        self.pending.add((topic, subject))
        self.changed.set()

    async def open(self):
        return self

    async def wait(self):
        await self.changed.wait()
        hints = list(self.pending)
        self.pending.clear()
        self.changed.clear()
        return hints


class InactiveProfileFundCollector:
    def __init__(self, service, *, active_profile_id, signals=None):
        self._service, self._active_profile_id = service, active_profile_id
        self.signals = signals or ProfileChanges()
        service.profile_changes = self.signals
        self._stop = asyncio.Event()

    async def collect(self, keys=None):
        profiles = (await self._service.repository.list_profiles() if keys is None else
            [await self._service.repository.get_profile(key) for key in sorted(keys)])
        for profile in profiles:
            if self._stop.is_set():
                return
            if profile is None or profile.profile_id == self._active_profile_id:
                continue
            try:
                await self._service.collect_profile_funds(profile)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.warning('Inactive funding source awaits a profile change or explicit refresh: %s (%s)',
                    profile.profile_id, getattr(exc, 'code', type(exc).__name__))

    async def run(self):
        worker = asyncio.create_task(run_change_worker(self.signals, self.collect,
            topics={'runner.profiles.changed'}, logger=LOGGER))
        stopped = asyncio.create_task(self._stop.wait())
        try:
            done, _ = await asyncio.wait({worker, stopped}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            worker.cancel()
            stopped.cancel()
            await asyncio.gather(worker, stopped, return_exceptions=True)

    def stop(self) -> None:
        self._stop.set()
