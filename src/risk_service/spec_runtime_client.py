"""Strategy runtime reads through the shared service discovery resolver."""
from __future__ import annotations

from collections.abc import Mapping
import httpx

from .spec_runtime import build_spec_runtime_record


class SpecRuntimeClient:
    def __init__(self, resolver, registry, *, client_factory=httpx.AsyncClient):
        self.resolver = resolver
        self.registry = registry
        self.client_factory = client_factory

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
        response = await self._request('GET', '/internal/runtime/risk-ee-spec', params={'symbol': symbol})
        payload = response.json()
        values = payload.get('records') if isinstance(payload, Mapping) else None
        if not isinstance(values, list) or any(not isinstance(item, Mapping) for item in values):
            raise ValueError('Strategy SPEC Risk/EE snapshot contains invalid records')
        records = [build_spec_runtime_record(item) for item in values]
        self.registry.replace_for_symbol(symbol, records)
        return bool(records)

    async def reload(self) -> None:
        await self._request('POST', '/internal/runtime/risk-spec/reload')
