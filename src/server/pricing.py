"""Lightweight price normalisation helpers with optional fallbacks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

try:  # pragma: no cover - prefer shared implementation when available
    from src.market_data.pricing import PriceNormalizationContext as _Context
    from src.market_data.pricing import PriceNormalizer as _Normalizer
except Exception:  # pragma: no cover - optional dependency may be missing
    _Context = None
    _Normalizer = None


if _Context is not None and _Normalizer is not None:  # pragma: no cover - delegation path
    PriceNormalizationContext = _Context
    PriceNormalizer = _Normalizer
else:
    @dataclass(slots=True)
    class PriceNormalizationContext:
        """Represents the scaling rule applied to raw market prices."""

        scale: float
        source: str

        def apply(self, value: Any | None) -> float | None:
            if value is None:
                return None
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return None
            return numeric * self.scale

    def _coerce_scale(value: Any | None) -> float | None:
        if value is None:
            return None
        try:
            scale = float(value)
        except (TypeError, ValueError):
            return None
        if scale <= 0.0:
            return None
        return scale

    class PriceNormalizer:
        """Resolve and apply price normalisation factors for market payloads."""

        _MULTIPLIER_KEYS = (
            "price_scale",
            "price_multiplier",
            "price_factor",
            "price_tick_scale",
            "price_tick_multiplier",
        )
        _DIVISOR_KEYS = ("price_divisor", "price_denominator")

        def __init__(self, *, rules: Mapping[str, float] | None = None) -> None:
            symbol_rules: dict[str, float] = {}
            sec_symbol_rules: dict[tuple[str, str], float] = {}
            for key, value in (rules or {}).items():
                scale = _coerce_scale(value)
                if scale is None:
                    continue
                token = str(key).strip().upper()
                if not token:
                    continue
                if ":" in token:
                    sec, _, symbol = token.partition(":")
                    sec = sec.strip()
                    symbol = symbol.strip()
                    if sec and symbol:
                        sec_symbol_rules[(sec, symbol)] = scale
                    continue
                symbol_rules[token] = scale
            self._symbol_rules = symbol_rules
            self._sec_symbol_rules = sec_symbol_rules

        def resolve(
            self,
            symbol: str | None,
            sec_type: str | None,
            metadata: Mapping[str, Any] | None = None,
        ) -> PriceNormalizationContext:
            metadata = metadata or {}
            for key in self._MULTIPLIER_KEYS:
                scale = _coerce_scale(metadata.get(key))
                if scale is not None:
                    return PriceNormalizationContext(scale=scale, source=f"metadata.{key}")
            for key in self._DIVISOR_KEYS:
                divisor = _coerce_scale(metadata.get(key))
                if divisor is not None and divisor != 0.0:
                    return PriceNormalizationContext(
                        scale=1.0 / divisor,
                        source=f"metadata.{key}",
                    )
            symbol_key = (symbol or "").upper()
            sec_key = (sec_type or "").upper()
            if sec_key and symbol_key:
                rule = self._sec_symbol_rules.get((sec_key, symbol_key))
                if rule is not None:
                    return PriceNormalizationContext(
                        scale=rule, source=f"rule.{sec_key}:{symbol_key}"
                    )
            if symbol_key:
                rule = self._symbol_rules.get(symbol_key)
                if rule is not None:
                    return PriceNormalizationContext(scale=rule, source=f"rule.{symbol_key}")
            return PriceNormalizationContext(scale=1.0, source="default")


__all__ = ["PriceNormalizationContext", "PriceNormalizer"]
