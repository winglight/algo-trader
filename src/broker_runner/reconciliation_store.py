"""Target-scoped Redis evidence for successful broker reconciliation."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Mapping

from ati_shared_sdk.redis_client.manager import RedisClientManager


class BrokerReconciliationStoreError(RuntimeError):
    """Raised when reconciliation evidence cannot be safely persisted."""


def reconciliation_evidence(
    snapshot: Mapping[str, Any], *, generation: int
) -> tuple[str, str, str, str]:
    target = str(snapshot.get("executionTargetId") or "").strip()
    if not target:
        raise BrokerReconciliationStoreError(
            "reconciliation snapshot is missing executionTargetId"
        )
    normalized_generation = int(generation)
    if normalized_generation < 1:
        raise BrokerReconciliationStoreError(
            "reconciliation generation must be a positive integer"
        )
    canonical_snapshot = json.dumps(
        dict(snapshot),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )
    snapshot_hash = hashlib.sha256(canonical_snapshot.encode("utf-8")).hexdigest()
    cursor = json.dumps(
        {
            "schemaVersion": "broker-reconciliation-cursor.v1",
            "executionTargetId": target,
            "generation": normalized_generation,
            "snapshotHash": snapshot_hash,
            "reconciledAtUtc": datetime.now(UTC).isoformat(),
            "counts": {
                "orderUpdates": len(snapshot.get("orderUpdates") or []),
                "fills": len(snapshot.get("fills") or []),
                "positions": len(snapshot.get("positions") or []),
                "balances": len(snapshot.get("balances") or []),
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    prefix = f"broker:reconciliation:{target}"
    return (
        f"{prefix}:cursor",
        cursor,
        f"{prefix}:generation",
        str(normalized_generation),
    )


class RedisBrokerReconciliationStore:
    def __init__(self, redis_manager: RedisClientManager) -> None:
        self._redis_manager = redis_manager

    async def record(self, snapshot: Mapping[str, Any], *, generation: int) -> None:
        cursor_key, cursor, generation_key, generation_value = reconciliation_evidence(
            snapshot, generation=generation
        )
        try:
            client = await self._redis_manager.get_client()
            async with client.pipeline(transaction=True) as pipeline:
                pipeline.set(generation_key, generation_value)
                pipeline.set(cursor_key, cursor)
                await pipeline.execute()
        except Exception as exc:
            raise BrokerReconciliationStoreError(
                "failed to persist broker reconciliation evidence"
            ) from exc
