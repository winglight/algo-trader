from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from src.database.engine import create_async_engine
from src.database.session import create_session_factory
from src.orders.repository import OrderRepository


async def backfill_metrics() -> None:
    from src.server.config import DatabaseSettings

    settings = DatabaseSettings()
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)
    repo = OrderRepository(session_factory)

    candidates = await repo.list_orders_missing_trade_metrics()
    print(f"[backfill] candidates: {len(candidates)}")
    for order in candidates:
        if order.id is None:
            continue
        aggregated = await repo.aggregate_fill_metrics(order.id)
        if not aggregated:
            continue
        updates: dict[str, Any] = {}
        filled_total = aggregated.get("filled_quantity")
        if filled_total is not None:
            updates["filled_quantity"] = filled_total
            if order.quantity is not None:
                try:
                    remaining_candidate = max(float(order.quantity) - float(filled_total), 0.0)
                except (TypeError, ValueError):
                    remaining_candidate = None
                if remaining_candidate is not None:
                    updates["remaining_quantity"] = remaining_candidate
        avg_price = aggregated.get("avg_price")
        if avg_price is not None:
            updates["avg_fill_price"] = avg_price
            updates["fill_price"] = avg_price
        commission_total = aggregated.get("costs_total") or aggregated.get("commission")
        if commission_total is not None:
            updates["commission"] = commission_total
        realized_total = aggregated.get("realized_pnl")
        if realized_total is not None:
            updates["realized_pnl"] = realized_total
            updates["pnl"] = realized_total
        last_fill_time = aggregated.get("last_fill_time")
        if isinstance(last_fill_time, datetime):
            if last_fill_time.tzinfo is None:
                last_fill_time = last_fill_time.replace(tzinfo=timezone.utc)
            existing_exec = order.executed_at
            if existing_exec is None or existing_exec < last_fill_time:
                updates["executed_at"] = last_fill_time
        if updates:
            await repo.update_fields(order.id, updates)
            print(f"[backfill] order_id={order.id} updated")
        realized_net = None
        if commission_total is not None and realized_total is not None:
            try:
                realized_net = float(realized_total) - float(commission_total)
            except Exception:
                realized_net = None
        print(
            f"[reconcile] order_id={order.id} filled={filled_total} avg_price={avg_price} costs_total={commission_total} realized_gross={realized_total} realized_net={realized_net}"
        )

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(backfill_metrics())
