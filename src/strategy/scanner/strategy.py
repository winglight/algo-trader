"""Scanner strategy runtime methods.

This module provides the minimal runtime surface expected by tests and routes
that interact with a scanner parent strategy. It focuses on orchestrating a
single scan cycle, updating a runtime snapshot, and synchronising child
strategies based on scan selections.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ..base import BaseStrategy
from .models import ScannerSelection, ScannerSubscriptionSpec

__all__ = ["ScannerStrategy"]


class ScannerStrategy(BaseStrategy, StrategyTemplate):
    """Parent strategy that runs an IB scanner and manages children.

    The class is intentionally lightweight. Tests use its bound methods on a
    harness object that mirrors the attributes used below. Therefore the
    implementation avoids relying on a strict constructor and instead uses
    duck-typed attributes on ``self``.
    """

    # ------------------------------------------------------------------
    async def run_scan(
        self,
        *,
        reason: str | None = None,
        triggered_at: object | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Execute a single scan and synchronise child strategies.

        - Fetches selections via ``ib_scanner_client`` and ``scanner_spec``.
        - Limits candidates to ``selection_limit``.
        - Attempts to sync children; records error state if that fails.
        - Updates and publishes a runtime snapshot payload via
          ``performance_service``.
        """

        # Acquire or create a per-scan lock to avoid concurrent runs
        scan_lock: asyncio.Lock = getattr(self, "_scan_lock", asyncio.Lock())
        setattr(self, "_scan_lock", scan_lock)
        async with scan_lock:
            # Skip work if strategy isn't active
            if not getattr(self, "active", False):
                return

            client = getattr(self, "ib_scanner_client", None)
            spec: ScannerSubscriptionSpec | None = getattr(self, "scanner_spec", None)
            if client is None or spec is None:
                return

            # Fetch all selections then apply local selection limit
            selections: list[ScannerSelection] = list(await client.fetch_once(spec))
            total_candidates = len(selections)
            limit: int = int(getattr(self, "selection_limit", total_candidates) or total_candidates)
            limited: list[ScannerSelection] = selections[: max(0, limit)]

            # Attempt to synchronise children
            status: str = "ok"
            last_error: str | None = None
            try:
                await self._sync_children(limited, metadata=metadata)
            except Exception as exc:
                status = "error"
                last_error = f"child sync failed: {exc}"

            # Build scanner snapshot payload
            last_run_iso = self._normalise_timestamp(triggered_at) or self._current_time_iso()
            snapshot_scanner: dict[str, Any] = {
                "status": status,
                "trigger_reason": reason,
                "last_run": last_run_iso,
                "metadata": dict(metadata or {}),
                "total_candidates": total_candidates,
                "selections": [entry.serialize() for entry in limited],
            }
            if last_error is not None:
                snapshot_scanner["last_error"] = last_error

            # Preserve core configuration fields if present
            for key in ("child_strategy_type", "max_children", "selection_limit"):
                if hasattr(self, key):
                    snapshot_scanner.setdefault(key, getattr(self, key))

            # Update and publish snapshot
            payload = self._update_snapshot(snapshot_scanner)
            await self._publish_snapshot(payload)

    # ------------------------------------------------------------------
    def _normalise_timestamp(self, value: object | None) -> str | None:
        """Coerce ``value`` to an ISO-8601 string with ``Z`` if possible.

        - If a string is provided, return it unchanged (tests expect pass-through).
        - If a datetime is provided, convert to UTC and format.
        - If a numeric epoch is provided, interpret as seconds.
        - Otherwise, return ``None``.
        """

        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            return text or None
        if isinstance(value, datetime):
            dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            iso = dt.astimezone(timezone.utc).isoformat()
            return iso.replace("+00:00", "Z")
        try:
            # numeric epochs
            epoch = float(value)  # type: ignore[arg-type]
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z")
        except Exception:
            return None

    # ------------------------------------------------------------------
    def _update_snapshot(self, scanner_payload: Mapping[str, Any]) -> dict[str, Any]:
        """Update the in-memory runtime snapshot and return the full payload."""

        # Initialise runtime snapshot if missing
        base = getattr(self, "_runtime_snapshot", None)
        if not isinstance(base, dict):
            base = {}
            setattr(self, "_runtime_snapshot", base)

        # Ensure a nested scanner section exists and update it
        scanner_section = base.get("scanner")
        if not isinstance(scanner_section, dict):
            scanner_section = {}
            base["scanner"] = scanner_section
        scanner_section.update(dict(scanner_payload))

        # Return a copy suitable for publishing
        return {"scanner": dict(scanner_section)}

    # ------------------------------------------------------------------
    async def _sync_children(
        self, selections: Sequence[ScannerSelection], *, metadata: Mapping[str, Any] | None = None
    ) -> None:
        """Bridge to child controller to reconcile children with selections."""

        controller = getattr(self, "child_controller", None)
        if controller is None:
            return
        await controller.sync_children(self, list(selections), metadata=metadata)

    # ------------------------------------------------------------------
    def _strategy_identifier(self) -> str:
        """Resolve the identifier used for publishing runtime snapshots."""

        identifier = getattr(self, "identifier", None)
        if isinstance(identifier, str) and identifier.strip():
            return identifier
        name = getattr(self, "name", None)
        return str(name) if name is not None else "scanner"

    # ------------------------------------------------------------------
    async def _publish_snapshot(self, payload: Mapping[str, Any]) -> None:
        """Publish the snapshot via the performance service if available."""

        service = getattr(self, "performance_service", None)
        if service is None:
            return
        await service.publish_runtime_snapshot(self._strategy_identifier(), dict(payload))

    # ------------------------------------------------------------------
    @staticmethod
    def _current_time_iso() -> str:
        dt = datetime.now(timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")