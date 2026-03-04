"""Async client for the Simulation service."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Mapping

import httpx

__all__ = ["SimulationClient", "SimulationClientError", "SimulationClientUnavailable"]

LOGGER = logging.getLogger(__name__)


class SimulationClientError(RuntimeError):
    """Base exception raised for simulation client failures."""


class SimulationClientUnavailable(SimulationClientError):
    """Raised when the simulation service cannot be reached."""


class SimulationClient:
    """Minimal async HTTP client targeting the Simulation service API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout = 5.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        max_retries: int = 1,
        retry_backoff: float = 0.2,
    ) -> None:
        self._base_url = self._normalize_base_url(base_url) or ""
        self._timeout = httpx.Timeout(timeout) if isinstance(timeout, (int, float)) else timeout
        self._headers = dict(headers or {})
        self._transport = transport
        self._base_url_resolver = base_url_resolver
        self._resolver_endpoint = (
            getattr(base_url_resolver, "__self__", None) if base_url_resolver is not None else None
        )
        self._client: httpx.AsyncClient | None = None
        self._base_url_lock = asyncio.Lock()
        self._client_lock = asyncio.Lock()
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff = max(0.0, float(retry_backoff))

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver
        self._resolver_endpoint = (
            getattr(resolver, "__self__", None) if resolver is not None else None
        )

    async def aclose(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def estimate(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return await self._request("POST", "/sim/estimate", json=payload)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        attempt = 0
        json_payload = dict(json or {})
        while True:
            await self._maybe_refresh_base_url(force=False)
            client = await self._ensure_client()
            try:
                response = await client.request(method, path, json=json_payload)
            except httpx.RequestError as exc:
                LOGGER.warning("Simulation service request failed: %s", exc)
                if attempt >= self._max_retries:
                    raise SimulationClientUnavailable("Simulation service request failed") from exc
                attempt += 1
                await self.aclose()
                await self._maybe_refresh_base_url(force=True)
                if self._retry_backoff:
                    await asyncio.sleep(self._retry_backoff * attempt)
                continue
            break
        if response.status_code >= 400:
            detail = response.text.strip() or "Simulation service returned an error"
            raise SimulationClientError(f"{detail} (status={response.status_code})")
        data = response.json()
        if not isinstance(data, Mapping):
            raise SimulationClientError("Simulation service response is not a JSON object")
        return data

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str | None:
        if base_url is None:
            return None
        text = base_url.strip()
        return text.rstrip("/") if text else None

    async def _maybe_refresh_base_url(self, *, force: bool = False) -> None:
        resolver = self._base_url_resolver
        endpoint = self._resolver_endpoint
        if resolver is None and endpoint is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            endpoint = self._resolver_endpoint
            if resolver is None and endpoint is None:
                return
            resolved: str | None = None
            if endpoint is not None and hasattr(endpoint, "resolve"):
                refresh = getattr(endpoint, "refresh", None)
                if callable(refresh):
                    resolved = await refresh(force=force)
                else:
                    resolved = await endpoint.resolve()
            elif resolver is not None:
                resolved = await resolver()
            normalized = self._normalize_base_url(resolved)
            if normalized and normalized != self._base_url:
                self._base_url = normalized
                await self.aclose()

    async def _ensure_client(self) -> httpx.AsyncClient:
        async with self._client_lock:
            if self._client is None:
                self._client = httpx.AsyncClient(
                    base_url=self._base_url,
                    timeout=self._timeout,
                    headers=self._headers,
                    transport=self._transport,
                )
            return self._client
