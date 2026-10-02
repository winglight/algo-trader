"""Helpers for discovering locally available strategy templates."""

from __future__ import annotations

import logging
import re
import types
from typing import Any, Dict

from ati_shared_sdk.common.strategy.base import BaseStrategy
from ati_shared_sdk.common.strategy.discovery import (
    discover_strategy_templates as discover_strategy_template_classes,
)

from .strategy import StrategyTemplateList, StrategyTemplatePayload

__all__ = ["DEFAULT_STRATEGY_PACKAGE", "discover_local_strategy_templates"]


LOGGER = logging.getLogger(__name__)

DEFAULT_STRATEGY_PACKAGE = "src.strategies"
"""Default Python package that stores first-party strategy templates."""


def _safe_instantiate(
    strategy_cls: type[BaseStrategy], identifier: str
) -> BaseStrategy | None:
    """Instantiate *strategy_cls* while swallowing constructor errors."""

    try:
        return strategy_cls()  # type: ignore[call-arg]
    except TypeError:
        try:
            return strategy_cls(name=identifier)  # type: ignore[call-arg]
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception(
                "Failed to instantiate strategy template %s", strategy_cls.__qualname__
            )
            return None
    except Exception:  # pragma: no cover - defensive logging
        LOGGER.exception(
            "Failed to instantiate strategy template %s", strategy_cls.__qualname__
        )
        return None


def _normalise_name(
    instance: BaseStrategy | None, strategy_cls: type[BaseStrategy], identifier: str
) -> str:
    candidate: str | None = None
    if instance is not None:
        name_attr = getattr(instance, "name", None)
        if isinstance(name_attr, str) and name_attr.strip():
            candidate = name_attr.strip()
    if not candidate:
        class_name = getattr(strategy_cls, "__name__", None)
        if isinstance(class_name, str) and class_name.strip():
            class_name = class_name.strip()
            if class_name:
                words = re.findall(
                    r"[A-Z]+(?=[A-Z][a-z0-9]|[0-9]|$)|[A-Z][a-z]+|[0-9]+", class_name
                )
                if words:
                    formatted_words = [
                        word if (word.isupper() and len(word) > 1) else word.capitalize()
                        for word in words
                    ]
                    candidate = " ".join(formatted_words)
                else:
                    candidate = class_name
    return candidate or identifier


def _normalise_description(instance: BaseStrategy | None) -> str | None:
    if instance is None:
        return None
    description = getattr(instance, "description", None)
    if isinstance(description, str):
        description = description.strip()
        if description:
            return description
    return None


def _extract_parameters(instance: BaseStrategy | None) -> Dict[str, Dict[str, Any]]:
    if instance is None:
        return {}
    try:
        definitions = instance.get_parameter_definitions()
    except Exception:  # pragma: no cover - defensive logging
        LOGGER.exception("Failed to obtain parameter definitions for %s", instance.name)
        return {}
    clean: Dict[str, Dict[str, Any]] = {}
    for key, metadata in definitions.items():
        if not isinstance(key, str):
            continue
        if not isinstance(metadata, Dict):
            metadata = dict(metadata)
        clean[key] = dict(metadata)
    return clean


def discover_local_strategy_templates(
    package: str = DEFAULT_STRATEGY_PACKAGE,
) -> StrategyTemplateList:
    """Return templates discovered within *package*."""

    discovered: Dict[str, StrategyTemplatePayload] = {}
    for strategy_cls in discover_strategy_template_classes(package):
        raw_identifier = getattr(strategy_cls, "strategy_type", None)
        if isinstance(raw_identifier, types.MemberDescriptorType):
            identifier = ""
        elif isinstance(raw_identifier, str):
            identifier = raw_identifier.strip()
        elif raw_identifier is None:
            identifier = ""
        else:
            try:
                identifier = str(raw_identifier).strip()
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Unable to coerce strategy_type for %s", strategy_cls.__qualname__
                )
                identifier = ""

        if not identifier:
            LOGGER.warning(
                "Skipping strategy template %s due to invalid strategy_type %r",
                strategy_cls.__qualname__,
                raw_identifier,
            )
            continue
        if identifier in discovered:
            continue
        instance = _safe_instantiate(strategy_cls, identifier)
        name = _normalise_name(instance, strategy_cls, identifier)
        description = _normalise_description(instance)
        parameters = _extract_parameters(instance)
        payload = StrategyTemplatePayload(
            identifier=identifier,
            name=name,
            description=description,
            parameters=parameters,
        )
        discovered[identifier] = payload

    templates = sorted(
        discovered.values(),
        key=lambda template: (template.name or template.identifier).lower(),
    )
    return StrategyTemplateList(templates=templates)

