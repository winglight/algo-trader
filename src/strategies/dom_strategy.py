"""Compatibility shim exposing the legacy ``DomStrategy`` identifier."""

from __future__ import annotations

from src.strategies.templates import DomStructureStrategy

__all__ = ["DomStrategy"]


# ``StrategyGenerator`` relies on ``DomStrategy`` when rendering DOM templates.
# The implementation now lives in :class:`DomStructureStrategy`, so we export
# a direct alias to preserve backwards compatibility for generated strategies
# and any integrations importing ``src.strategies.dom_strategy``.
DomStrategy = DomStructureStrategy
