"""Derived DOM analytics computations used for persistence and backtests."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping, Sequence
import math
from zoneinfo import ZoneInfo


def _safe_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _best_level(levels: Sequence[Mapping[str, Any]]) -> tuple[float | None, float | None]:
    if not levels:
        return None, None
    level = levels[0]
    return _safe_float(level.get("price")), _safe_float(level.get("size"))


def _sum_sizes(levels: Sequence[Mapping[str, Any]], depth: int) -> float:
    total = 0.0
    for level in levels[:depth]:
        total += _safe_float(level.get("size"))
    return total


def _max_size(levels: Sequence[Mapping[str, Any]], depth: int) -> float:
    values = [_safe_float(level.get("size")) for level in levels[:depth]]
    return max(values) if values else 0.0


def _sigmoid(value: float) -> float:
    # Guard against overflow for very large positive/negative values.
    if value >= 0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


def cme_session_id(value: Any) -> str | None:
    """Return the CME equity-index trading date for a UTC timestamp.

    The next trading session begins at 17:00 America/Chicago.  Using the IANA
    timezone keeps the reset correct across daylight-saving transitions.
    """

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    local = parsed.astimezone(ZoneInfo("America/Chicago"))
    trading_date = local.date() + (timedelta(days=1) if local.hour >= 17 else timedelta())
    return trading_date.isoformat()


def _compute_ofi(
    prev_bid_price: float | None,
    prev_bid_size: float | None,
    prev_ask_price: float | None,
    prev_ask_size: float | None,
    curr_bid_price: float | None,
    curr_bid_size: float | None,
    curr_ask_price: float | None,
    curr_ask_size: float | None,
) -> float:
    ofi = 0.0

    if curr_bid_price is not None and prev_bid_price is not None:
        if curr_bid_price > prev_bid_price:
            ofi += curr_bid_size or 0.0
        elif curr_bid_price < prev_bid_price:
            ofi -= prev_bid_size or 0.0
        else:
            ofi += (curr_bid_size or 0.0) - (prev_bid_size or 0.0)
    elif curr_bid_price is not None:
        ofi += curr_bid_size or 0.0
    elif prev_bid_price is not None:
        ofi -= prev_bid_size or 0.0

    if curr_ask_price is not None and prev_ask_price is not None:
        if curr_ask_price < prev_ask_price:
            ofi -= curr_ask_size or 0.0
        elif curr_ask_price > prev_ask_price:
            ofi += prev_ask_size or 0.0
        else:
            ofi -= (curr_ask_size or 0.0) - (prev_ask_size or 0.0)
    elif curr_ask_price is not None:
        ofi -= curr_ask_size or 0.0
    elif prev_ask_price is not None:
        ofi += prev_ask_size or 0.0

    return ofi


@dataclass(slots=True)
class DOMAnalyticsProcessor:
    """Incrementally derive analytics from DOM snapshots."""

    depth_levels: int = 5
    _last_snapshot: Mapping[str, Any] | None = field(init=False, default=None, repr=False)
    _last_metrics: dict[str, float] = field(init=False, default_factory=dict, repr=False)
    _cvd: float = field(init=False, default=0.0, repr=False)
    _session_id: str | None = field(init=False, default=None, repr=False)

    def restore_cvd(self, *, value: float, session_id: str) -> None:
        """Restore an in-session accumulator from the local Redis cache."""

        self._cvd = float(value)
        self._session_id = str(session_id)

    def update(self, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        """Return derived metrics for ``snapshot`` and retain rolling state."""

        timestamp = snapshot.get("timestamp")
        if not timestamp:
            return {}

        session_id = cme_session_id(timestamp)
        if session_id is not None and session_id != self._session_id:
            self._session_id = session_id
            self._cvd = 0.0
            self._last_snapshot = None
            self._last_metrics = {}

        bids = snapshot.get("bids") or []
        asks = snapshot.get("asks") or []
        depth = max(1, self.depth_levels)

        total_bid = _sum_sizes(bids, depth)
        total_ask = _sum_sizes(asks, depth)
        depth_total = total_bid + total_ask

        obi = total_bid / depth_total if depth_total else 0.5
        imbalance_ratio = (total_bid - total_ask) / depth_total if depth_total else 0.0

        best_bid_price, best_bid_size = _best_level(bids)
        best_ask_price, best_ask_size = _best_level(asks)

        prev = self._last_snapshot or {}
        prev_metrics = self._last_metrics

        prev_bid_price, prev_bid_size = _best_level(prev.get("bids") or [])
        prev_ask_price, prev_ask_size = _best_level(prev.get("asks") or [])

        ofi = 0.0 if not prev else _compute_ofi(
            prev_bid_price,
            prev_bid_size,
            prev_ask_price,
            prev_ask_size,
            best_bid_price,
            best_bid_size,
            best_ask_price,
            best_ask_size,
        )
        self._cvd += ofi

        prev_total_bid = prev_metrics.get("total_bid_size", total_bid)
        prev_total_ask = prev_metrics.get("total_ask_size", total_ask)

        stacking_buy = max(total_bid - prev_total_bid, 0.0)
        stacking_sell = max(total_ask - prev_total_ask, 0.0)
        pulling_buy = max(prev_total_bid - total_bid, 0.0)
        pulling_sell = max(prev_total_ask - total_ask, 0.0)

        wall_strength_buy = _max_size(bids, depth)
        wall_strength_sell = _max_size(asks, depth)

        mid_price = snapshot.get("mid_price")
        if mid_price is None and best_bid_price is not None and best_ask_price is not None:
            mid_price = (best_bid_price + best_ask_price) / 2.0
        spread = snapshot.get("spread")
        if spread is None and best_bid_price is not None and best_ask_price is not None:
            spread = max(0.0, best_ask_price - best_bid_price)

        prev_mid = prev_metrics.get("mid_price")
        prev_spread = prev_metrics.get("spread")
        delta_mid = 0.0
        if mid_price is not None and prev_mid is not None:
            delta_mid = float(mid_price) - float(prev_mid)
        prev_mid = float(prev_mid) if prev_mid is not None else None
        prev_spread = float(prev_spread) if prev_spread is not None else None

        delta_spread = 0.0
        if spread is not None and prev_spread is not None:
            delta_spread = float(spread) - float(prev_spread)

        norm_depth = depth_total if depth_total else 1.0
        norm_ofi = ofi / norm_depth

        fake_breakout_score = (-imbalance_ratio * 3.0) + (abs(delta_mid) / max(spread or 1.0, 1.0)) - norm_ofi
        fake_breakout_prob = _sigmoid(fake_breakout_score)

        metrics = {
            "timestamp": timestamp,
            "mid_price": float(mid_price) if mid_price is not None else None,
            "spread": float(spread) if spread is not None else None,
            "total_bid_size": total_bid,
            "total_ask_size": total_ask,
            "obi": obi,
            "ofi": ofi,
            "cvd": self._cvd,
            "session_id": self._session_id,
            "imbalance_ratio": imbalance_ratio,
            "stacking_intensity_buy": stacking_buy,
            "stacking_intensity_sell": stacking_sell,
            "pulling_intensity_buy": pulling_buy,
            "pulling_intensity_sell": pulling_sell,
            "wall_strength_buy": wall_strength_buy,
            "wall_strength_sell": wall_strength_sell,
            "fake_breakout_prob": fake_breakout_prob,
            "delta_mid_price": delta_mid,
            "delta_spread": delta_spread,
        }

        self._last_snapshot = snapshot
        self._last_metrics = {
            "total_bid_size": total_bid,
            "total_ask_size": total_ask,
            "mid_price": metrics["mid_price"],
            "spread": metrics["spread"],
        }
        return metrics


__all__ = ["DOMAnalyticsProcessor", "cme_session_id"]
