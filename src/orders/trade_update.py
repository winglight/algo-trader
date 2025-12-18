"""Data structures representing broker order updates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

__all__ = ["TradeUpdate"]


@dataclass(slots=True)
class TradeUpdate:
    """Incoming trade update emitted by the IB gateway."""

    ib_order_id: str | int | None
    status: str | None = None
    filled: float | None = None
    remaining: float | None = None
    avg_fill_price: float | None = None
    last_fill_price: float | None = None
    last_fill_quantity: float | None = None
    commission: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    rejection_reason: str | None = None
    event_time: datetime | None = None
    message: Mapping[str, Any] | None = None
    client_order_id: str | None = None
    metrics_only: bool = False
    suppress_retry: bool = False
