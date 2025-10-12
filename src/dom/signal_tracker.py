"""Signal tracking and outcome evaluation for DOM metrics."""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from .cache import DomCacheManager
from .settings import get_outcome_settings

LOGGER = logging.getLogger(__name__)


def resolve_outcome_config() -> Tuple[float, float]:
    """Return the evaluation delay (seconds) and price move threshold."""

    settings = get_outcome_settings()
    return settings.evaluation_delay_seconds, settings.price_move_threshold


@dataclass
class PendingSignal:
    """Internal representation of a pending signal outcome."""

    signal_id: str
    symbol: str
    signal_type: str
    timestamp_ms: float
    reference_price: float
    target_timestamp_ms: float


RiskContextProvider = Callable[[str], Tuple[Optional[Any], float]]


class DomSignalTracker:
    """Track pending DOM signals and annotate cached metrics when resolved."""

    def __init__(
        self,
        cache_manager: DomCacheManager,
        *,
        evaluation_delay_seconds: float | None = None,
        price_move_threshold: float | None = None,
        risk_context_provider: RiskContextProvider | None = None,
    ) -> None:
        if evaluation_delay_seconds is None or price_move_threshold is None:
            outcome_settings = get_outcome_settings()
            if evaluation_delay_seconds is None:
                evaluation_delay_seconds = outcome_settings.evaluation_delay_seconds
            if price_move_threshold is None:
                price_move_threshold = outcome_settings.price_move_threshold

        self._cache_manager = cache_manager
        self._evaluation_delay_ms = max(float(evaluation_delay_seconds), 1.0) * 1000.0
        self._price_move_threshold = max(float(price_move_threshold), 0.0)
        self._risk_context_provider = risk_context_provider or self._default_risk_context
        self._pending: Dict[str, PendingSignal] = {}

    # ------------------------------------------------------------------
    def register_signal(
        self, symbol: str, signal_type: str, metrics: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Register a pending signal for later evaluation."""

        if not symbol or not signal_type:
            return None

        timestamp_ms = self._resolve_timestamp_ms(metrics)
        reference_price = self._resolve_price(metrics)
        if timestamp_ms is None or reference_price is None:
            LOGGER.debug(
                "Skipping signal registration due to missing timestamp/price",
                extra={"symbol": symbol, "signal_type": signal_type},
            )
            return None

        signal_id = self._generate_signal_id(symbol, signal_type, timestamp_ms)
        target_timestamp = timestamp_ms + self._evaluation_delay_ms

        self._pending[signal_id] = PendingSignal(
            signal_id=signal_id,
            symbol=symbol,
            signal_type=signal_type,
            timestamp_ms=timestamp_ms,
            reference_price=reference_price,
            target_timestamp_ms=target_timestamp,
        )

        LOGGER.debug(
            "Registered DOM signal",
            extra={
                "signal_id": signal_id,
                "symbol": symbol,
                "signal_type": signal_type,
                "reference_price": reference_price,
                "evaluate_after_ms": self._evaluation_delay_ms,
            },
        )

        return {
            "signal_id": signal_id,
            "signal_type": signal_type,
            "signal_price": reference_price,
            "outcome": None,
        }

    # ------------------------------------------------------------------
    def evaluate_on_metrics(self, symbol: str, metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Evaluate pending signals for *symbol* using the latest metrics."""

        if not symbol or not self._pending:
            return []

        timestamp_ms = self._resolve_timestamp_ms(metrics)
        price = self._resolve_price(metrics)
        if timestamp_ms is None or price is None:
            return []

        updates: List[Dict[str, Any]] = []
        to_remove: List[str] = []

        for pending in list(self._pending.values()):
            if pending.symbol != symbol:
                continue
            if timestamp_ms < pending.target_timestamp_ms:
                continue

            outcome_details = self._compute_outcome(pending, price)
            payload: Dict[str, Any] = {
                "outcome": outcome_details.get("outcome"),
                "outcome_price": price,
                "outcome_timestamp": timestamp_ms,
            }

            optional_fields = {
                "outcome_threshold_pct": "threshold_pct",
                "outcome_price_delta": "price_delta",
                "outcome_pct_change": "pct_change",
                "outcome_pnl_currency": "pnl_currency",
                "outcome_target_currency": "target_amount",
                "outcome_point_value": "point_value",
                "outcome_tier": "outcome_tier",
            }
            for field, key in optional_fields.items():
                value = outcome_details.get(key)
                if value is not None:
                    payload[field] = value

            updated = self._cache_manager.update_metric(
                symbol,
                signal_id=pending.signal_id,
                timestamp_ms=pending.timestamp_ms,
                updates=payload,
            )
            if updated:
                LOGGER.debug(
                    "Annotated signal outcome",
                    extra={
                        "signal_id": pending.signal_id,
                        "symbol": symbol,
                        "signal_type": pending.signal_type,
                        "outcome": payload.get("outcome"),
                    },
                )
                updates.append({"signal_id": pending.signal_id, **payload})
            else:
                LOGGER.debug(
                    "Pending signal not found in cache during outcome update",
                    extra={"signal_id": pending.signal_id, "symbol": symbol},
                )
            to_remove.append(pending.signal_id)

        for signal_id in to_remove:
            self._pending.pop(signal_id, None)

        return updates

    # ------------------------------------------------------------------
    def track_snapshot(self, snapshot: Any) -> None:
        """Evaluate outcomes using metrics embedded in *snapshot*."""

        symbol = getattr(snapshot, "symbol", None)
        metadata = getattr(snapshot, "metadata", None)
        if not isinstance(metadata, dict):
            return
        metrics = metadata.get("metrics")
        if isinstance(metrics, dict):
            self.evaluate_on_metrics(symbol, metrics)

    # ------------------------------------------------------------------
    def _compute_outcome(self, pending: PendingSignal, price: float) -> Dict[str, Any]:
        reference_price = pending.reference_price
        if reference_price <= 0 or price <= 0:
            return {"outcome": None}

        rule, point_value = self._risk_context_provider(pending.symbol)
        base_threshold_pct = self._price_move_threshold
        threshold_pct = base_threshold_pct
        target_currency = None

        if rule:
            derived_pct, diff_price = self._derive_threshold_from_rule(pending, rule, reference_price)
            if derived_pct is not None:
                effective_pct = max(derived_pct, 0.0)
                if base_threshold_pct is not None:
                    effective_pct = min(effective_pct, base_threshold_pct)
                threshold_pct = effective_pct
            if diff_price is not None and threshold_pct is not None:
                effective_diff = reference_price * threshold_pct
                target_currency = self._price_to_currency(effective_diff, point_value)

        if target_currency is None:
            target_currency = self._price_to_currency(reference_price * threshold_pct, point_value)

        price_delta = self._price_change(pending, price)
        pct_change = price_delta / reference_price if reference_price else 0.0
        pnl_currency = price_delta * point_value

        outcome = None
        if pending.signal_type in {"long", "short"} and threshold_pct is not None:
            outcome = int(pct_change >= threshold_pct)

        outcome_tier = self._determine_outcome_tier(pnl_currency, target_currency)

        return {
            "outcome": outcome,
            "threshold_pct": threshold_pct,
            "price_delta": price_delta,
            "pct_change": pct_change,
            "pnl_currency": pnl_currency,
            "target_amount": target_currency,
            "point_value": point_value,
            "outcome_tier": outcome_tier,
        }

    # ------------------------------------------------------------------
    def _default_risk_context(self, symbol: str) -> Tuple[Optional[Any], float]:
        try:  # pragma: no cover - relies on optional global import
            import core  # type: ignore

            risk_manager = getattr(core, "risk_manager", None)
        except Exception:  # pragma: no cover - defensive guard
            risk_manager = None

        if not risk_manager:
            return None, 1.0

        rule = None
        sym = (symbol or "").upper()
        try:
            rules = getattr(risk_manager, "risk_rules", {}) or {}
            if isinstance(rules, dict) and rules:
                rule = rules.get(sym) or rules.get(symbol) or rules.get(sym.replace(".", ""))
        except Exception:  # pragma: no cover - defensive guard
            rule = None

        point_value = 1.0
        try:
            pv_map = getattr(risk_manager, "point_value_map", {}) or {}
            if isinstance(pv_map, dict) and pv_map:
                point_value = float(
                    pv_map.get(sym)
                    or pv_map.get(symbol)
                    or pv_map.get(sym.replace(".", ""))
                    or 1.0
                )
        except Exception:  # pragma: no cover - defensive guard
            point_value = 1.0

        return rule, max(point_value, 1e-9)

    # ------------------------------------------------------------------
    @staticmethod
    def _derive_threshold_from_rule(
        pending: PendingSignal,
        rule: Any,
        reference_price: float,
    ) -> Tuple[Optional[float], Optional[float]]:
        if not rule or reference_price <= 0:
            return None, None

        def _coerce(value: Any) -> Optional[float]:
            try:
                if value is None:
                    return None
                return float(value)
            except (TypeError, ValueError):
                return None

        diffs: List[float] = []
        tp_price = _coerce(getattr(rule, "take_profit_price", None))
        sl_price = _coerce(getattr(rule, "stop_loss_price", None))
        max_loss_pct = _coerce(getattr(rule, "max_loss_percent", None))

        if pending.signal_type == "long":
            if tp_price is not None:
                diff = tp_price - reference_price
                if diff > 0:
                    diffs.append(diff)
            if max_loss_pct is not None and max_loss_pct > 0:
                diffs.append(reference_price * max_loss_pct)
            if sl_price is not None:
                diff = reference_price - sl_price
                if diff > 0:
                    diffs.append(diff)
        else:
            if tp_price is not None:
                diff = reference_price - tp_price
                if diff > 0:
                    diffs.append(diff)
            if max_loss_pct is not None and max_loss_pct > 0:
                diffs.append(reference_price * max_loss_pct)
            if sl_price is not None:
                diff = sl_price - reference_price
                if diff > 0:
                    diffs.append(diff)

        if not diffs:
            return None, None

        diff_price = min(diffs)
        threshold_pct = diff_price / reference_price if reference_price else None
        return (
            max(threshold_pct, 0.0) if threshold_pct is not None else None,
            abs(diff_price),
        )

    # ------------------------------------------------------------------
    @staticmethod
    def _determine_outcome_tier(pnl_currency: float, target_currency: float | None) -> Optional[str]:
        if pnl_currency > 0 and target_currency and target_currency > 0:
            ratio = pnl_currency / target_currency
            if ratio < 0.5:
                return "small_win"
            if ratio > 1.5:
                return "big_win"
            return "medium_win"
        if pnl_currency < 0:
            return "loss"
        if pnl_currency == 0:
            return "flat"
        return None

    # ------------------------------------------------------------------
    @staticmethod
    def _price_change(pending: PendingSignal, price: float) -> float:
        diff = price - pending.reference_price
        if pending.signal_type == "short":
            diff = -diff
        return diff

    # ------------------------------------------------------------------
    @staticmethod
    def _price_to_currency(price_diff: float, point_value: float) -> float:
        try:
            return abs(float(price_diff)) * max(float(point_value), 0.0)
        except (TypeError, ValueError):
            return 0.0

    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_timestamp_ms(metrics: Dict[str, Any]) -> Optional[float]:
        timestamp = metrics.get("timestamp")
        if timestamp is None:
            ts_ns = metrics.get("timestamp_ns")
            if isinstance(ts_ns, (int, float)):
                timestamp = float(ts_ns) / 1_000_000.0
        try:
            return float(timestamp) if timestamp is not None else None
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_price(metrics: Dict[str, Any]) -> Optional[float]:
        price = metrics.get("mid_price")
        try:
            return float(price) if price is not None else None
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------
    @staticmethod
    def _generate_signal_id(symbol: str, signal_type: str, timestamp_ms: float) -> str:
        suffix = uuid.uuid4().hex[:8]
        return f"{symbol}-{signal_type}-{int(timestamp_ms)}-{suffix}"


__all__ = ["DomSignalTracker", "resolve_outcome_config"]

