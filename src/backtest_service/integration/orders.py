"""Utilities for routing strategy orders through different execution modes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ...strategy.orders_client import AsyncOrdersClient
from ...server.discovery import ServiceEndpointResolver

__all__ = ["OrdersClientResolver"]


EndpointResolver = Callable[[], Awaitable[str | None]]


@dataclass(slots=True)
class _OrdersClientState:
    mode: str | None
    base_url: str | None
    resolver: EndpointResolver | None


class OrdersClientResolver:
    """Coordinate base URL switching for the strategy orders client."""

    def __init__(
        self,
        client: AsyncOrdersClient | Any | None,
        *,
        live_endpoint: ServiceEndpointResolver | str | None = None,
        paper_endpoint: ServiceEndpointResolver | str | None = None,
    ) -> None:
        self._client = client
        self._modes: dict[str, EndpointResolver] = {}
        if live_endpoint is not None:
            self._modes["live"] = self._coerce_endpoint(live_endpoint)
        if paper_endpoint is not None:
            self._modes["paper"] = self._coerce_endpoint(paper_endpoint)
        self._current_mode: str | None = None
        self._initial_state = self._capture_state()
        self._state_lock = asyncio.Lock()

    @property
    def current_mode(self) -> str | None:
        """Return the active mode last applied to the client."""

        return self._current_mode

    async def apply(
        self,
        mode: str,
        *,
        base_url: str | None = None,
    ) -> _OrdersClientState:
        """Switch the downstream orders client to ``mode``.

        Returns the previous state so that callers may restore it once the
        temporary override is no longer required.
        """

        previous = self._capture_state()
        async with self._state_lock:
            if mode == "backtest":
                if not base_url:
                    raise ValueError("backtest mode requires an explicit base URL")
                resolver = self._constant_resolver(base_url)
                await self._update_client(resolver, base_url)
            else:
                resolver = self._modes.get(mode)
                if resolver is None:
                    raise ValueError(f"Unsupported orders mode: {mode}")
                await self._update_client(resolver)
            self._current_mode = mode
        return previous

    async def restore(self, state: _OrdersClientState | None) -> None:
        """Restore the client to ``state`` if provided."""

        if state is None:
            return
        async with self._state_lock:
            await self._update_client(state.resolver, state.base_url)
            self._current_mode = state.mode

    async def reset(self) -> None:
        """Reset the orders client to its initial configuration."""

        await self.restore(self._initial_state)

    def register_mode(
        self,
        mode: str,
        endpoint: ServiceEndpointResolver | str | EndpointResolver,
    ) -> None:
        """Register an additional mode mapping to ``endpoint``."""

        self._modes[mode] = self._coerce_endpoint(endpoint)

    def _capture_state(self) -> _OrdersClientState:
        client = self._client
        base_url = None
        resolver = None
        mode = self._current_mode
        if client is not None:
            if hasattr(client, "_base_url_resolver"):
                resolver = getattr(client, "_base_url_resolver", None)
            if hasattr(client, "base_url"):
                try:
                    base_url = getattr(client, "base_url")
                except Exception:  # pragma: no cover - defensive
                    base_url = None
            if base_url is None and hasattr(client, "_base_url"):
                base_url = getattr(client, "_base_url", None)
        return _OrdersClientState(mode=mode, base_url=base_url, resolver=resolver)

    async def _update_client(
        self,
        resolver: EndpointResolver | None,
        base_url: str | None = None,
    ) -> None:
        client = self._client
        if client is None:
            return
        if hasattr(client, "set_base_url_resolver"):
            client.set_base_url_resolver(resolver)
        if base_url is None and resolver is not None:
            try:
                base_url = await resolver()
            except Exception:  # pragma: no cover - resolver failures logged upstream
                base_url = None
        if base_url is not None:
            self._set_base_url(base_url)

    def _set_base_url(self, base_url: str) -> None:
        client = self._client
        if client is None:
            return
        if hasattr(client, "base_url"):
            try:
                setattr(client, "base_url", base_url)
            except Exception:  # pragma: no cover - fallback to private attribute
                pass
        if hasattr(client, "_base_url"):
            setattr(client, "_base_url", base_url)
        if hasattr(client, "_client"):
            try:
                inner = getattr(client, "_client")
                if inner is not None and hasattr(inner, "base_url"):
                    setattr(inner, "base_url", base_url)
            except Exception:  # pragma: no cover - httpx client may be None
                pass

    @staticmethod
    def _coerce_endpoint(
        endpoint: ServiceEndpointResolver | str | EndpointResolver,
    ) -> EndpointResolver:
        if isinstance(endpoint, ServiceEndpointResolver):
            return endpoint.resolve
        if isinstance(endpoint, str):
            return OrdersClientResolver._constant_resolver(endpoint)
        if callable(endpoint):
            return endpoint  # type: ignore[return-value]
        raise TypeError("Unsupported endpoint type")

    @staticmethod
    def _constant_resolver(base_url: str) -> EndpointResolver:
        normalized = base_url.rstrip("/")

        async def _resolver() -> str:
            return normalized

        return _resolver
