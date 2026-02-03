"""Database repository for news trade executions."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from src.database.repository import BaseRepository
from src.database.settings import RetryPolicy

__all__ = ["NewsTradeExecutionRepository"]


class NewsTradeExecutionRepository(BaseRepository):
    """Persist news trade execution records."""

    def __init__(self, session_factory, retry_policy: RetryPolicy | None = None) -> None:
        super().__init__(session_factory, retry_policy)

    async def record_execution(
        self,
        *,
        signal_id: str,
        status: str,
        order_id: int | None,
        reason: str | None,
        filled_qty: float | None,
        filled_price: float | None,
        created_at: datetime | None = None,
    ) -> None:
        created_at_value = _serialize_datetime(created_at or datetime.now(timezone.utc))
        await self.execute(
            (
                "INSERT INTO news_trade_execution "
                "(signal_id, status, order_id, reason, filled_qty, filled_price, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)"
            ),
            [
                signal_id,
                status,
                order_id,
                reason,
                filled_qty,
                filled_price,
                created_at_value,
            ],
        )


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
