"""Monitoring helpers that aggregate runtime metrics for the strategy service."""

from __future__ import annotations

from collections import defaultdict
import logging
from threading import Lock
from typing import Any, Mapping

__all__ = ["StrategyServiceMonitor"]


LOGGER = logging.getLogger(__name__)


class StrategyServiceMonitor:
    """Collect runtime telemetry for schedulers, IB calls and child cleanup."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._scheduler_totals: dict[str, Any] = {
            "total": 0,
            "failures": 0,
            "duration_total": 0.0,
            "max_duration": 0.0,
        }
        self._scheduler_reasons: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"total": 0, "failures": 0, "duration_total": 0.0, "max_duration": 0.0}
        )
        self._ib_calls: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"total": 0, "failures": 0, "latency_total": 0.0, "max_latency": 0.0}
        )
        self._child_reclaims: dict[str, Any] = {
            "total": 0,
            "failures": 0,
            "duration_total": 0.0,
            "max_duration": 0.0,
        }

    # ------------------------------------------------------------------
    def record_scheduler_tick(
        self,
        strategy_id: str,
        *,
        reason: str,
        duration: float,
        success: bool,
        failure_reason: str | None = None,
    ) -> None:
        """Record the outcome of a scheduler tick."""

        rounded_duration = max(0.0, float(duration))
        with self._lock:
            self._scheduler_totals["total"] += 1
            self._scheduler_totals["duration_total"] += rounded_duration
            self._scheduler_totals["max_duration"] = max(
                self._scheduler_totals["max_duration"], rounded_duration
            )
            bucket = self._scheduler_reasons[reason]
            bucket["total"] += 1
            bucket["duration_total"] += rounded_duration
            bucket["max_duration"] = max(bucket["max_duration"], rounded_duration)
            if not success:
                self._scheduler_totals["failures"] += 1
                bucket["failures"] += 1

        log_payload = {
            "event": "strategy.scheduler.tick",
            "strategy_id": strategy_id,
            "reason": reason,
            "duration_seconds": round(rounded_duration, 6),
            "success": success,
        }
        if failure_reason:
            log_payload["failure_reason"] = failure_reason
        LOGGER.log(logging.INFO if success else logging.WARNING, log_payload["event"], extra=log_payload)

    # ------------------------------------------------------------------
    def record_ib_call(
        self,
        operation: str,
        *,
        duration: float,
        success: bool,
        error: str | None = None,
    ) -> None:
        """Record latency information for an IB API request."""

        rounded_duration = max(0.0, float(duration))
        with self._lock:
            bucket = self._ib_calls[operation]
            bucket["total"] += 1
            bucket["latency_total"] += rounded_duration
            bucket["max_latency"] = max(bucket["max_latency"], rounded_duration)
            if not success:
                bucket["failures"] += 1

        log_payload = {
            "event": "ib.api.call",
            "operation": operation,
            "duration_seconds": round(rounded_duration, 6),
            "success": success,
        }
        if error:
            log_payload["error"] = error
        LOGGER.log(logging.INFO if success else logging.WARNING, log_payload["event"], extra=log_payload)

    # ------------------------------------------------------------------
    def record_child_reclaim(
        self,
        child_id: str,
        *,
        duration: float,
        success: bool,
        reason: str | None = None,
    ) -> None:
        """Record the time spent shutting down a child strategy."""

        rounded_duration = max(0.0, float(duration))
        with self._lock:
            self._child_reclaims["total"] += 1
            self._child_reclaims["duration_total"] += rounded_duration
            self._child_reclaims["max_duration"] = max(
                self._child_reclaims["max_duration"], rounded_duration
            )
            if not success:
                self._child_reclaims["failures"] += 1

        log_payload = {
            "event": "strategy.child.reclaim",
            "child_id": child_id,
            "duration_seconds": round(rounded_duration, 6),
            "success": success,
        }
        if reason:
            log_payload["reason"] = reason
        LOGGER.log(logging.INFO if success else logging.WARNING, log_payload["event"], extra=log_payload)

    # ------------------------------------------------------------------
    def snapshot(self) -> Mapping[str, Any]:
        """Return a copy of the aggregated metrics."""

        with self._lock:
            scheduler = {
                "total": self._scheduler_totals["total"],
                "failures": self._scheduler_totals["failures"],
                "max_duration": self._scheduler_totals["max_duration"],
                "average_duration": (
                    self._scheduler_totals["duration_total"] / self._scheduler_totals["total"]
                    if self._scheduler_totals["total"]
                    else 0.0
                ),
                "by_reason": {},
            }
            for reason, bucket in self._scheduler_reasons.items():
                scheduler["by_reason"][reason] = {
                    "total": bucket["total"],
                    "failures": bucket["failures"],
                    "max_duration": bucket["max_duration"],
                    "average_duration": bucket["duration_total"] / bucket["total"] if bucket["total"] else 0.0,
                }

            ib_calls: dict[str, Any] = {}
            for operation, bucket in self._ib_calls.items():
                ib_calls[operation] = {
                    "total": bucket["total"],
                    "failures": bucket["failures"],
                    "max_latency": bucket["max_latency"],
                    "average_latency": bucket["latency_total"] / bucket["total"] if bucket["total"] else 0.0,
                }

            child = {
                "total": self._child_reclaims["total"],
                "failures": self._child_reclaims["failures"],
                "max_duration": self._child_reclaims["max_duration"],
                "average_duration": (
                    self._child_reclaims["duration_total"] / self._child_reclaims["total"]
                    if self._child_reclaims["total"]
                    else 0.0
                ),
            }

        return {
            "scheduler": scheduler,
            "ib_calls": ib_calls,
            "child_reclaims": child,
        }
