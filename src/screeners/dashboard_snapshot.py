"""Coalesced, versioned dashboard projections, never browser polling.

The loader is the same persisted candidate read model used by REST. It does
not read the bounded runtime trace or start market-data subscriptions.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

LOGGER = logging.getLogger(__name__)
SCHEMA = "screener.dashboard-snapshot.v1"
EVENT = "screener.dashboard.snapshot"
MAX_PUSH_BYTES = 512 * 1024


def _json_default(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError("screener_dashboard_snapshot_not_json")


class DashboardSnapshotPublisher:
    def __init__(
        self,
        load: Callable[[str], Awaitable[dict[str, Any]]],
        publish: Callable[[str, str], Awaitable[Any]] | None,
        *,
        debounce_seconds: float = 0.05,
        max_push_bytes: int = MAX_PUSH_BYTES,
    ) -> None:
        self.load = load
        self.publish = publish
        self.stream_id = uuid4().hex
        self.stream_started_at = datetime.now(timezone.utc).isoformat()
        self.debounce_seconds = debounce_seconds
        self.max_push_bytes = max_push_bytes
        self._sequences: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pending: set[str] = set()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._reads: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._semaphore = asyncio.Semaphore(4)
        self._closed = False

    async def snapshot(self, screener_id: str) -> dict[str, Any]:
        # REST recovery and pushes share one sequence/lock, so an in-flight old
        # push cannot overwrite a newer recovery response (or vice versa).
        async with self._locks.setdefault(screener_id, asyncio.Lock()):
            async with self._semaphore:
                item = await self.load(screener_id)
            definition = item.get("definition") if isinstance(item, Mapping) else None
            if not isinstance(definition, Mapping) or definition.get("id") != screener_id:
                raise ValueError("screener_dashboard_snapshot_invalid")
            # SQL runtime rows include date/datetime values. Normalize once so
            # HTTP recovery and Redis carry precisely the same JSON contract.
            item = json.loads(json.dumps(item, default=_json_default, allow_nan=False))
            self._sequences[screener_id] = self._sequences.get(screener_id, 0) + 1
            return {
                "schemaVersion": SCHEMA,
                "eventType": EVENT,
                "screenerId": screener_id,
                "streamId": self.stream_id,
                "streamStartedAt": self.stream_started_at,
                "sequence": self._sequences[screener_id],
                "generatedAt": datetime.now(timezone.utc).isoformat(),
                "snapshot": True,
                "complete": True,
                "payload": item,
            }

    async def read(self, screener_id: str) -> dict[str, Any]:
        task = self._reads.get(screener_id)
        if task is None:
            task = asyncio.create_task(self.snapshot(screener_id))
            self._reads[screener_id] = task

            def finished(completed: asyncio.Task[dict[str, Any]]) -> None:
                if self._reads.get(screener_id) is completed:
                    self._reads.pop(screener_id)
                if not completed.cancelled():
                    completed.exception()

            task.add_done_callback(finished)
        return await asyncio.shield(task)

    def notify(self, screener_id: str) -> None:
        if self._closed or self.publish is None:
            return
        self._pending.add(screener_id)
        if screener_id not in self._tasks:
            self._tasks[screener_id] = asyncio.create_task(
                self._run(screener_id), name=f"screener-dashboard:{screener_id}"
            )

    async def _run(self, screener_id: str) -> None:
        try:
            while screener_id in self._pending and not self._closed:
                # One trailing read per changed screener, not per symbol or
                # viewer. Changes during the read cause one further snapshot.
                await asyncio.sleep(self.debounce_seconds)
                self._pending.discard(screener_id)
                try:
                    envelope = await self.snapshot(screener_id)
                    encoded = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
                    if len(encoded.encode("utf-8")) > self.max_push_bytes:
                        envelope = {key: value for key, value in envelope.items() if key != "payload"}
                        envelope.update(complete=False, reason="snapshot_too_large")
                        encoded = json.dumps(envelope, separators=(",", ":"))
                    assert self.publish is not None
                    # Reuse the existing licensed Screeners gateway topic.
                    await self.publish(f"screeners:runtime:{screener_id}:events", encoded)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Do not log candidate fields, service URLs or account values.
                    LOGGER.warning("Screener dashboard snapshot unavailable")
                    assert self.publish is not None
                    try:
                        await self.publish(
                            f"screeners:runtime:{screener_id}:events",
                            json.dumps({
                                "schemaVersion": SCHEMA, "eventType": EVENT,
                                "screenerId": screener_id, "streamId": self.stream_id,
                                "streamStartedAt": self.stream_started_at,
                                "complete": False, "reason": "snapshot_unavailable",
                            }),
                        )
                    except Exception:
                        LOGGER.warning("Screener dashboard invalidation unavailable")
        finally:
            self._tasks.pop(screener_id, None)

    async def close(self) -> None:
        self._closed = True
        self._pending.clear()
        tasks = (*self._tasks.values(), *self._reads.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._reads.clear()


def latest_candidate_page(page: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve the dashboard's saved/latest-qualifying-cycle projection.

This is explicitly the first 100-row page, not all historical candidates.
The REST page's hasMore/total metadata remains available to open history.
"""
    rows = list(page.get("items") or [])
    latest_cycle_id = rows[0].get("cycle_id") if rows else None
    latest = [row for row in rows if row.get("cycle_id") == latest_cycle_id]
    return {
        **page,
        "items": latest,
        "candidateCount": len(latest),
        "cycleId": str(latest_cycle_id) if latest_cycle_id is not None else None,
        "cycleAt": rows[0].get("cycle_at") if rows else None,
    }
