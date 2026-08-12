"""Account service package exports."""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "create_app",
    "AccountServiceSettings",
    "AccountServiceResources",
    "load_account_settings",
]

_LAZY_IMPORTS = {
    "create_app": ("src.account.application", "create_app"),
    "AccountServiceSettings": ("src.account.config", "AccountServiceSettings"),
    "AccountServiceResources": ("src.account.resources", "AccountServiceResources"),
    "load_account_settings": ("src.account.config", "load_account_settings"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:  # pragma: no cover - convenience method
    return sorted(set(__all__ + list(globals())))
