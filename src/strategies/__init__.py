"""Strategy implementations and lazy import helpers."""

from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import Any

__all__ = [
    "BuyTheDipStrategy",
    "BuyTheDipKStrategy",
    "CandleSubscriptionStrategy",
    "DOMSubscriptionStrategy",
    "DomStrategy",
    "OpeningRangeBreakoutStrategy",
    "PredictiveStrategy",
    "TestDom1",
]


_MODULE_MAP = {
    "BuyTheDipStrategy": "src.strategies.buy_the_dip",
    "BuyTheDipKStrategy": "src.strategies.buy_the_dip_k",
    "CandleSubscriptionStrategy": "src.strategies.candle",
    "DOMSubscriptionStrategy": "src.strategies.dom",
    "DomStrategy": "src.strategies.dom_strategy",
    "OpeningRangeBreakoutStrategy": "src.strategies.orb_fvg",
    "PredictiveStrategy": "src.strategies.predictive_strategy",
    "TestDom1": "src.strategies.test_dom_1",
}


def __getattr__(name: str) -> Any:  # pragma: no cover - exercised indirectly
    if name not in _MODULE_MAP:
        raise AttributeError(f"module 'src.strategies' has no attribute {name!r}")
    module = import_module(_MODULE_MAP[name])
    try:
        return getattr(module, name)
    except AttributeError as exc:  # pragma: no cover - defensive guard
        raise AttributeError(f"{name!r} not exported by {_MODULE_MAP[name]}") from exc


def __dir__() -> list[str]:  # pragma: no cover - introspection helper
    return sorted(__all__)

