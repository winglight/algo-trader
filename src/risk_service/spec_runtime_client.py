"""Strategy runtime reads through the shared service discovery resolver."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping

import httpx

from .spec_runtime import build_spec_runtime_record


_MARKET_SNAPSHOT_MAX_AGE_SECONDS = 5.0


class SpecEndpointMissing(RuntimeError):
    """No SPEC instance has been discovered yet."""


class SpecRuntimeClient:
    def __init__(self, resolver, registry, *, client_factory=httpx.AsyncClient, failure_retry_seconds=2.0, clock=time.monotonic,
                 isolate_invalid_deployments=False):
        self.resolver = resolver
        self.registry = registry
        self.client_factory = client_factory
        self.isolate_invalid_deployments = isolate_invalid_deployments
        self.unavailable_deployments = {}
        self._clock = clock
        self._failure_retry_seconds = max(0.0, float(failure_retry_seconds))
        self._failed_until = {}
        self._loads = {}
        self._market_snapshots = {}
        self._generation = 0
        self._reloads_inflight = 0

    async def _request(self, method, path, *, fresh_discovery=False, **kwargs):
        # A draining peer can still acknowledge POST. Resolve the committed
        # destination before sending a reload, even with a positive cache.
        config = await self.resolver.resolve(force=True) if fresh_discovery else await self.resolver.resolve()
        base_url = config.base_url
        if not base_url:
            raise SpecEndpointMissing('Strategy SPEC service endpoint is unavailable')
        async with self.client_factory(timeout=5.0) as client:
            try:
                response = await client.request(method, base_url.rstrip('/') + path, **kwargs)
            except httpx.ConnectError:
                # A registration may have changed while this process retained
                # its previous endpoint. Retry only a newly resolved address,
                # never an arbitrary container hostname or a cached snapshot.
                refreshed = (await self.resolver.resolve(force=True)).base_url
                if not refreshed or refreshed.rstrip('/') == base_url.rstrip('/'):
                    raise
                response = await client.request(method, refreshed.rstrip('/') + path, **kwargs)
            else:
                if fresh_discovery and response.status_code in {502, 503}:
                    # A committed registration may replace a draining peer that
                    # still answers requests. Retry only at the newly advertised URL.
                    refreshed = (await self.resolver.resolve(force=True)).base_url
                    if refreshed and refreshed.rstrip('/') != base_url.rstrip('/'):
                        response = await client.request(method, refreshed.rstrip('/') + path, **kwargs)
        response.raise_for_status()
        return response

    async def load(self, symbol: str, *, reuse_recent: bool = False) -> bool:
        symbol = symbol.upper()
        if self._reloads_inflight:
            raise RuntimeError('Strategy SPEC snapshot unavailable; dependency reload in progress')
        if self._clock() < self._failed_until.get(symbol, 0):
            raise RuntimeError('Strategy SPEC snapshot unavailable; retry cooldown active')
        key = (self._generation, symbol)
        task = self._loads.get(key)
        recent = self._market_snapshots.get(symbol)
        if reuse_recent and recent is not None:
            age = self._clock() - recent[0]
            if age < _MARKET_SNAPSHOT_MAX_AGE_SECONDS:
                if task is None and age >= _MARKET_SNAPSHOT_MAX_AGE_SECONDS / 2:
                    self._start_load(key)
                return recent[1]
        if task is None:
            self._market_snapshots.pop(symbol, None)
            task = self._start_load(key)
        # One cancelled consumer must not cancel another risk evaluation's read.
        return await asyncio.shield(task)

    def _start_load(self, key):
        generation, symbol = key
        task = asyncio.create_task(self._load_snapshot(symbol, generation))
        self._loads[key] = task

        def finished(done):
            if self._loads.get(key) is done:
                self._loads.pop(key, None)
            if not done.cancelled():
                done.exception()  # Background refresh and cancelled waiters still observe failures.

        task.add_done_callback(finished)
        return task

    async def _load_snapshot(self, symbol: str, generation: int) -> bool:
        try:
            loaded = await self._load_snapshot_value(symbol, generation)
            self._market_snapshots[symbol] = (self._clock(), loaded)
            return loaded
        except Exception as error:
            if (generation == self._generation
                    and self._loads.get((generation, symbol)) is asyncio.current_task()):
                self._market_snapshots.pop(symbol, None)
                if (isinstance(error, httpx.TransportError)
                        or isinstance(error, httpx.HTTPStatusError)
                        and (error.response.status_code == 429 or error.response.status_code >= 500)):
                    self._failed_until[symbol] = self._clock() + self._failure_retry_seconds
            raise

    async def _load_snapshot_value(self, symbol: str, generation: int) -> bool:
        params = {'symbol': symbol}
        if self.isolate_invalid_deployments:
            params['isolate_invalid_deployments'] = 'true'
        response = await self._request('GET', '/internal/runtime/risk-ee-spec', params=params)
        payload = response.json()
        values = payload.get('records') if isinstance(payload, Mapping) else None
        if not isinstance(values, list) or any(not isinstance(item, Mapping) for item in values):
            raise ValueError('Strategy SPEC Risk/EE snapshot contains invalid records')
        records = [build_spec_runtime_record(item) for item in values]
        unavailable = payload.get('unavailableDeployments', [])
        if (not isinstance(unavailable, list)
                or any(not isinstance(item, Mapping) or type(item.get('deploymentId')) is not int
                       or item['deploymentId'] <= 0 or item.get('code') != 'risk_ee_spec_invalid'
                       for item in unavailable)
                or (unavailable and (not self.isolate_invalid_deployments or not records))):
            raise ValueError('Strategy SPEC Risk/EE snapshot contains invalid deployment diagnostics')
        failed_ids = {item['deploymentId'] for item in unavailable}
        if any(item.metadata.get('deploymentId') in failed_ids for item in records):
            raise ValueError('Strategy SPEC Risk/EE snapshot contains conflicting owners')
        if (generation != self._generation
                or self._loads.get((generation, symbol)) is not asyncio.current_task()):
            raise RuntimeError('Strategy SPEC snapshot invalidated during read')
        self.registry.replace_for_symbol(symbol, records)
        self.unavailable_deployments[symbol.upper()] = tuple(dict(item) for item in unavailable)
        self._failed_until.pop(symbol, None)
        return bool(records)

    def invalidate_market_snapshot(self, symbol: str) -> None:
        symbol = symbol.upper()
        self._market_snapshots.pop(symbol, None)
        self._loads.pop((self._generation, symbol), None)

    async def replay_if_ready(self, *, fresh_discovery=False) -> bool:
        """Registration precedes HTTP bind. Probe once per source event, never on a timer."""
        # Fence old reads before awaiting discovery, including rejected probes.
        self._generation += 1
        self._market_snapshots.clear()
        try:
            # Unlike /readyz this does not publish another service.ready event.
            response = await self._request("GET", "/service-info", fresh_discovery=fresh_discovery)
        except (SpecEndpointMissing, httpx.ConnectError, httpx.ConnectTimeout):
            return False
        if response.json().get("service") != "strategy-spec-service":
            raise ValueError("Unexpected service at the Strategy SPEC endpoint")
        await self.reload()
        return True

    async def reload(self, *, fresh_discovery: bool = False) -> None:
        # An older in-flight read may not overwrite registrations after reload.
        self._generation += 1
        self._market_snapshots.clear()
        self._reloads_inflight += 1
        try:
            await self._request('POST', '/internal/runtime/risk-spec/reload',
                                fresh_discovery=fresh_discovery)
            self._failed_until.clear()
        finally:
            self._generation += 1
            self._reloads_inflight -= 1
