"""Lease renewal at its deadline and state replay on committed notifications."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from inspect import signature

from ati_shared_sdk.common.event_consumers import transport_failure
from ati_shared_sdk.common.license_state import RUNTIME_STATE_CACHE_TTL_SECONDS, _parse_dt

LOGGER = logging.getLogger(__name__)
RENEWAL_RETRY_DELAYS = (30, 60, 120, 240)
RETRYABLE_CLOUD_STATUS = {'429', '500', '502', '503', '504'}


def transient_renewal_error(error):
    if isinstance(error, PermissionError):
        # Older SDK builds use PermissionError for every HTTP failure.
        prefix, _, remainder = str(error).partition(':')
        return prefix == 'cloud_request_failed' and remainder.partition(':')[0] in RETRYABLE_CLOUD_STATUS
    return isinstance(error, (ConnectionError, TimeoutError))


class LicenseMonitor:
    def __init__(self, manager, *, signals, redis_client, refresh, broadcast, enabled,
                 clock=lambda: datetime.now(timezone.utc), cache_ttl=RUNTIME_STATE_CACHE_TTL_SECONDS):
        self.manager, self.signals, self.redis = manager, signals, redis_client
        self.refresh, self.broadcast, self.clock = refresh, broadcast, clock
        # The Gateway and SDK are independently deployed. Older SDKs expose
        # the explicit configuration switch as a zero-argument predicate.
        self.enabled = enabled if signature(enabled).parameters else lambda _state: enabled()
        self.cache_ttl = cache_ttl
        self.state = {}
        self.handled = set()
        self.cache_at = None
        self.renewal_retry = None

    def lease_identity(self):
        lease = self.state.get('runtime_lease') or {}
        return self.state.get('environment_id'), lease.get('cloud_lease_id'), lease.get('expires_at')

    def deadlines(self):
        lease = self.state.get('runtime_lease') or {}
        identity = self.lease_identity()
        rows = []
        renewal_key = (identity, 'renew')
        renewal_times = []
        expires = _parse_dt(lease.get('expires_at'))
        if expires is not None and renewal_key not in self.handled:
            renewal_times.append(expires - timedelta(minutes=5))
        if self.renewal_retry is not None and self.renewal_retry[0] == identity:
            renewal_times.append(self.renewal_retry[1])
        if renewal_times:
            rows.append((min(renewal_times), 'renew', renewal_key))
        for kind, value in [('expiry', lease.get('expires_at')), ('hard', lease.get('offline_hard_deadline_at'))]:
            at = _parse_dt(value)
            key = (identity, kind)
            if at is not None and key not in self.handled:
                rows.append((at, kind, key))
        if self.cache_at is not None:
            rows.append((self.cache_at, 'cache', None))
        return rows

    async def cache(self):
        self.cache_at = None
        if self.redis is not None and self.state:
            # Retain original lease evidence; this keepalive only writes its cache.
            if await self.manager.cache_runtime_state(self.redis, state=self.state):
                hard = _parse_dt((self.state.get('runtime_lease') or {}).get('offline_hard_deadline_at'))
                if hard is not None and hard > self.clock():
                    self.cache_at = min(self.clock()+timedelta(seconds=self.cache_ttl*.9), hard)

    async def capture(self, *, initial=False):
        await asyncio.to_thread(self.manager.invalidate_state_cache)
        self.state = await asyncio.to_thread(self.manager.snapshot)
        if self.renewal_retry and self.renewal_retry[0] != self.lease_identity():
            self.renewal_retry = None
        if initial and self.enabled(self.state) and (self.state.get("cloud_authorization") or {}).get("enabled"):
            self.handled.update(key for at, kind, key in self.deadlines()
                                if kind == 'renew' and at <= self.clock())
            await self.renew()
        await self.cache()
        await self.broadcast()

    async def renew(self):
        identity = self.lease_identity()
        hard = _parse_dt((self.state.get('runtime_lease') or {}).get('offline_hard_deadline_at'))
        retry = self.renewal_retry
        attempts = retry[2] if retry is not None and retry[0] == identity else 0
        self.renewal_retry = None
        if not self.enabled(self.state) or (attempts and hard is not None and self.clock() >= hard):
            return False
        try:
            self.state = await asyncio.to_thread(self.refresh, self.manager)
            return True
        except Exception as error:
            # A Cloud rollout can outlast the initial backoff. Keep retrying at
            # the capped delay while the existing binding is in its grace window.
            if transient_renewal_error(error) and all(identity) and (
                hard is not None or attempts < len(RENEWAL_RETRY_DELAYS)
            ):
                delay = RENEWAL_RETRY_DELAYS[min(attempts, len(RENEWAL_RETRY_DELAYS) - 1)]
                next_attempt = self.clock() + timedelta(seconds=delay)
                if hard is None or next_attempt < hard:
                    self.renewal_retry = (identity, next_attempt, attempts + 1)
                    LOGGER.warning('Cloud lease renewal temporarily unavailable; retry %d scheduled', attempts + 1)
                    return False
            LOGGER.warning('Cloud lease renewal awaits a source change (%s)', type(error).__name__)
            return False

    async def due(self):
        for at, kind, key in sorted(self.deadlines(), key=lambda row: row[0]):
            if at > self.clock():
                continue
            if key is not None and key[0] != self.lease_identity():
                continue
            if key is not None:
                self.handled.add(key)
            if kind == 'cache':
                await self.cache()
            elif kind == 'renew':
                if await self.renew():
                    await self.cache()
                    await self.broadcast()
            else:
                await self.capture()

    async def run(self, stop):
        failures = 0
        while not stop.is_set():
            try:
                cursor = await self.signals.open() if self.signals is not None else None
                try:
                    await self.capture(initial=failures == 0)
                except Exception:
                    LOGGER.exception('License state unavailable; awaiting committed state change')
                failures = 0
                incoming = asyncio.create_task(cursor.wait()) if cursor is not None else None
                stopping = asyncio.create_task(stop.wait())
                try:
                    while not stop.is_set():
                        rows = self.deadlines()
                        delay = max(0, (min(row[0] for row in rows)-self.clock()).total_seconds()) if rows else None
                        done, _ = await asyncio.wait({task for task in (incoming, stopping) if task is not None},
                            timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                        if stopping in done:
                            return
                        if incoming in done:
                            hints = incoming.result()
                            incoming = asyncio.create_task(cursor.wait())
                            if any(topic in {'license.state', 'runtime.resync'} for topic, _ in hints):
                                try:
                                    await self.capture()
                                except Exception:
                                    LOGGER.exception('License state replay failed; awaiting new evidence')
                        await self.due()
                finally:
                    for task in (incoming, stopping):
                        if task is not None: task.cancel()
                    await asyncio.gather(*(t for t in (incoming, stopping) if t is not None), return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not transport_failure(exc):
                    LOGGER.exception('License source rejected; awaiting explicit restart')
                    return
                await asyncio.sleep(min(30, .5 * 2 ** min(failures, 6)))
                failures += 1
