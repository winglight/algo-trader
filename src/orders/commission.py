from __future__ import annotations

import os
from typing import Any

from .repository import OrderRepository


def _round2(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 2)


async def commission_sum(repo: OrderRepository, order_id: int) -> float | None:
    total = 0.0
    fills = await repo.list_fills_for_order(order_id)
    if not fills:
        return None
    for f in fills:
        if f.commission is None:
            continue
        try:
            total += float(f.commission)
        except Exception:
            continue
    return _round2(total) if total else None


def _rate_for(sec_type: str | None, exchange: str | None) -> float | None:
    stype = (sec_type or "").strip().upper()
    exch = (exchange or "").strip().upper()
    env_map = {
        "STK": os.environ.get("COMMISSION_RATE_STOCK"),
        "FUT": os.environ.get("COMMISSION_RATE_FUTURES"),
        "OPT": os.environ.get("COMMISSION_RATE_OPTIONS"),
    }
    value = env_map.get(stype)
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def estimate_commission(sec_type: str | None, quantity: float | None, exchange: str | None) -> float | None:
    rate = _rate_for(sec_type, exchange)
    if rate is None or quantity in (None, 0):
        return None
    return _round2(rate * float(quantity))

