"""Utilities for aggregating downstream service documentation."""

from __future__ import annotations

import asyncio
import json
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable

from .config import ServiceDocConfig

__all__ = ["ServiceDocResult", "ServiceDocsAggregator"]


@dataclass(slots=True)
class ServiceDocResult:
    """Result of attempting to load a downstream OpenAPI specification."""

    name: str
    url: str
    status: str
    openapi: dict[str, Any] | None = None
    error: str | None = None

    def to_summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "status": self.status,
            "error": self.error,
        }

    def to_payload(self) -> dict[str, Any]:
        payload = self.to_summary()
        payload["openapi"] = self.openapi
        return payload


class ServiceDocsAggregator:
    """Fetch OpenAPI documents from configured downstream services."""

    def __init__(
        self,
        services: Iterable[ServiceDocConfig],
        *,
        timeout: float = 5.0,
    ) -> None:
        self._services = tuple(services)
        self._timeout = timeout

    async def collect(self, include_spec: bool = True) -> list[ServiceDocResult]:
        tasks = [self._fetch(service, include_spec) for service in self._services]
        if not tasks:
            return []
        return await asyncio.gather(*tasks)

    async def _fetch(
        self,
        service: ServiceDocConfig,
        include_spec: bool,
    ) -> ServiceDocResult:
        def _retrieve() -> bytes:
            with urllib.request.urlopen(service.openapi_url, timeout=self._timeout) as resp:
                return resp.read()

        try:
            body = await asyncio.to_thread(_retrieve)
        except Exception as exc:  # pragma: no cover - network failure path
            return ServiceDocResult(
                name=service.name,
                url=service.openapi_url,
                status="error",
                openapi=None,
                error=str(exc),
            )

        spec: dict[str, Any] | None = None
        if include_spec:
            try:
                text = body.decode("utf-8")
                spec = json.loads(text)
            except Exception as exc:  # pragma: no cover - defensive parsing guard
                return ServiceDocResult(
                    name=service.name,
                    url=service.openapi_url,
                    status="error",
                    openapi=None,
                    error=str(exc),
                )

        return ServiceDocResult(
            name=service.name,
            url=service.openapi_url,
            status="online",
            openapi=spec,
            error=None,
        )
