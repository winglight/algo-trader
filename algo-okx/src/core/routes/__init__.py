"""Router definitions for the OKX core backend."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..dependencies import AppDependencies, get_dependency_container
from ..api.responses import EnvelopeAPIRoute

__all__ = ["router"]


router = APIRouter(route_class=EnvelopeAPIRoute)


@router.get("/health", tags=["health"])
async def health_check(dependencies: AppDependencies = Depends(get_dependency_container)) -> dict[str, str]:
    """Return a basic health payload confirming runtime dependencies exist."""

    # The dependency is resolved eagerly to ensure the container is initialised.
    _ = dependencies.as_dict()
    return {"status": "ok"}
