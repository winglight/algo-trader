"""Simulation service package exports."""

from importlib import import_module
from typing import Any

_EXPORTS = {
    "create_app": "src.sim_service.application",
    "SimulationService": "src.sim_service.service",
    "SimulationRepository": "src.sim_service.repository",
    "SimulationServiceResources": "src.sim_service.resources",
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if not target:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(target)
    return getattr(module, name)


def __dir__() -> list[str]:
    return sorted(set(globals()).union(_EXPORTS))


__all__ = [
    "create_app",
    "SimulationService",
    "SimulationRepository",
    "SimulationServiceResources",
]
