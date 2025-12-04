"""Utilities for discovering strategy templates from Python packages."""

from __future__ import annotations

import importlib
import inspect
import logging
import pkgutil
from types import ModuleType
from typing import Iterable, Type

from .base import BaseStrategy
from src.strategies.templates import StrategyTemplate

LOGGER = logging.getLogger(__name__)

__all__ = ["discover_strategy_templates"]


def _iter_modules(package: str) -> Iterable[ModuleType]:
    """Yield all modules contained within ``package``.

    The function attempts to import ``package`` and walk through any nested
    submodules.  Import errors are logged and skipped so a single faulty module
    does not prevent other templates from being discovered.
    """

    try:
        root = importlib.import_module(package)
    except ModuleNotFoundError:
        LOGGER.warning("Strategy template package '%s' was not found", package)
        return
    except Exception as exc:  # pragma: no cover - defensive logging
        LOGGER.exception("Failed to import strategy package '%s': %s", package, exc)
        return

    yield root

    package_path = getattr(root, "__path__", None)
    if package_path is None:
        return

    prefix = package.rstrip(".") + "."
    for module_info in pkgutil.walk_packages(package_path, prefix):
        try:
            module = importlib.import_module(module_info.name)
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to import strategy module '%s': %s", module_info.name, exc)
            continue
        yield module


def discover_strategy_templates(package: str) -> list[Type[BaseStrategy]]:
    """Return concrete strategy template classes available in ``package``.

    Includes subclasses of :class:`StrategyTemplate` and any other
    :class:`BaseStrategy` subclasses that expose a non-empty
    ``strategy_type`` attribute. This ensures built-in streaming strategies
    such as ``CandleSubscriptionStrategy`` are also discoverable.
    """

    discovered: list[Type[BaseStrategy]] = []
    seen: set[Type[BaseStrategy]] = set()
    for module in _iter_modules(package):
        for _, candidate in inspect.getmembers(module, inspect.isclass):
            if not issubclass(candidate, BaseStrategy):
                continue
            if candidate is BaseStrategy:
                continue
            if candidate is StrategyTemplate:
                continue
            identifier = getattr(candidate, "strategy_type", "") or ""
            if not identifier:
                continue
            # Accept StrategyTemplate subclasses and other BaseStrategy subclasses
            # that declare a concrete strategy_type.
            if not issubclass(candidate, StrategyTemplate) and not identifier:
                continue
            if candidate in seen:
                continue
            seen.add(candidate)
            discovered.append(candidate)
    discovered.sort(
        key=lambda candidate: (
            getattr(inspect.getmodule(candidate), "__name__", ""),
            candidate.__name__,
        )
    )
    return discovered
