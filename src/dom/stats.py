"""DOM statistics aggregation utilities."""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .cache import DomCacheManager
from .service import DomSnapshot


def _sanitize_symbol(symbol: str) -> str:
    if not symbol:
        return "UNKNOWN"
    import re as _re

    safe = _re.sub(r"[^A-Za-z0-9._-]", "_", symbol.upper())
    return safe or "UNKNOWN"


def _to_iso(timestamp_ms: Optional[float]) -> Optional[str]:
    if timestamp_ms is None:
        return None
    try:
        value = float(timestamp_ms)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).isoformat()


def _maybe_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _compute_summary(values: Iterable[Optional[float]]) -> Dict[str, Optional[float]]:
    clean: List[float] = [v for v in (_maybe_float(val) for val in values) if v is not None]
    if not clean:
        return {"min": None, "max": None, "avg": None}
    return {
        "min": min(clean),
        "max": max(clean),
        "avg": sum(clean) / len(clean),
    }


@dataclass
class _Series:
    points: List[Dict[str, Any]] = field(default_factory=list)
    total_seen: int = 0
    last_updated: float = field(default_factory=lambda: time.time())

    def append(self, point: Dict[str, Any], *, max_points: int) -> None:
        self.points.append(point)
        self.total_seen += 1
        self.last_updated = time.time()
        if len(self.points) > max_points:
            overflow = len(self.points) - max_points
            if overflow > 0:
                del self.points[0:overflow]


class DomStatsAggregator:
    """Aggregate DOM metrics into rolling statistics and chart payloads."""

    def __init__(
        self,
        cache_manager: DomCacheManager,
        *,
        base_dir: str | os.PathLike[str] = "data/dom_stats",
        flush_interval: float = 5.0,
        max_points: int = 3000,
    ) -> None:
        if max_points <= 0:
            raise ValueError("max_points must be positive")
        self._cache_manager = cache_manager
        self._base_dir = Path(base_dir)
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._flush_interval = max(float(flush_interval), 1.0)
        self._max_points = int(max_points)
        self._lock = threading.Lock()
        self._series: Dict[str, _Series] = {}
        self._dirty: set[str] = set()
        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._run_worker, name="DomStatsAggregator", daemon=True)
        self._worker.start()

    # ------------------------------------------------------------------
    def process_snapshot(self, snapshot: DomSnapshot) -> None:
        """Record statistics for *snapshot*."""

        metrics = self._cache_manager.get_latest_metrics(snapshot.symbol)
        if not metrics:
            metrics = self._fallback_metrics(snapshot)
        timestamp_ms = _maybe_float(metrics.get("timestamp_ms"))
        if timestamp_ms is None:
            timestamp_ms = snapshot.received_at.timestamp() * 1000.0
            metrics["timestamp_ms"] = timestamp_ms
        metrics.setdefault("symbol", snapshot.symbol)
        metrics.setdefault("timestamp", snapshot.received_at.isoformat())

        with self._lock:
            series = self._series.setdefault(snapshot.symbol, _Series())
            series.append(dict(metrics), max_points=self._max_points)
            self._dirty.add(snapshot.symbol)

    # ------------------------------------------------------------------
    def get_stats(
        self,
        symbol: str,
        *,
        lookback_seconds: Optional[float] = None,
        start_ms: Optional[float] = None,
        end_ms: Optional[float] = None,
        max_points: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Return aggregated statistics for *symbol*."""

        with self._lock:
            series = self._series.get(symbol)
            if series is None or not series.points:
                return self._empty_response(symbol)
            points = list(series.points)
            total_seen = series.total_seen
            last_updated = series.last_updated

        default_end = _maybe_float(points[-1].get("timestamp_ms"))
        if end_ms is None:
            end_ms = default_end
        else:
            end_ms = _maybe_float(end_ms)
        if end_ms is None:
            end_ms = default_end if default_end is not None else float("inf")
        if end_ms is None:
            end_ms = float("inf")

        if lookback_seconds is not None and lookback_seconds > 0:
            start_bound = end_ms - float(lookback_seconds) * 1000.0
        else:
            start_bound = None

        if start_ms is not None:
            start_candidate = _maybe_float(start_ms)
            if start_candidate is not None:
                start_bound = start_candidate

        filtered = [
            point
            for point in points
            if (start_bound is None or _maybe_float(point.get("timestamp_ms")) is not None and _maybe_float(point.get("timestamp_ms")) >= start_bound)
            and (_maybe_float(point.get("timestamp_ms")) is not None and _maybe_float(point.get("timestamp_ms")) <= end_ms)
        ]

        if max_points is not None and max_points > 0 and len(filtered) > max_points:
            step = len(filtered) / max_points
            sampled: List[Dict[str, Any]] = []
            idx = 0.0
            while int(idx) < len(filtered) and len(sampled) < max_points:
                sampled.append(filtered[int(idx)])
                idx += step
            filtered = sampled

        summary = {
            "mid_price": _compute_summary(point.get("mid_price") for point in filtered),
            "spread": _compute_summary(point.get("spread") for point in filtered),
            "total_bid_size": _compute_summary(point.get("total_bid_size") for point in filtered),
            "total_ask_size": _compute_summary(point.get("total_ask_size") for point in filtered),
        }

        response = {
            "symbol": symbol,
            "points": filtered,
            "summary": summary,
            "meta": {
                "count": len(filtered),
                "total_seen": total_seen,
                "offset": max(total_seen - len(points), 0),
                "last_updated": _to_iso(points[-1].get("timestamp_ms")),
                "series_updated_at": datetime.fromtimestamp(last_updated, tz=timezone.utc).isoformat(),
            },
        }
        return response

    # ------------------------------------------------------------------
    def mark_dirty(self, symbol: str) -> None:
        with self._lock:
            if symbol in self._series:
                self._dirty.add(symbol)

    # ------------------------------------------------------------------
    def flush(self) -> None:
        """Persist all cached statistics to disk."""

        with self._lock:
            for symbol in self._series:
                self._dirty.add(symbol)
        self._flush_dirty()

    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        """Stop background worker and flush pending state."""

        self._stop_event.set()
        self._worker.join(timeout=1.0)
        self.flush()

    # ------------------------------------------------------------------
    def _run_worker(self) -> None:  # pragma: no cover - timing dependent
        while not self._stop_event.wait(self._flush_interval):
            self._flush_dirty()

    # ------------------------------------------------------------------
    def _flush_dirty(self) -> None:
        with self._lock:
            dirty = tuple(self._dirty)
            self._dirty.clear()
            snapshots = {symbol: list(series.points) for symbol, series in self._series.items() if symbol in dirty}

        for symbol, points in snapshots.items():
            self._persist(symbol, points)

    # ------------------------------------------------------------------
    def _persist(self, symbol: str, points: List[Dict[str, Any]]) -> None:
        if not points:
            return
        safe = _sanitize_symbol(symbol)
        path = self._base_dir / f"dom_stats_{safe}.json"
        tmp_path = path.with_suffix(".tmp")
        payload = {
            "symbol": symbol,
            "points": points,
            "persisted_at": datetime.now(timezone.utc).isoformat(),
        }
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        tmp_path.replace(path)

    # ------------------------------------------------------------------
    def _fallback_metrics(self, snapshot: DomSnapshot) -> Dict[str, Any]:
        best_bid = snapshot.bids[0] if snapshot.bids else None
        best_ask = snapshot.asks[0] if snapshot.asks else None
        total_bid_size = sum(level.size for level in snapshot.bids)
        total_ask_size = sum(level.size for level in snapshot.asks)
        mid_price = None
        spread = None
        if best_bid and best_ask:
            mid_price = float(best_bid.price + (best_ask.price - best_bid.price) / 2)
            spread = float(best_ask.price - best_bid.price)
        return {
            "symbol": snapshot.symbol,
            "timestamp": snapshot.received_at.isoformat(),
            "timestamp_ms": snapshot.received_at.timestamp() * 1000.0,
            "mid_price": mid_price,
            "spread": spread,
            "total_bid_size": float(total_bid_size),
            "total_ask_size": float(total_ask_size),
        }

    # ------------------------------------------------------------------
    def _empty_response(self, symbol: str) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "points": [],
            "summary": {
                "mid_price": {"min": None, "max": None, "avg": None},
                "spread": {"min": None, "max": None, "avg": None},
                "total_bid_size": {"min": None, "max": None, "avg": None},
                "total_ask_size": {"min": None, "max": None, "avg": None},
            },
            "meta": {
                "count": 0,
                "total_seen": 0,
                "offset": 0,
                "last_updated": None,
                "series_updated_at": None,
            },
        }


__all__ = ["DomStatsAggregator"]
