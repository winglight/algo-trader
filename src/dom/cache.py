"""Persistent DOM cache management."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any, Deque, Dict, Iterable

from .service import DomDepthUpdate, DomLevel, DomSnapshot

DEFAULT_RETENTION_DAYS = 7
DEFAULT_FLUSH_INTERVAL_SECONDS = 30


@dataclass(frozen=True)
class DomCacheHistory:
    """Container describing cached snapshots and derived metrics."""

    snapshots: tuple[DomSnapshot, ...]
    metrics: tuple[Dict[str, Any], ...]


class DomCacheManager:
    """Persist DOM snapshots and derived metrics with retention controls."""

    def __init__(
        self,
        *,
        base_dir: str | os.PathLike[str] = "data/dom_cache",
        retention: timedelta | None = None,
        retention_days: float | None = None,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL_SECONDS,
        max_snapshots: int | None = None,
    ) -> None:
        self._base_dir = Path(base_dir)
        self._base_dir.mkdir(parents=True, exist_ok=True)
        if retention is not None:
            self._retention = retention
        else:
            days = retention_days
            if days is None:
                env_value = os.getenv("DOM_CACHE_RETENTION_DAYS")
                if env_value:
                    try:
                        days = float(env_value)
                    except (TypeError, ValueError):
                        days = None
            if days is None:
                days = DEFAULT_RETENTION_DAYS
            self._retention = timedelta(days=max(days, 0.0))
        self._flush_interval = max(flush_interval, 1.0)
        self._max_snapshots = max_snapshots if max_snapshots and max_snapshots > 0 else None
        self._lock = Lock()
        self._snapshots: Dict[str, Deque[DomSnapshot]] = {}
        self._metrics: Dict[str, Deque[Dict[str, Any]]] = {}
        self._last_persist: Dict[str, float] = {}

    # ------------------------------------------------------------------
    def apply_update(self, update: DomDepthUpdate) -> DomSnapshot:
        """Apply a live depth update and return the consolidated snapshot."""

        snapshot = DomSnapshot(
            symbol=update.symbol,
            bids=update.bids,
            asks=update.asks,
            received_at=update.received_at,
            metadata=dict(update.metadata),
        )
        metrics = self._derive_metrics(snapshot)
        monotonic_now = time.monotonic()

        with self._lock:
            snapshots = self._snapshots.setdefault(snapshot.symbol, deque())
            metrics_series = self._metrics.setdefault(snapshot.symbol, deque())
            snapshots.append(snapshot)
            metrics_series.append(metrics)
            self._prune_locked(snapshot.symbol)
            if self._max_snapshots is not None:
                while len(snapshots) > self._max_snapshots:
                    snapshots.popleft()
                while len(metrics_series) > self._max_snapshots:
                    metrics_series.popleft()
            last_persist = self._last_persist.get(snapshot.symbol, 0.0)
            if monotonic_now - last_persist >= self._flush_interval:
                self._persist_symbol_locked(snapshot.symbol)
                self._last_persist[snapshot.symbol] = monotonic_now

        return snapshot

    # ------------------------------------------------------------------
    async def flush(self) -> None:
        """Persist all cached symbols to disk."""

        await asyncio.to_thread(self._flush_all_locked)

    # ------------------------------------------------------------------
    def get_history(
        self,
        symbol: str,
        *,
        limit: int | None = None,
        start_time: float | datetime | None = None,
        end_time: float | datetime | None = None,
        include_snapshots: bool = True,
        include_metrics: bool = True,
    ) -> DomCacheHistory:
        """Return cached history for *symbol* with optional filtering."""

        start_ms = self._normalise_time_filter(start_time)
        end_ms = self._normalise_time_filter(end_time)

        with self._lock:
            snapshot_series: Iterable[DomSnapshot]
            metric_series: Iterable[Dict[str, Any]]
            snapshot_series = tuple(self._snapshots.get(symbol, ()))
            metric_series = tuple(self._metrics.get(symbol, ()))

        metrics_list = list(metric_series)
        if start_ms is not None or end_ms is not None:
            metrics_list = [
                entry
                for entry in metrics_list
                if self._within_range_ms(entry, start_ms, end_ms)
            ]

        if limit is not None and limit > 0:
            metrics_list = metrics_list[-limit:]

        snapshots_list = list(snapshot_series)
        if start_ms is not None or end_ms is not None:
            start_dt = self._timestamp_ms_to_datetime(start_ms) if start_ms is not None else None
            end_dt = self._timestamp_ms_to_datetime(end_ms) if end_ms is not None else None
            snapshots_list = [
                snapshot
                for snapshot in snapshots_list
                if self._snapshot_within_range(snapshot, start_dt, end_dt)
            ]

        if limit is not None and limit > 0:
            snapshots_list = snapshots_list[-limit:]

        snapshots = tuple(snapshots_list) if include_snapshots else ()
        metrics = tuple(metrics_list) if include_metrics else ()
        return DomCacheHistory(snapshots=snapshots, metrics=metrics)

    # ------------------------------------------------------------------
    def get_latest_snapshot(self, symbol: str) -> DomSnapshot | None:
        with self._lock:
            snapshots = self._snapshots.get(symbol)
            if not snapshots:
                return None
            return snapshots[-1]

    # ------------------------------------------------------------------
    def get_latest_metrics(self, symbol: str) -> Dict[str, Any]:
        with self._lock:
            metrics = self._metrics.get(symbol)
            if not metrics:
                return {}
            return dict(metrics[-1])

    # ------------------------------------------------------------------
    def update_metric(
        self,
        symbol: str,
        *,
        signal_id: str | None = None,
        timestamp_ms: float | None = None,
        updates: Dict[str, Any] | None = None,
    ) -> bool:
        """Update a metric entry identified by signal id or timestamp."""

        if updates is None:
            return False

        with self._lock:
            metrics = self._metrics.get(symbol)
            if not metrics:
                return False
            target = None
            if signal_id is not None:
                for entry in reversed(metrics):
                    if str(entry.get("signal_id")) == str(signal_id):
                        target = entry
                        break
            if target is None and timestamp_ms is not None:
                try:
                    ts_candidate = float(timestamp_ms)
                except (TypeError, ValueError):
                    ts_candidate = None
                if ts_candidate is not None:
                    for entry in reversed(metrics):
                        ts_value = entry.get("timestamp_ms")
                        if ts_value is None:
                            continue
                        if abs(float(ts_value) - ts_candidate) <= 0.5:
                            target = entry
                            break
            if target is None:
                return False
            target.update(dict(updates))
            self._persist_symbol_locked(symbol)
            self._last_persist[symbol] = time.monotonic()
            return True

    # ------------------------------------------------------------------
    def _flush_all_locked(self) -> None:
        with self._lock:
            symbols = list(self._snapshots.keys())
        for symbol in symbols:
            with self._lock:
                if symbol not in self._snapshots:
                    continue
                self._persist_symbol_locked(symbol)
                self._last_persist[symbol] = time.monotonic()

    # ------------------------------------------------------------------
    def _persist_symbol_locked(self, symbol: str) -> None:
        snapshots = self._snapshots.get(symbol)
        metrics = self._metrics.get(symbol)
        if snapshots is None and metrics is None:
            return
        payload = {
            "snapshots": [self._serialize_snapshot(snapshot) for snapshot in snapshots or ()],
            "metrics": [dict(entry) for entry in metrics or ()],
        }
        path = self._file_path(symbol)
        tmp_path = path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        tmp_path.replace(path)

    # ------------------------------------------------------------------
    def _prune_locked(self, symbol: str) -> None:
        cutoff = datetime.now(timezone.utc) - self._retention
        snapshots = self._snapshots.get(symbol)
        metrics = self._metrics.get(symbol)
        if snapshots is not None:
            while snapshots and snapshots[0].received_at < cutoff:
                snapshots.popleft()
        if metrics is not None:
            while metrics and self._coerce_timestamp(metrics[0]) < cutoff:
                metrics.popleft()

    # ------------------------------------------------------------------
    def _derive_metrics(self, snapshot: DomSnapshot) -> Dict[str, Any]:
        best_bid = snapshot.bids[0] if snapshot.bids else None
        best_ask = snapshot.asks[0] if snapshot.asks else None
        total_bid_size = sum(level.size for level in snapshot.bids)
        total_ask_size = sum(level.size for level in snapshot.asks)
        mid_price: Decimal | None
        spread: Decimal | None
        if best_bid and best_ask:
            mid_price = (best_bid.price + best_ask.price) / Decimal("2")
            spread = best_ask.price - best_bid.price
        else:
            mid_price = None
            spread = None
        timestamp_ms = snapshot.received_at.timestamp() * 1000.0
        metrics: Dict[str, Any] = {
            "symbol": snapshot.symbol,
            "timestamp": snapshot.received_at.isoformat(),
            "timestamp_ms": timestamp_ms,
            "mid_price": self._decimal_to_float(mid_price),
            "spread": self._decimal_to_float(spread),
            "total_bid_size": self._decimal_to_float(total_bid_size),
            "total_ask_size": self._decimal_to_float(total_ask_size),
        }
        metrics.update(snapshot.metadata.get("metrics", {}))
        return metrics

    # ------------------------------------------------------------------
    def _decimal_to_float(self, value: Decimal | None) -> float | None:
        if value is None:
            return None
        return float(value)

    # ------------------------------------------------------------------
    def _sanitize_symbol(self, symbol: str) -> str:
        if not symbol:
            return "UNKNOWN"
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", symbol.upper())
        return safe or "UNKNOWN"

    # ------------------------------------------------------------------
    def _file_path(self, symbol: str) -> Path:
        safe = self._sanitize_symbol(symbol)
        return self._base_dir / f"dom_cache_{safe}.json"

    # ------------------------------------------------------------------
    def _serialize_snapshot(self, snapshot: DomSnapshot) -> Dict[str, Any]:
        return {
            "symbol": snapshot.symbol,
            "received_at": snapshot.received_at.isoformat(),
            "metadata": dict(snapshot.metadata),
            "bids": [self._serialize_level(level) for level in snapshot.bids],
            "asks": [self._serialize_level(level) for level in snapshot.asks],
        }

    # ------------------------------------------------------------------
    def _serialize_level(self, level: DomLevel) -> Dict[str, Any]:
        return {
            "price": str(level.price),
            "size": str(level.size),
        }

    # ------------------------------------------------------------------
    def _coerce_timestamp(self, entry: Dict[str, Any]) -> datetime:
        value = entry.get("timestamp")
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                parsed = None
            if parsed is not None:
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        ms_value = entry.get("timestamp_ms")
        if isinstance(ms_value, (int, float)):
            try:
                return datetime.fromtimestamp(float(ms_value) / 1000.0, tz=timezone.utc)
            except (ValueError, OSError):
                pass
        return datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    def _within_range_ms(
        self,
        entry: Dict[str, Any],
        start_ms: float | None,
        end_ms: float | None,
    ) -> bool:
        timestamp = self._coerce_timestamp(entry)
        if start_ms is not None:
            start_dt = self._timestamp_ms_to_datetime(start_ms)
            if start_dt and timestamp < start_dt:
                return False
        if end_ms is not None:
            end_dt = self._timestamp_ms_to_datetime(end_ms)
            if end_dt and timestamp > end_dt:
                return False
        return True

    # ------------------------------------------------------------------
    def _snapshot_within_range(
        self,
        snapshot: DomSnapshot,
        start_dt: datetime | None,
        end_dt: datetime | None,
    ) -> bool:
        if start_dt and snapshot.received_at < start_dt:
            return False
        if end_dt and snapshot.received_at > end_dt:
            return False
        return True

    # ------------------------------------------------------------------
    def _normalise_time_filter(
        self, value: float | datetime | None
    ) -> float | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            normalised = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return normalised.timestamp() * 1000.0
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except (TypeError, ValueError):
                try:
                    parsed = datetime.fromisoformat(value)
                except ValueError:
                    return None
                normalised = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
                return normalised.timestamp() * 1000.0
        return None

    # ------------------------------------------------------------------
    def _timestamp_ms_to_datetime(self, value: float | None) -> datetime | None:
        if value is None:
            return None
        try:
            return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None


__all__ = ["DomCacheHistory", "DomCacheManager"]
