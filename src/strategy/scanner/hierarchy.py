"""Strategy hierarchy management for scanner parent-child relationships."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Any, Dict, Iterable, Mapping, MutableMapping

from ..types import StrategyIdentifier, normalize_strategy_identifier

__all__ = ["StrategyOwnerContext", "StrategyHierarchy"]


@dataclass(slots=True)
class StrategyOwnerContext:
    """Describe ownership metadata for a strategy instance."""

    key: str
    strategy_id: StrategyIdentifier | None
    metrics_owner_id: StrategyIdentifier | None
    parent_key: str | None = None
    parent_id: StrategyIdentifier | None = None
    symbol: str | None = None
    metadata: MutableMapping[str, Any] = field(default_factory=dict)
    is_parent: bool = False
    aliases: tuple[str, ...] = field(default_factory=tuple)


class StrategyHierarchy:
    """Maintain mappings between parent strategies and their children."""

    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self._logger = logger or logging.getLogger(__name__)
        self._parents: Dict[str, StrategyOwnerContext] = {}
        self._children: Dict[str, StrategyOwnerContext] = {}
        self._children_by_parent: Dict[str, Dict[str, StrategyOwnerContext]] = {}
        self._alias_index: Dict[str, StrategyOwnerContext] = {}

    # ------------------------------------------------------------------
    def register_parent(
        self,
        parent_id: StrategyIdentifier | str,
        *,
        metrics_owner_id: StrategyIdentifier | str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> StrategyOwnerContext:
        """Register or refresh a parent strategy entry."""

        slug = self._coerce_slug(parent_id)
        context = self._parents.get(slug)
        metrics_owner = (
            metrics_owner_id
            if metrics_owner_id is not None
            else normalize_strategy_identifier(parent_id)
        )
        if isinstance(metrics_owner, str) and not metrics_owner.strip():
            metrics_owner = None
        if context is None:
            context = StrategyOwnerContext(
                key=slug,
                strategy_id=normalize_strategy_identifier(parent_id) or slug,
                metrics_owner_id=metrics_owner,
                parent_key=None,
                parent_id=None,
                symbol=None,
                metadata=dict(metadata or {}),
                is_parent=True,
            )
            self._parents[slug] = context
        else:
            context.metadata = dict(metadata or context.metadata)
            context.metrics_owner_id = metrics_owner
            context.strategy_id = normalize_strategy_identifier(parent_id) or slug
            context.is_parent = True
        self._register_aliases(
            context,
            [slug, context.strategy_id, context.metrics_owner_id],
        )
        return context

    # ------------------------------------------------------------------
    def remove_parent(self, parent_id: StrategyIdentifier | str) -> None:
        """Remove a parent strategy and all associated children."""

        slug = self._coerce_slug(parent_id)
        context = self._parents.pop(slug, None)
        if context is None:
            return
        self._purge_aliases(context)
        children = self._children_by_parent.pop(slug, {})
        for child in list(children.values()):
            self.remove_child(child.key)

    # ------------------------------------------------------------------
    def map_child(
        self,
        parent_id: StrategyIdentifier | str,
        child_id: StrategyIdentifier | str,
        *,
        symbol: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> StrategyOwnerContext:
        """Associate ``child_id`` with ``parent_id`` and update metadata."""

        parent_context = self.register_parent(parent_id)
        slug = self._coerce_slug(child_id)
        context = self._children.get(slug)
        payload = dict(metadata or {})
        symbol_value = (symbol or payload.get("symbol"))
        if isinstance(symbol_value, str):
            symbol_value = symbol_value.strip().upper() or None
        else:
            symbol_value = str(symbol_value).strip().upper() or None if symbol_value else None

        if context is None:
            context = StrategyOwnerContext(
                key=slug,
                strategy_id=normalize_strategy_identifier(child_id) or slug,
                metrics_owner_id=parent_context.metrics_owner_id
                or parent_context.strategy_id,
                parent_key=parent_context.key,
                parent_id=parent_context.strategy_id,
                symbol=symbol_value,
                metadata=payload,
                is_parent=False,
            )
            self._children[slug] = context
            children = self._children_by_parent.setdefault(parent_context.key, {})
            children[slug] = context
        else:
            context.strategy_id = normalize_strategy_identifier(child_id) or slug
            context.parent_key = parent_context.key
            context.parent_id = parent_context.strategy_id
            context.metrics_owner_id = (
                parent_context.metrics_owner_id or parent_context.strategy_id
            )
            context.symbol = symbol_value
            if payload:
                context.metadata = payload
        self._register_aliases(
            context,
            [
                slug,
                context.strategy_id,
                f"{parent_context.key}::{context.symbol}" if context.symbol else None,
            ],
        )
        return context

    # ------------------------------------------------------------------
    def remove_child(self, child_id: StrategyIdentifier | str) -> None:
        """Remove the mapping for ``child_id`` if present."""

        slug = self._coerce_slug(child_id)
        context = self._children.pop(slug, None)
        if context is None:
            return
        self._purge_aliases(context)
        if context.parent_key and context.parent_key in self._children_by_parent:
            self._children_by_parent[context.parent_key].pop(slug, None)
            if not self._children_by_parent[context.parent_key]:
                self._children_by_parent.pop(context.parent_key, None)

    # ------------------------------------------------------------------
    def resolve_owner(
        self, identifier: StrategyIdentifier | str | None
    ) -> StrategyOwnerContext | None:
        """Return the ownership context for ``identifier`` if known."""

        key = self._alias_key(identifier)
        if key is None:
            return None
        context = self._alias_index.get(key)
        if context is not None:
            return context
        return None

    # ------------------------------------------------------------------
    def children_of(
        self, parent_id: StrategyIdentifier | str
    ) -> tuple[StrategyOwnerContext, ...]:
        """Return currently mapped children for ``parent_id``."""

        slug = self._coerce_slug(parent_id)
        children = self._children_by_parent.get(slug)
        if not children:
            return ()
        return tuple(children.values())

    # ------------------------------------------------------------------
    def get_child(
        self, child_id: StrategyIdentifier | str
    ) -> StrategyOwnerContext | None:
        """Return ownership metadata for ``child_id`` if tracked."""

        slug = self._coerce_slug(child_id)
        return self._children.get(slug)

    # ------------------------------------------------------------------
    def _coerce_slug(self, value: StrategyIdentifier | str) -> str:
        text = self._alias_key(value)
        if text is None:
            return str(value)
        return text

    def _alias_key(self, value: StrategyIdentifier | str | None) -> str | None:
        if value is None:
            return None
        identifier = normalize_strategy_identifier(value)
        if identifier is None:
            if isinstance(value, str):
                text = value.strip()
                return text or None
            text = str(value).strip()
            return text or None
        return str(identifier)

    def _register_aliases(
        self, context: StrategyOwnerContext, candidates: Iterable[Any]
    ) -> None:
        # purge existing aliases pointing to this context
        self._purge_aliases(context)
        aliases = []
        for candidate in candidates:
            key = self._alias_key(candidate)
            if key is None:
                continue
            aliases.append(key)
            self._alias_index[key] = context
        context.aliases = tuple(dict.fromkeys(aliases))

    def _purge_aliases(self, context: StrategyOwnerContext) -> None:
        for alias in context.aliases:
            existing = self._alias_index.get(alias)
            if existing is context:
                self._alias_index.pop(alias, None)
        context.aliases = ()


