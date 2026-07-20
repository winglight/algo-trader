from __future__ import annotations

import asyncio
import time
from typing import Any

from src.server.orders_stream import OrdersSnapshotBroadcaster


class _Hub:
    def __init__(self) -> None:
        self.broadcasts: list[tuple[str, Any]] = []

    def has_subscribers(self, _topic: str) -> bool:
        return True

    async def broadcast(self, topic: str, payload: Any) -> None:
        self.broadcasts.append((topic, payload))


def test_snapshot_refresh_inside_minimum_interval_is_delayed_not_dropped() -> None:
    async def _run() -> None:
        hub = _Hub()
        broadcaster = OrdersSnapshotBroadcaster(
            redis_manager=object(),  # type: ignore[arg-type]
            hub=hub,  # type: ignore[arg-type]
            order_client=object(),  # type: ignore[arg-type]
            min_refresh_interval=0.05,
        )
        broadcaster._snapshot_cache = {"orders": [{"id": "old"}]}
        broadcaster._snapshot_cached_at = time.monotonic()
        refresh_calls: list[float] = []

        async def _fresh_snapshot(_filters: dict[str, Any]) -> dict[str, Any]:
            refresh_calls.append(time.monotonic())
            return {"orders": [{"id": "new", "commission": 1.25, "pnl": 4.5}]}

        broadcaster._get_snapshot_payload = _fresh_snapshot  # type: ignore[method-assign]
        started_at = time.monotonic()

        await broadcaster._publish_snapshot({})

        assert len(refresh_calls) == 1
        assert refresh_calls[0] - started_at >= 0.04
        assert hub.broadcasts == [
            (
                "orders.snapshot",
                {"orders": [{"id": "new", "commission": 1.25, "pnl": 4.5}]},
            )
        ]

    asyncio.run(_run())
