from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ..database import BaseRepository
from .models import OrderQuery, OrderRecord, OrderSource, OrderStatus


class OrderRepository(BaseRepository):
    """Data access object handling persistence for orders."""

    _DEFAULT_SORT = "ORDER BY created_at DESC, id DESC"

    async def create(self, order: OrderRecord) -> OrderRecord:
        columns, values = order.to_insert_columns()
        if "symbol" not in columns or not str(order.symbol).strip():
            raise ValueError("symbol is required for order persistence")
        if "status" not in columns:
            columns.append("status")
            values.append(order.status.value)
        sql = f"INSERT INTO orders ({', '.join(columns)}) VALUES ({', '.join(['?'] * len(columns))})"
        async with self.session_factory() as session:
            await session.execute(sql, values)
            row = await self._fetch_inserted_row(session)
        if row is None:
            raise RuntimeError("Failed to fetch created order")
        return OrderRecord.from_row(row)

    async def get_by_id(self, order_id: int) -> OrderRecord | None:
        row = await self.fetch_one("SELECT * FROM orders WHERE id = ?", (order_id,))
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def get_by_command_id(self, command_id: str) -> OrderRecord | None:
        row = await self.fetch_one("SELECT * FROM orders WHERE command_id = ?", (command_id,))
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def get_by_ib_order_id(self, ib_order_id: str) -> OrderRecord | None:
        row = await self.fetch_one("SELECT * FROM orders WHERE ib_order_id = ?", (ib_order_id,))
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def get_by_client_order_id(self, client_order_id: str) -> OrderRecord | None:
        row = await self.fetch_one(
            "SELECT * FROM orders WHERE client_order_id = ?",
            (client_order_id,),
        )
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def list(self, query: OrderQuery) -> list[OrderRecord]:
        where_sql, params = self._build_filters(query)
        sql = "SELECT * FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        sql += f" {self._DEFAULT_SORT} LIMIT ? OFFSET ?"
        params.append(query.normalized_limit())
        params.append(max(query.offset, 0))
        rows = await self.fetch_all(sql, params)
        return [OrderRecord.from_row(row) for row in rows]

    async def count(self, query: OrderQuery) -> int:
        where_sql, params = self._build_filters(query)
        sql = "SELECT COUNT(*) AS total FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        row = await self.fetch_one(sql, params)
        if row is None:
            return 0
        if isinstance(row, Mapping):
            total = row.get("total", 0)
        else:
            total = row[0]
        return int(total or 0)

    async def update_fields(self, order_id: int, fields: Mapping[str, Any]) -> OrderRecord | None:
        assignments: list[str] = []
        values: list[Any] = []
        for column, value in fields.items():
            if column == "status" and isinstance(value, OrderStatus):
                value = value.value
            elif column == "order_source" and isinstance(value, OrderSource):
                value = value.value
            elif column == "raw_payload" and isinstance(value, Mapping):
                value = json.dumps(value)
            elif isinstance(value, datetime):
                value = self._format_datetime(value)
            elif column == "is_deleted":
                value = int(bool(value))
            assignments.append(f"{column} = ?")
            values.append(value)
        if not assignments:
            return await self.get_by_id(order_id)
        # Ensure updated_at is refreshed for SQLite deployments lacking ON UPDATE support.
        assignments.append("updated_at = ?")
        values.append(self._format_datetime(datetime.now(timezone.utc)))
        values.append(order_id)
        sql = f"UPDATE orders SET {', '.join(assignments)} WHERE id = ?"
        await self.execute(sql, values)
        return await self.get_by_id(order_id)

    async def mark_deleted(self, order_ids: Sequence[int]) -> None:
        if not order_ids:
            return
        placeholders = ", ".join(["?"] * len(order_ids))
        now = self._format_datetime(datetime.now(timezone.utc))
        params: list[Any] = [now, *order_ids]
        await self.execute(
            f"UPDATE orders SET is_deleted = 1, updated_at = ? WHERE id IN ({placeholders})",
            params,
        )

    async def list_open_orders(self) -> list[OrderRecord]:
        active_statuses = [
            OrderStatus.PENDING_SUBMIT.value,
            OrderStatus.PRESUBMITTED.value,
            OrderStatus.SUBMITTED.value,
        ]
        placeholders = ", ".join(["?"] * len(active_statuses))
        sql = (
            "SELECT * FROM orders "
            "WHERE is_deleted = 0 AND status IN (" + placeholders + ") "
            f"{self._DEFAULT_SORT}"
        )
        rows = await self.fetch_all(sql, active_statuses)
        return [OrderRecord.from_row(row) for row in rows]

    def _build_filters(self, query: OrderQuery) -> tuple[str, list[Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if not query.include_deleted:
            conditions.append("is_deleted = 0")
        if query.symbol:
            conditions.append("symbol = ?")
            params.append(query.symbol)
        if query.statuses:
            placeholders = ", ".join(["?"] * len(query.statuses))
            conditions.append(f"status IN ({placeholders})")
            params.extend([status.value for status in query.statuses])
        if query.strategy:
            conditions.append("strategy = ?")
            params.append(query.strategy)
        if query.order_source:
            conditions.append("order_source = ?")
            params.append(query.order_source.value)
        if query.rule_id:
            conditions.append("rule_id = ?")
            params.append(query.rule_id)
        if query.account:
            conditions.append("account = ?")
            params.append(query.account)
        if query.created_from:
            conditions.append("created_at >= ?")
            params.append(self._format_datetime(query.created_from))
        if query.created_to:
            conditions.append("created_at <= ?")
            params.append(self._format_datetime(query.created_to))
        where_sql = " AND ".join(conditions)
        return where_sql, params

    @staticmethod
    def _format_datetime(value: datetime) -> str:
        if value.tzinfo is None:
            dt = value
        else:
            dt = value.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M:%S")

    async def _fetch_inserted_row(self, session) -> Mapping[str, Any] | None:
        """Retrieve the most recently inserted order using the provided session."""

        # Try SQLite first (``last_insert_rowid``) and fall back to MariaDB's
        # ``LAST_INSERT_ID`` when running in production.
        for sql in ("SELECT last_insert_rowid() AS inserted_id", "SELECT LAST_INSERT_ID() AS inserted_id"):
            try:
                result = await session.execute(sql)
            except Exception:  # pragma: no cover - backend specific
                continue
            row = result.fetchone()
            if row is None:
                continue
            inserted_id = row["inserted_id"] if isinstance(row, Mapping) else row[0]
            if inserted_id in (None, 0):
                continue
            result = await session.execute(
                "SELECT * FROM orders WHERE id = ?",
                (int(inserted_id),),
            )
            record = result.fetchone()
            if record is not None:
                return record

        # Fallback for unexpected backends: fetch the latest record.
        result = await session.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1")
        return result.fetchone()


__all__ = ["OrderRepository"]
