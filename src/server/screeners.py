"""Typed, discovery-only client for the local Screeners service."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ScreenerDefinitionList",
    "ScreenerRuntimeSnapshot",
    "ScreenersServiceClient",
    "ScreenersServiceError",
    "ScreenersServiceResponseError",
    "ScreenersServiceUnavailable",
]


class ScreenerDefinitionList(BaseModel):
    """Definition collection used to build reconnect snapshots."""

    model_config = ConfigDict(extra="ignore")

    items: list[dict[str, Any]] = Field(default_factory=list)


class ScreenerRuntimeSnapshot(BaseModel):
    """Gateway-owned snapshot envelope for a single Screener runtime."""

    model_config = ConfigDict(extra="forbid")

    screenerId: str
    runtime: dict[str, Any]


class ScreenersServiceError(RuntimeError):
    """Base error for Screeners service calls."""


class ScreenersServiceUnavailable(ScreenersServiceError):
    """Raised when discovery or transport cannot reach Screeners."""


@dataclass(slots=True)
class ScreenersServiceResponseError(ScreenersServiceError):
    status_code: int
    content: bytes
    content_type: str | None = None


class ScreenersServiceClient:
    """Call Screeners through a service-discovery resolver, never a static URL."""

    def __init__(
        self,
        *,
        base_url_resolver: Callable[[], Awaitable[str | None]],
        timeout: float = 10.0,
        gateway_secret: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url_resolver = base_url_resolver
        self._timeout = timeout
        self._gateway_secret = (gateway_secret or "").strip() or None
        self._transport = transport

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        base_url = await self._base_url_resolver()
        if not base_url:
            raise ScreenersServiceUnavailable(
                "Screeners service endpoint is not registered"
            )
        forwarded_headers = dict(headers or {})
        if self._gateway_secret:
            forwarded_headers["X-Screeners-Gateway-Secret"] = self._gateway_secret
        try:
            async with httpx.AsyncClient(
                base_url=base_url.rstrip("/"),
                timeout=self._timeout,
                transport=self._transport,
            ) as client:
                return await client.request(
                    method,
                    path,
                    params=params,
                    content=content,
                    headers=forwarded_headers or None,
                )
        except httpx.RequestError as exc:
            raise ScreenersServiceUnavailable(
                "Screeners service request failed"
            ) from exc

    async def runtime_snapshots(self) -> list[ScreenerRuntimeSnapshot]:
        response = await self.request("GET", "/screeners/definitions")
        if response.status_code >= 400:
            raise ScreenersServiceResponseError(
                response.status_code,
                response.content,
                response.headers.get("content-type"),
            )
        try:
            definitions = ScreenerDefinitionList.model_validate(response.json())
        except ValueError as exc:
            raise ScreenersServiceUnavailable(
                "Screeners service returned invalid definition data"
            ) from exc

        snapshots: list[ScreenerRuntimeSnapshot] = []
        for definition in definitions.items:
            screener_id = str(definition.get("id") or "").strip()
            if not screener_id:
                continue
            runtime_response = await self.request(
                "GET", f"/screeners/definitions/{screener_id}/runtime"
            )
            if runtime_response.status_code == 404:
                continue
            if runtime_response.status_code >= 400:
                raise ScreenersServiceResponseError(
                    runtime_response.status_code,
                    runtime_response.content,
                    runtime_response.headers.get("content-type"),
                )
            try:
                runtime = runtime_response.json()
            except ValueError as exc:
                raise ScreenersServiceUnavailable(
                    "Screeners service returned invalid runtime data"
                ) from exc
            if isinstance(runtime, Mapping):
                snapshots.append(
                    ScreenerRuntimeSnapshot(
                        screenerId=screener_id,
                        runtime=dict(runtime),
                    )
                )
        return snapshots
