"""Strategy runtime reads through the shared service discovery resolver."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping

import httpx

from .spec_runtime import build_spec_runtime_record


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
        self._generation = 0
        self._reloads_inflight = 0

    async def _request(self, method, path, **kwargs):
        config = await self.resolver.resolve()
        base_url = config.base_url
        if not base_url:
            raise RuntimeError('Strategy SPEC service endpoint is unavailable')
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
        response.raise_for_status()
        return response

    async def load(self, symbol: str) -> bool:
        # Coalesce only concurrent authoritative reads, never cache success or
        # return the retained registry after failure. A short failed-read cooldown
        # is request-driven; no background polling or trade-state change occurs.
        if self._reloads_inflight:
            raise RuntimeError('Strategy SPEC snapshot unavailable; dependency reload in progress')
        key = (self._generation, symbol)
        task = self._loads.get(key)
        if task is None:
            if self._clock() < self._failed_until.get(symbol, 0):
                raise RuntimeError('Strategy SPEC snapshot unavailable; retry cooldown active')
            task = asyncio.create_task(self._load_snapshot(symbol, self._generation))
            self._loads[key] = task
            def finished(done):
                if self._loads.get(key) is done:
                    self._loads.pop(key, None)
                if not done.cancelled():
                    done.exception()  # Observe failure even if every waiter cancelled.
            task.add_done_callback(finished)
        # One cancelled consumer must not cancel another risk evaluation's read.
        return await asyncio.shield(task)

    async def _load_snapshot(self, symbol: str, generation: int) -> bool:
        try:
            return await self._load_snapshot_value(symbol, generation)
        except (httpx.TransportError, httpx.HTTPStatusError) as error:
            retryable = not isinstance(error, httpx.HTTPStatusError) or error.response.status_code == 429 or error.response.status_code >= 500
            if retryable and generation == self._generation:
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
        if generation != self._generation:
            raise RuntimeError('Strategy SPEC snapshot invalidated by dependency reload')
        self.registry.replace_for_symbol(symbol, records)
        self.unavailable_deployments[symbol.upper()] = tuple(dict(item) for item in unavailable)
        self._failed_until.pop(symbol, None)
        return bool(records)

    async def reload(self) -> None:
        # An older in-flight read may not overwrite registrations after reload.
        self._generation += 1
        self._reloads_inflight += 1
        try:
            await self._request('POST', '/internal/runtime/risk-spec/reload')
            self._failed_until.clear()
        finally:
            self._generation += 1
            self._reloads_inflight -= 1
