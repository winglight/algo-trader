#!/usr/bin/env python
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from ati_shared_sdk.common.orders import OrderStatus
from src.orders.repository import OrderRepository


def _load_env_from_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        value = value.strip()
        if value and value[0] in {"'", '"'} and value[-1:] == value[0]:
            value = value[1:-1]
        os.environ[key] = value


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ensure_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def main() -> None:
    if not os.environ.get("MARIADB_URL"):
        _load_env_from_file(Path(".env"))

    settings = DatabaseSettings.from_env()
    engine = create_async_engine(settings)
    repo = OrderRepository(engine.session_factory(), settings.retry_policy)

    try:
        rows = await repo.fetch_all("SELECT DISTINCT order_id FROM order_fills")
        order_ids = [row.get("order_id") for row in rows if row.get("order_id") is not None]

        available = await repo._get_available_columns()
        tolerance = 1e-6
        updated = 0

        for order_id in order_ids:
            order = await repo.get_by_id(int(order_id))
            if order is None:
                continue
            aggregated = await repo.aggregate_fill_metrics(int(order_id))
            if not aggregated:
                continue

            updates: dict[str, Any] = {}
            commission = aggregated.get("costs_total")
            realized = aggregated.get("realized_pnl")
            last_fill = _ensure_aware(aggregated.get("last_fill_time"))
            filled_total = _float_or_none(aggregated.get("filled_quantity"))
            avg_price = _float_or_none(aggregated.get("avg_price"))
            quantity_total = _float_or_none(order.quantity)
            tolerance = 1e-6

            if "commission" in available and commission is not None:
                existing = _float_or_none(order.commission)
                candidate = _float_or_none(commission)
                if candidate is not None and (existing is None or abs(candidate - existing) > tolerance):
                    updates["commission"] = commission

            if "realized_pnl" in available and realized is not None:
                existing = _float_or_none(order.realized_pnl)
                candidate = _float_or_none(realized)
                if candidate is not None and (existing is None or abs(candidate - existing) > tolerance):
                    updates["realized_pnl"] = realized

            if "pnl" in available and realized is not None:
                existing = _float_or_none(order.pnl)
                candidate = _float_or_none(realized)
                if candidate is not None and (existing is None or abs(candidate - existing) > tolerance):
                    updates["pnl"] = realized

            if "executed_at" in available and last_fill is not None:
                executed_at = _ensure_aware(order.executed_at)
                if executed_at is None or executed_at < last_fill:
                    updates["executed_at"] = last_fill

            if "filled_quantity" in available and filled_total is not None:
                existing = _float_or_none(order.filled_quantity)
                if existing is None or abs(filled_total - existing) > tolerance:
                    updates["filled_quantity"] = filled_total

            if (
                "remaining_quantity" in available
                and quantity_total is not None
                and filled_total is not None
            ):
                remaining = max(quantity_total - filled_total, 0.0)
                existing = _float_or_none(order.remaining_quantity)
                if existing is None or abs(remaining - existing) > tolerance:
                    updates["remaining_quantity"] = remaining

            if "avg_fill_price" in available and avg_price is not None:
                existing = _float_or_none(order.avg_fill_price)
                if existing is None or abs(avg_price - existing) > tolerance:
                    updates["avg_fill_price"] = avg_price

            if "fill_price" in available and avg_price is not None:
                existing = _float_or_none(order.fill_price)
                if existing is None or abs(avg_price - existing) > tolerance:
                    updates["fill_price"] = avg_price

            if (
                "status" in available
                and filled_total is not None
                and filled_total > tolerance
                and quantity_total is not None
                and filled_total >= max(quantity_total - tolerance, 0.0)
                and order.status != OrderStatus.FILLED
            ):
                updates["status"] = OrderStatus.FILLED

            if updates:
                await repo.update_fields(int(order_id), updates)
                updated += 1

        print(f"Updated {updated} orders out of {len(order_ids)}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
