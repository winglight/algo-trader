"""Test helpers for maintaining the orders persistence schema."""

from __future__ import annotations

from collections.abc import Iterable

from src.orders.models import OrderRecord


_COLUMN_DEFINITIONS: dict[str, str] = {
    "command_id": "TEXT",
    "client_order_id": "TEXT",
    "ib_order_id": "TEXT",
    "ib_perm_id": "TEXT",
    "symbol": "TEXT NOT NULL",
    "action": "TEXT",
    "side": "TEXT",
    "quantity": "REAL",
    "order_type": "TEXT",
    "price": "REAL",
    "limit_price": "REAL",
    "stop_price": "REAL",
    "status": "TEXT NOT NULL",
    "executed_at": "TEXT",
    "order_timestamp": "TEXT",
    "fill_price": "REAL",
    "filled_quantity": "REAL",
    "remaining_quantity": "REAL",
    "avg_fill_price": "REAL",
    "order_source": "TEXT",
    "strategy": "TEXT",
    "strategy_name": "TEXT",
    "rule_id": "TEXT",
    "parent_order_id": "TEXT",
    "exchange": "TEXT",
    "sec_type": "TEXT",
    "notes": "TEXT",
    "commission": "REAL",
    "pnl": "REAL",
    "realized_pnl": "REAL",
    "unrealized_pnl": "REAL",
    "rejection_reason": "TEXT",
    "invoker": "TEXT",
    "invoker_type": "TEXT",
    "invoker_status": "TEXT",
    "invoker_price": "REAL",
    "account": "TEXT",
    "source": "TEXT",
    "raw_payload": "TEXT",
    "metrics_owner_id": "TEXT",
    "is_deleted": "INTEGER DEFAULT 0",
}


def _column_definition(column: str) -> str:
    try:
        return _COLUMN_DEFINITIONS[column]
    except KeyError as exc:  # pragma: no cover - guard for new columns
        raise KeyError(f"Missing SQL definition for orders column: {column}") from exc


def orders_schema_sql(*, table: str = "orders", extra_columns: Iterable[str] | None = None) -> str:
    """Build a CREATE TABLE statement aligned with ``OrderRecord``."""

    columns: list[str] = ["    id INTEGER PRIMARY KEY AUTOINCREMENT"]

    for _, column in OrderRecord._COLUMN_MAP.items():
        definition = _column_definition(column)
        columns.append(f"    {column} {definition}")

    columns.extend(
        [
            "    created_at TEXT DEFAULT (datetime('now'))",
            "    updated_at TEXT DEFAULT (datetime('now'))",
        ]
    )

    if extra_columns:
        for column in extra_columns:
            columns.append(column)

    body = ",\n".join(columns)
    return f"CREATE TABLE {table} (\n{body}\n)"


def order_fills_schema_sql(*, table: str = "order_fills") -> str:
    return (
        f"CREATE TABLE {table} (\n"
        "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
        "    order_id INTEGER NOT NULL,\n"
        "    exec_id TEXT NOT NULL UNIQUE,\n"
        "    fill_time TEXT,\n"
        "    quantity REAL,\n"
        "    price REAL,\n"
        "    commission REAL,\n"
        "    realized_pnl REAL,\n"
        "    currency TEXT\n"
        ")\n"
    )
