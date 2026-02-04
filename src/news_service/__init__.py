"""News sentiment service package."""

from __future__ import annotations

from typing import Any

from .client import NewsImpactClient, NewsImpactFlag, NewsRepositoryProtocol

__all__ = ["router", "NewsImpactClient", "NewsImpactFlag", "NewsRepositoryProtocol"]


def __getattr__(name: str) -> Any:
    if name == "router":
        from .api import router

        return router
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
