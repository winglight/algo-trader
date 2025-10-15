"""Default price normalisation rules shared across services.

The mappings follow the dashboard redesign notes which require index futures
prices to be converted using their contract tick values (e.g. MNQ=2, NQ=20,
ES=50). These defaults ensure account snapshots, REST responses and WebSocket
updates are delivered in display-ready prices even when the environment does
not override `*_PRICE_NORMALIZATION_RULES` settings.
"""

from __future__ import annotations

from typing import Mapping

# Tick value (USD per minimum tick) for major index futures and micro contracts.
_INDEX_FUTURE_TICK_VALUES: Mapping[str, float] = {
    "MNQ": 2.0,
    "NQ": 20.0,
    "ES": 50.0,
    "MES": 5.0,
    "YM": 5.0,
    "RTY": 5.0,
    "M2K": 5.0,
    "NKD": 5.0,
    "NIY": 5.0,
    "DAX": 25.0,
    "FDAX": 25.0,
    "FDXM": 5.0,
    "FESX": 10.0,
    "IF": 300.0,
    "IH": 300.0,
    "IC": 200.0,
    "IM": 200.0,
}


def _build_default_rules() -> Mapping[str, float]:
    rules: dict[str, float] = {}
    for symbol, tick_value in _INDEX_FUTURE_TICK_VALUES.items():
        if tick_value <= 0:
            continue
        scale = 1.0 / tick_value
        rules[symbol] = scale
        rules[f"FUT:{symbol}"] = scale
    return rules


DEFAULT_PRICE_NORMALIZATION_RULES: Mapping[str, float] = _build_default_rules()

__all__ = ["DEFAULT_PRICE_NORMALIZATION_RULES"]
