"""Destructively reset Orders storage to the Phase 1 adapter-scoped schema.

This command is intentionally fail-closed. It never migrates historical orders and
will only write while a matching service-watchdog maintenance lease is active.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib import parse as urllib_parse

import httpx

from ati_shared_sdk.database import DatabaseSettings, create_async_engine


MAINTENANCE_SERVICES = [
    "strategy",
    "strategy-spec",
    "risk",
    "account",
    "orders",
    "broker-runner",
]
SYSTEM_DATABASES = {"information_schema", "mysql", "performance_schema", "sys"}
OLD_ORDER_COLUMNS = {"ib_order_id", "ib_perm_id", "ib_open_close"}
NEW_ORDER_COLUMNS = {"adapter_id", "adapter_order_id", "adapter_order_ref", "adapter_metadata"}
OLD_FILL_COLUMNS = {"exec_id"}
NEW_FILL_COLUMNS = {"adapter_id", "adapter_execution_id", "adapter_metadata"}


@dataclass(frozen=True, slots=True)
class SchemaStep:
    name: str
    sql: str


SCHEMA_STEPS: tuple[SchemaStep, ...] = (
    SchemaStep("drop_orders_ib_order_index", "ALTER TABLE orders DROP INDEX uq_orders_ib_order_id"),
    SchemaStep("drop_orders_ib_perm_index", "ALTER TABLE orders DROP INDEX uq_orders_ib_perm_id"),
    SchemaStep("drop_orders_ib_order_id", "ALTER TABLE orders DROP COLUMN ib_order_id"),
    SchemaStep("drop_orders_ib_perm_id", "ALTER TABLE orders DROP COLUMN ib_perm_id"),
    SchemaStep("drop_orders_ib_open_close", "ALTER TABLE orders DROP COLUMN ib_open_close"),
    SchemaStep("add_orders_adapter_id", "ALTER TABLE orders ADD COLUMN adapter_id VARCHAR(64) NOT NULL AFTER client_order_id"),
    SchemaStep("add_orders_adapter_order_id", "ALTER TABLE orders ADD COLUMN adapter_order_id VARCHAR(191) NULL AFTER adapter_id"),
    SchemaStep("add_orders_adapter_order_ref", "ALTER TABLE orders ADD COLUMN adapter_order_ref VARCHAR(191) NULL AFTER adapter_order_id"),
    SchemaStep("add_orders_adapter_metadata", "ALTER TABLE orders ADD COLUMN adapter_metadata JSON NOT NULL AFTER adapter_order_ref"),
    SchemaStep("add_orders_adapter_order_index", "ALTER TABLE orders ADD UNIQUE INDEX uq_orders_adapter_order (adapter_id, adapter_order_id)"),
    SchemaStep("add_orders_adapter_ref_index", "ALTER TABLE orders ADD UNIQUE INDEX uq_orders_adapter_ref (adapter_id, adapter_order_ref)"),
    SchemaStep("add_orders_adapter_created_index", "ALTER TABLE orders ADD INDEX idx_orders_adapter_created (adapter_id, created_at, id)"),
    SchemaStep("drop_fills_exec_index", "ALTER TABLE order_fills DROP INDEX uq_order_fills_exec"),
    SchemaStep("drop_fills_exec_id", "ALTER TABLE order_fills DROP COLUMN exec_id"),
    SchemaStep("add_fills_adapter_id", "ALTER TABLE order_fills ADD COLUMN adapter_id VARCHAR(64) NOT NULL AFTER order_id"),
    SchemaStep("add_fills_adapter_execution_id", "ALTER TABLE order_fills ADD COLUMN adapter_execution_id VARCHAR(191) NOT NULL AFTER adapter_id"),
    SchemaStep("add_fills_adapter_metadata", "ALTER TABLE order_fills ADD COLUMN adapter_metadata JSON NOT NULL AFTER adapter_execution_id"),
    SchemaStep("add_fills_adapter_exec_index", "ALTER TABLE order_fills ADD UNIQUE INDEX uq_order_fills_adapter_exec (adapter_id, adapter_execution_id)"),
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_dsn(candidate: str | None) -> str:
    if candidate and candidate.strip():
        return candidate.strip()
    for key in ("MARIADB_URL", "DATABASE_URL"):
        value = os.getenv(key)
        if value and value.strip():
            return value.strip()
    raise RuntimeError("database DSN is required via --dsn or MARIADB_URL")


def database_name_from_dsn(dsn: str) -> str:
    parsed = urllib_parse.urlparse(dsn)
    return urllib_parse.unquote(parsed.path.lstrip("/")).strip()


def validate_confirmation(*, confirmed: bool, expected_database: str, dsn: str) -> str:
    actual = database_name_from_dsn(dsn)
    if not confirmed:
        raise RuntimeError("--confirm-delete-order-history is required for writes")
    if not expected_database.strip() or expected_database.strip().lower() in SYSTEM_DATABASES:
        raise RuntimeError("--expected-database must name a non-system database")
    if actual != expected_database.strip():
        raise RuntimeError(f"database mismatch: expected {expected_database.strip()!r}, connected DSN names {actual!r}")
    return actual


class AuditLog:
    def __init__(self, path: Path, reset_run_id: str) -> None:
        self.path = path
        self.reset_run_id = reset_run_id

    def write(self, event: str, **details: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "reset_run_id": self.reset_run_id,
            "event": event,
            "timestamp": _utc_now().isoformat(),
            **details,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


async def _watchdog_status(url: str, token: str, reset_run_id: str) -> Mapping[str, Any]:
    if not url.strip() or not token.strip():
        raise RuntimeError("SERVICE_WATCHDOG_URL and SERVICE_WATCHDOG_MAINTENANCE_TOKEN are required")
    headers = {"X-Watchdog-Maintenance-Token": token}
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(url.rstrip("/") + "/watchdog/actions/maintenance/status", headers=headers)
    if response.status_code != 200:
        raise RuntimeError(f"watchdog maintenance status failed with HTTP {response.status_code}")
    payload = response.json()
    if not isinstance(payload, Mapping):
        raise RuntimeError("watchdog maintenance status returned an invalid payload")
    if payload.get("status") != "active" or payload.get("reset_run_id") != reset_run_id:
        raise RuntimeError("matching active watchdog maintenance lease is required")
    if payload.get("services") != MAINTENANCE_SERVICES:
        raise RuntimeError("maintenance lease service set does not match Phase 1")
    preflight = payload.get("preflight")
    if not isinstance(preflight, Mapping) or not preflight.get("verified_at"):
        raise RuntimeError("maintenance lease does not contain verified trading-state preflight")
    return payload


async def _columns(session: Any, database: str, table: str) -> set[str]:
    result = await session.execute(
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = :database AND TABLE_NAME = :table",
        {"database": database, "table": table},
    )
    return {str(row[0]) for row in result.fetchall()}


async def _indexes(session: Any, database: str, table: str) -> set[str]:
    result = await session.execute(
        "SELECT DISTINCT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS WHERE TABLE_SCHEMA = :database AND TABLE_NAME = :table",
        {"database": database, "table": table},
    )
    return {str(row[0]) for row in result.fetchall()}


async def _count(session: Any, table: str, where: str = "1=1") -> int:
    result = await session.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}")
    row = result.fetchone()
    return int(row[0] if row else 0)


async def _step_needed(session: Any, database: str, step: SchemaStep) -> bool:
    order_columns = await _columns(session, database, "orders")
    fill_columns = await _columns(session, database, "order_fills")
    order_indexes = await _indexes(session, database, "orders")
    fill_indexes = await _indexes(session, database, "order_fills")
    mapping = {
        "drop_orders_ib_order_index": "uq_orders_ib_order_id" in order_indexes,
        "drop_orders_ib_perm_index": "uq_orders_ib_perm_id" in order_indexes,
        "drop_orders_ib_order_id": "ib_order_id" in order_columns,
        "drop_orders_ib_perm_id": "ib_perm_id" in order_columns,
        "drop_orders_ib_open_close": "ib_open_close" in order_columns,
        "add_orders_adapter_id": "adapter_id" not in order_columns,
        "add_orders_adapter_order_id": "adapter_order_id" not in order_columns,
        "add_orders_adapter_order_ref": "adapter_order_ref" not in order_columns,
        "add_orders_adapter_metadata": "adapter_metadata" not in order_columns,
        "add_orders_adapter_order_index": "uq_orders_adapter_order" not in order_indexes,
        "add_orders_adapter_ref_index": "uq_orders_adapter_ref" not in order_indexes,
        "add_orders_adapter_created_index": "idx_orders_adapter_created" not in order_indexes,
        "drop_fills_exec_index": "uq_order_fills_exec" in fill_indexes,
        "drop_fills_exec_id": "exec_id" in fill_columns,
        "add_fills_adapter_id": "adapter_id" not in fill_columns,
        "add_fills_adapter_execution_id": "adapter_execution_id" not in fill_columns,
        "add_fills_adapter_metadata": "adapter_metadata" not in fill_columns,
        "add_fills_adapter_exec_index": "uq_order_fills_adapter_exec" not in fill_indexes,
    }
    return mapping[step.name]


async def _verify_schema(session: Any, database: str) -> None:
    order_columns = await _columns(session, database, "orders")
    fill_columns = await _columns(session, database, "order_fills")
    order_indexes = await _indexes(session, database, "orders")
    fill_indexes = await _indexes(session, database, "order_fills")
    if order_columns & OLD_ORDER_COLUMNS or fill_columns & OLD_FILL_COLUMNS:
        raise RuntimeError("legacy adapter columns remain after reset")
    if not NEW_ORDER_COLUMNS.issubset(order_columns) or not NEW_FILL_COLUMNS.issubset(fill_columns):
        raise RuntimeError("required adapter columns are missing after reset")
    if not {"uq_orders_adapter_order", "uq_orders_adapter_ref", "idx_orders_adapter_created"}.issubset(order_indexes):
        raise RuntimeError("required adapter order indexes are missing")
    if "uq_order_fills_adapter_exec" not in fill_indexes:
        raise RuntimeError("required adapter fill index is missing")
    if await _count(session, "orders") or await _count(session, "order_fills"):
        raise RuntimeError("orders and order_fills must be empty after reset")


async def _reset(args: argparse.Namespace) -> str | None:
    dsn = _resolve_dsn(args.dsn)
    database = database_name_from_dsn(dsn)
    if not database or database.lower() in SYSTEM_DATABASES:
        raise RuntimeError("DSN must select a non-system database")
    reset_run_id = args.reset_run_id
    audit = AuditLog(Path(args.audit_log), reset_run_id)
    audit.write("started", dry_run=not args.confirm_delete_order_history, database=database)

    if not args.confirm_delete_order_history:
        audit.write("dry_run_complete", steps=[step.name for step in SCHEMA_STEPS])
        print(json.dumps({"dry_run": True, "database": database, "reset_run_id": reset_run_id, "steps": [step.name for step in SCHEMA_STEPS]}, indent=2))
        return None

    validate_confirmation(
        confirmed=True,
        expected_database=args.expected_database,
        dsn=dsn,
    )
    await _watchdog_status(args.watchdog_url, args.maintenance_token, reset_run_id)
    engine = create_async_engine(DatabaseSettings(dsn=dsn))
    lock_name = f"algo_trader_phase1_orders_{database}"[:64]
    try:
        async with engine.begin() as session:
            lock_result = await session.execute("SELECT GET_LOCK(:name, 0)", {"name": lock_name})
            lock_row = lock_result.fetchone()
            if not lock_row or int(lock_row[0] or 0) != 1:
                raise RuntimeError("could not acquire MariaDB reset lock")
            current_result = await session.execute("SELECT DATABASE()")
            current_row = current_result.fetchone()
            if not current_row or str(current_row[0]) != database:
                raise RuntimeError("connected database changed during reset")
            if await _count(session, "strategy_deployments", "LOWER(status) = 'running'"):
                raise RuntimeError("running Strategy Spec deployments block reset")
            if await _count(session, "orders", "status IN ('PendingSubmit','Submitted','PreSubmitted')"):
                raise RuntimeError("active local orders block reset")

            audit.write("data_cleanup_started")
            await session.execute("UPDATE news_trade_execution SET order_id = NULL WHERE order_id IS NOT NULL")
            await session.execute("UPDATE position_groups SET entry_order_id = NULL, exit_order_id = NULL WHERE entry_order_id IS NOT NULL OR exit_order_id IS NOT NULL")
            await session.execute("UPDATE spec_runtime_events SET order_id = NULL WHERE order_id IS NOT NULL")
            await session.execute("DELETE FROM order_fills")
            await session.execute("DELETE FROM orders")
            audit.write("data_cleanup_completed")

            for step in SCHEMA_STEPS:
                if not await _step_needed(session, database, step):
                    audit.write("schema_step_skipped", step=step.name)
                    continue
                audit.write("schema_step_started", step=step.name)
                await session.execute(step.sql)
                audit.write("schema_step_completed", step=step.name)
            await _verify_schema(session, database)
            await session.execute("SELECT RELEASE_LOCK(:name)", {"name": lock_name})
    finally:
        await engine.dispose()

    verification_token = hmac.new(
        args.maintenance_token.encode("utf-8"),
        f"phase1-schema-verified:{reset_run_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    audit.write("schema_verified")
    print(json.dumps({"dry_run": False, "database": database, "reset_run_id": reset_run_id, "schema_verification_token": verification_token}, indent=2))
    return verification_token


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", help="MariaDB DSN; defaults to MARIADB_URL")
    parser.add_argument("--expected-database", default="", help="Exact database name required for destructive execution")
    parser.add_argument("--confirm-delete-order-history", action="store_true")
    parser.add_argument("--reset-run-id", default=f"phase1-{_utc_now().strftime('%Y%m%dT%H%M%SZ')}")
    parser.add_argument("--watchdog-url", default=os.getenv("SERVICE_WATCHDOG_URL", ""))
    parser.add_argument("--maintenance-token", default=os.getenv("SERVICE_WATCHDOG_MAINTENANCE_TOKEN", ""), help=argparse.SUPPRESS)
    parser.add_argument("--audit-log", default="logs/phase1_order_schema_reset.jsonl")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        asyncio.run(_reset(args))
    except Exception as exc:
        print(f"reset blocked: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
