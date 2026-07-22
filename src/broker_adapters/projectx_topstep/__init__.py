"""Built-in TopstepX / ProjectX broker adapter."""

from typing import Any, Mapping

from .adapter import ProjectXTopstepAdapter
from .read_only import ProjectXTopstepReadOnlyAdapter
from .provider_api import ProjectXTopstepProviderAdapter


def create_adapter(settings: Mapping[str, Any]) -> Any:
    mode = str(settings.get("execution_mode") or "dry_run").strip().lower()
    if mode == "dry_run":
        return ProjectXTopstepAdapter(settings)
    if mode == "read_only":
        return ProjectXTopstepReadOnlyAdapter(settings)
    if mode == "provider_api":
        return ProjectXTopstepProviderAdapter(settings)
    raise ValueError("execution_mode must be dry_run, read_only, or provider_api")

__all__ = [
    "ProjectXTopstepAdapter",
    "ProjectXTopstepReadOnlyAdapter",
    "ProjectXTopstepProviderAdapter",
    "create_adapter",
]
