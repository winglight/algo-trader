from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, List, Mapping, Sequence

import asyncio
import logging
from ati_shared_sdk.common.accounting.performance import VERSION as PERFORMANCE_VERSION
from ati_shared_sdk.common.accounting.rounding import MoneyRoundingPolicy
from ati_shared_sdk.common.market_data.equity_calendar import NEW_YORK
from ati_shared_sdk.common.schemas import FundingLedgerEntryV1, canonical_decimal_string
from enum import Enum
from pathlib import Path

from sqlalchemy.exc import DBAPIError, IntegrityError
from algo_trader_broker_sdk.metadata import validate_adapter_metadata

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.database import BaseRepository
from ati_shared_sdk.database.initialization import split_sql_statements
from .models import (
    OrderFillRecord,
    FundingLedgerRecord,
    OrderQuery,
    OrderRecord,
    OrderSource,
    OrderStatus,
    OrderType,
    TradeLogRecord,
    TradeLogType,
    PositionEffect,
)


def _is_missing_table(error: DBAPIError | sqlite3.OperationalError) -> bool:
    cause = error.orig if isinstance(error, DBAPIError) else error
    return bool(cause.args and cause.args[0] == 1146) or (
        isinstance(cause, sqlite3.OperationalError) and str(cause).startswith("no such table:")
    )


class OrderRepository(BaseRepository):
    """Data access object handling persistence for orders."""

    def add_change_listener(self, callback):
        if not hasattr(self, '_change_listeners'):
            self._change_listeners = []
        self._change_listeners.append(callback)

    def _record_changed(self, order_id):
        for callback in getattr(self, '_change_listeners', ()):
            callback(order_id)
        signals = getattr(self, 'signals', None)
        if signals is not None:
            signals.notify('orders.cash.record', str(order_id))

    def _fill_changed(self, fill, *, timestamp_changed=False):
        if fill is None:
            return
        # Ownership and daily metrics share the committed native execution
        # ledger. Wake it before any order-status or delivery callbacks run.
        cache = getattr(self, 'daily_metrics_cache', None)
        if cache is not None:
            cache.notify(set())
        signals = getattr(self, 'signals', None)
        if signals is None:
            return
        extensions = (fill.adapter_metadata or {}).get('extensions')
        accounting = extensions.get('accounting') if isinstance(extensions, Mapping) else None
        if not isinstance(accounting, Mapping) or accounting.get('performanceVersion') != PERFORMANCE_VERSION:
            return
        if timestamp_changed or fill.fill_time is None:
            signals.notify('orders.portfolio.month', '*')
            return
        stamp = fill.fill_time
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        signals.notify('orders.portfolio.month', stamp.astimezone(NEW_YORK).date().replace(day=1).isoformat())

    async def deactivate_unidentified(self, order_id, *, cutoff):
        # Legacy databases may not have durable exit flags. Never weaken the
        # atomic predicates or infer an entry from missing persisted evidence.
        available = await self._get_available_columns()
        missing = {"reduce_only", "position_effect"} - available
        if missing:
            self._LOGGER.warning(
                "Unidentified order retained: exit protection columns unavailable "
                "| order_id=%s missing=%s",
                order_id, ",".join(sorted(missing)),
            )
            return await self.get_by_id(order_id)
        reason = 'Auto-inactive: zombie order (no broker ID)'
        crypto_fence = (
            "AND JSON_EXTRACT(raw_payload, '$.metadata.cryptoStrategyMarket') IS NULL"
            if "raw_payload" in available else ""
        )
        async with self.session_factory() as session:
            result = await session.execute(
                f"""UPDATE orders SET status = ?, rejection_reason = ?, updated_at = ?
                WHERE id = ? AND status IN (?, ?) AND created_at <= ?
                AND (adapter_order_id IS NULL OR adapter_order_id = '')
                AND COALESCE(filled_quantity, 0) = 0 AND is_deleted = 0
                AND COALESCE(reduce_only, 0) = 0
                AND COALESCE(position_effect, '') NOT IN ('CLOSE', 'REDUCE')
                {crypto_fence}""",
                (OrderStatus.INACTIVE.value, reason, self._format_datetime(datetime.now(timezone.utc)),order_id,
                 OrderStatus.SUBMITTED.value,OrderStatus.PENDING_SUBMIT.value,self._format_datetime(cutoff)))
            if getattr(result,'rowcount',0):
                session.after_commit(lambda:self._record_changed(order_id))
        return await self.get_by_id(order_id)

    _DEFAULT_SORT = "ORDER BY created_at DESC, id DESC"
    _LOGGER = logging.getLogger(__name__)
    _JSON_ORDER_COLUMNS = {
        "adapter_metadata",
        "raw_payload",
        "entry_order_links",
        "entry_strategy_ids",
        "entry_strategy_names",
    }
    _LIST_COLUMNS = (
        "id",
        "created_at",
        "updated_at",
        "command_id",
        "spec_exit_key",
        "spec_exit_dispatch_state",
        "order_id",
        "client_order_id",
        "adapter_id",
        "adapter_order_id",
        "adapter_order_ref",
        "adapter_metadata",
        "instrument_id",
        "asset_class",
        "venue",
        "execution_target_id",
        "broker_order_id",
        "broker_permanent_id",
        "broker_native_status",
        "quantity_decimal",
        "price_decimal",
        "parent_order_id",
        "account",
        "symbol",
        "side",
        "status",
        "quantity",
        "filled_quantity",
        "remaining_quantity",
        "order_type",
        "price",
        "limit_price",
        "stop_price",
        "avg_fill_price",
        "fill_price",
        "commission",
        "pnl",
        "realized_pnl",
        "unrealized_pnl",
        "rejection_reason",
        "executed_at",
        "order_timestamp",
        "order_source",
        "source",
        "strategy",
        "strategy_name",
        "rule_id",
        "position_effect",
        "decision_trace_id",
        "sim_run_id",
        "exec_plan_id",
        "workflow_id",
        "spec_hash",
        "package_id",
        "package_version_id",
        "deployment_id",
        "position_group_id",
        "metrics_owner_id",
        "notes",
        "exchange",
        "sec_type",
        "currency",
        "local_symbol",
        "primary_exchange",
        "trading_class",
        "contract_fingerprint",
        "position_side",
        "position_opened_at",
        "entry_order_links",
        "intent_id",
        "order_spec_id",
        "signal_node_id",
        "ee_rule_id",
        "intent_type",
        "correlation_id",
        "pricing_policy",
        "pricing_trace_json",
        "is_deleted",
    )
    _HISTORY_COLUMNS = (
        "id", "created_at", "updated_at", "order_id", "client_order_id", "adapter_id", "adapter_order_id",
        "adapter_order_ref", "account", "symbol", "side", "status", "quantity", "filled_quantity",
        "remaining_quantity", "order_type", "price", "limit_price", "stop_price", "avg_fill_price", "fill_price",
        "commission", "pnl", "realized_pnl", "executed_at", "order_source", "source", "strategy", "strategy_name",
        "deployment_id", "parent_order_id", "rule_id", "position_effect", "position_opened_at", "entry_order_links",
        "contract_fingerprint", "instrument_id", "local_symbol", "sec_type", "notes",
    )
    _PNL_CALENDAR_COLUMNS = (
        "id",
        "created_at",
        "updated_at",
        "command_id",
        "parent_order_id",
        "symbol",
        "side",
        "quantity",
        "filled_quantity",
        "status",
        "price",
        "limit_price",
        "stop_price",
        "avg_fill_price",
        "fill_price",
        "executed_at",
        "order_timestamp",
        "strategy",
        "strategy_name",
        "position_effect",
        "exchange",
        "sec_type",
        "local_symbol",
        "trading_class",
        "contract_fingerprint",
        "position_side",
        "position_opened_at",
        "entry_strategy_ids",
        "entry_strategy_names",
        "pnl",
        "realized_pnl",
        "raw_payload",
        "is_deleted",
    )

    async def validate_adapter_schema(self) -> None:
        """Fail startup when the destructive Phase 1 schema reset was not applied."""

        order_columns = await self._get_available_columns()
        fill_columns = await self._get_fill_table_columns()
        required_orders = {
            "adapter_id",
            "adapter_order_id",
            "adapter_order_ref",
            "adapter_metadata",
            "instrument_id",
            "asset_class",
            "venue",
            "execution_target_id",
            "broker_order_id",
            "broker_permanent_id",
            "broker_native_status",
            "quantity_decimal",
            "price_decimal",
            "position_effect",
        }
        required_fills = {
            "adapter_id",
            "adapter_execution_id",
            "adapter_metadata",
        }
        forbidden_orders = {"ib_order_id", "ib_perm_id", "ib_open_close"}
        forbidden_fills = {"exec_id"}
        missing_orders = sorted(required_orders.difference(order_columns))
        missing_fills = sorted(required_fills.difference(fill_columns))
        legacy_orders = sorted(forbidden_orders.intersection(order_columns))
        legacy_fills = sorted(forbidden_fills.intersection(fill_columns))
        if missing_orders or missing_fills or legacy_orders or legacy_fills:
            raise RuntimeError(
                "orders adapter schema mismatch; run the approved reset tool "
                f"(missing_orders={missing_orders}, missing_fills={missing_fills}, "
                f"legacy_orders={legacy_orders}, legacy_fills={legacy_fills})"
            )

    async def get_spec_deployment_daily_metrics(
        self, deployment_id: int, *, start_at: datetime, end_at: datetime
    ) -> dict[str, float | int]:
        metrics = await self.list_spec_deployment_daily_metrics(
            [deployment_id], start_at=start_at, end_at=end_at
        )
        return {key: val for key, val in metrics[0].items() if key != "deployment_id"} if metrics else {"daily_pnl": 0.0, "daily_trades": 0}

    async def list_spec_deployment_daily_metrics(
        self, deployment_ids: Sequence[int], *, start_at: datetime, end_at: datetime
    ) -> list[dict[str, float | int]]:
        from src.orders.performance_service import PerformanceScopeError
        identifiers = sorted({int(item) for item in deployment_ids if int(item) > 0})
        if not identifiers:
            return []
        cache = getattr(self, "daily_metrics_cache", None)
        if cache is None:
            raise PerformanceScopeError("DAILY_METRICS_NOT_READY")
        return await cache.read(identifiers, start_at=start_at, end_at=end_at)

    def __init__(
        self,
        session_factory,
        retry_policy=None,
    ) -> None:
        super().__init__(session_factory, retry_policy)
        self._orders_columns: set[str] | None = None
        self._columns_lock = asyncio.Lock()
        self._spec_exit_unique_indexes: set[str] = set()
        self._crypto_strategy_schema_ready = False

    async def upsert_funding_entry(
        self, entry: FundingLedgerEntryV1 | Mapping[str, Any]
    ) -> FundingLedgerRecord:
        validated = (
            entry
            if isinstance(entry, FundingLedgerEntryV1)
            else FundingLedgerEntryV1.model_validate(entry)
        )
        payload = validated.model_dump(by_alias=False, mode="python")
        columns = (
            "funding_entry_id",
            "broker_ledger_id",
            "account_id",
            "execution_target_id",
            "instrument_id",
            "position_group_id",
            "signed_contracts_decimal",
            "mark_notional_decimal",
            "funding_rate_decimal",
            "amount_decimal",
            "currency",
            "source",
            "event_time",
            "available_at",
            "reconciled_at",
        )
        values = [payload.get(column) for column in columns]
        for index, column in enumerate(columns):
            if column.endswith("_time") or column.endswith("_at"):
                raw = values[index]
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                values[index] = self._format_datetime(parsed)
        assignments = ", ".join(
            f"{column} = VALUES({column})"
            for column in columns
            if column not in {"execution_target_id", "broker_ledger_id"}
        )
        sql = (
            f"INSERT INTO funding_ledger ({', '.join(columns)}) "
            f"VALUES ({', '.join(['?'] * len(columns))}) "
            f"ON DUPLICATE KEY UPDATE {assignments}"
        )
        async with self.session_factory() as session:
            await session.execute(sql, values)
        row = await self.fetch_one(
            "SELECT * FROM funding_ledger WHERE execution_target_id = ? AND broker_ledger_id = ?",
            (validated.execution_target_id, validated.broker_ledger_id),
        )
        if row is None:
            raise RuntimeError("Failed to read persisted funding ledger entry")
        return FundingLedgerRecord.from_row(row)

    async def list_funding_entries(
        self,
        *,
        execution_target_id: str,
        instrument_id: str | None = None,
    ) -> list[FundingLedgerRecord]:
        sql = "SELECT * FROM funding_ledger WHERE execution_target_id = ?"
        params: list[Any] = [execution_target_id]
        if instrument_id:
            sql += " AND instrument_id = ?"
            params.append(instrument_id)
        sql += " ORDER BY event_time ASC, id ASC"
        return [
            FundingLedgerRecord.from_row(row)
            for row in await self.fetch_all(sql, params)
        ]

    @staticmethod
    def _metadata_identity_value(metadata: Any, *keys: str) -> Any:
        if not isinstance(metadata, Mapping):
            return None
        candidates: list[Mapping[str, Any]] = [metadata]
        for container_name in ("native", "extensions", "diagnostics"):
            container = metadata.get(container_name)
            if isinstance(container, Mapping):
                candidates.append(container)
                broker_v2 = container.get("brokerV2") or container.get("broker_v2")
                if isinstance(broker_v2, Mapping):
                    candidates.append(broker_v2)
        for candidate in candidates:
            for key in keys:
                value = candidate.get(key)
                if value not in (None, ""):
                    return value
        return None

    @staticmethod
    def _asset_class_from_sec_type(value: Any) -> str | None:
        normalized = str(value or "").strip().upper()
        if not normalized:
            return None
        return {
            "STK": "EQUITY",
            "EQUITY": "EQUITY",
            "FUT": "FUTURE",
            "FUTURE": "FUTURE",
            "OPT": "OPTION",
            "OPTION": "OPTION",
            "CRYPTO": "CRYPTO_SPOT",
            "CRYPTO_SPOT": "CRYPTO_SPOT",
            "CRYPTO_PERPETUAL": "CRYPTO_PERPETUAL",
        }.get(normalized, normalized)

    @staticmethod
    def _canonical_legacy_decimal(value: Any) -> str:
        if isinstance(value, float):
            value = Decimal(str(value))
        return canonical_decimal_string(value)

    @classmethod
    def _hydrate_broker_neutral_fields(cls, fields: dict[str, Any]) -> None:
        metadata = fields.get("adapter_metadata")

        def set_from_alias(target: str, *aliases: str) -> None:
            if fields.get(target) not in (None, ""):
                return
            value = cls._metadata_identity_value(metadata, *aliases)
            if value not in (None, ""):
                fields[target] = str(value).strip()

        set_from_alias("instrument_id", "instrumentId", "instrument_id")
        set_from_alias("execution_target_id", "executionTargetId", "execution_target_id")
        set_from_alias("broker_order_id", "brokerOrderId", "broker_order_id")
        set_from_alias("broker_permanent_id", "brokerPermanentId", "broker_permanent_id")
        set_from_alias("broker_native_status", "brokerNativeStatus", "broker_native_status")
        set_from_alias("asset_class", "assetClass", "asset_class")
        set_from_alias("venue", "venue")

        if "adapter_order_id" in fields and fields.get("broker_order_id") in (None, ""):
            fields["broker_order_id"] = fields.get("adapter_order_id")
        if "adapter_order_ref" in fields and fields.get("broker_permanent_id") in (None, ""):
            fields["broker_permanent_id"] = fields.get("adapter_order_ref")
        if fields.get("venue") in (None, "") and fields.get("exchange") not in (None, ""):
            fields["venue"] = str(fields["exchange"]).strip().upper()
        if fields.get("asset_class") in (None, "") and fields.get("sec_type") not in (None, ""):
            fields["asset_class"] = cls._asset_class_from_sec_type(fields["sec_type"])
        if "status" in fields and fields.get("broker_native_status") in (None, ""):
            status = fields.get("status")
            fields["broker_native_status"] = (
                status.value if isinstance(status, Enum) else str(status)
            )

        if "quantity" in fields and fields.get("quantity_decimal") in (None, ""):
            quantity = fields.get("quantity")
            if quantity is not None:
                fields["quantity_decimal"] = cls._canonical_legacy_decimal(quantity)
        if fields.get("price_decimal") in (None, ""):
            for key in ("limit_price", "price"):
                if key in fields and fields.get(key) is not None:
                    fields["price_decimal"] = cls._canonical_legacy_decimal(fields[key])
                    break

    @classmethod
    def _hydrate_broker_neutral_order(cls, order: OrderRecord) -> None:
        fields = {
            field_name: getattr(order, field_name)
            for field_name in OrderRecord._COLUMN_MAP
        }
        cls._hydrate_broker_neutral_fields(fields)
        for field_name in (
            "instrument_id",
            "asset_class",
            "venue",
            "execution_target_id",
            "broker_order_id",
            "broker_permanent_id",
            "broker_native_status",
            "quantity_decimal",
            "price_decimal",
        ):
            setattr(order, field_name, fields.get(field_name))

    async def create(self, order: OrderRecord) -> OrderRecord:
        if order.spec_exit_key is not None:
            await self.validate_spec_exit_admission_schema()
            if order.spec_exit_dispatch_state != "PREPARED":
                raise ValueError("spec exit rows must be created PREPARED")
        order.adapter_id = self._normalise_identifier(order.adapter_id) or ""
        if not order.adapter_id:
            raise ValueError("adapter_id is required for order persistence")
        order.adapter_metadata = validate_adapter_metadata(order.adapter_metadata)
        self._hydrate_broker_neutral_order(order)
        columns, values = self._build_order_insert_columns(order)
        available = await self._get_available_columns()
        metadata = (order.raw_payload or {}).get("metadata") or {}
        if metadata.get("cryptoStrategyMarket") is not None and not self._crypto_strategy_schema_ready:
            raise RuntimeError("crypto_strategy_idempotency_schema_unavailable")
        if order.spec_exit_key and not {"spec_exit_key", "spec_exit_dispatch_state"}.issubset(available):
            raise RuntimeError("spec_exit_admission_schema_unavailable")

        if "symbol" not in available:
            raise ValueError("orders table is missing required column 'symbol'")
        if "status" not in available:
            raise ValueError("orders table is missing required column 'status'")
        if "symbol" not in columns or not str(order.symbol).strip():
            raise ValueError("symbol is required for order persistence")
        if "status" not in columns and "status" in available:
            columns.append("status")
            values.append(order.status.value)

        filtered_columns: List[str] = []
        filtered_values: List[Any] = []
        for column, value in zip(columns, values):
            if column in available:
                filtered_columns.append(column)
                filtered_values.append(value)
        if not filtered_columns:
            raise ValueError("no persistable fields for orders table")

        now_utc = self._format_datetime(datetime.now(timezone.utc))
        if "created_at" in available and "created_at" not in filtered_columns:
            filtered_columns.append("created_at")
            filtered_values.append(now_utc)
        if "updated_at" in available and "updated_at" not in filtered_columns:
            filtered_columns.append("updated_at")
            filtered_values.append(now_utc)

        placeholders = ", ".join(["?"] * len(filtered_columns))
        sql = f"INSERT INTO orders ({', '.join(filtered_columns)}) VALUES ({placeholders})"
        
        delays = self._retry_policy.delays() or [0.0]
        attempt = 0
        while True:
            try:
                async with self.session_factory() as session:
                    await session.execute(sql, filtered_values)
                    row = await self._fetch_inserted_row(session)
                    if row is not None:
                        session.after_commit(lambda order_id=row['id']:self._record_changed(order_id))
                break
            except Exception as exc:
                if order.spec_exit_key and self._is_spec_exit_key_conflict(exc):
                    existing = await self.get_by_spec_exit_key(order.spec_exit_key)
                    if existing is not None:
                        return existing
                    raise
                delay = delays[min(attempt, len(delays) - 1)]
                attempt += 1
                if attempt >= len(delays):
                    raise
                if delay:
                    await asyncio.sleep(delay)

        if row is None:
            raise RuntimeError("Failed to fetch created order")
        return OrderRecord.from_row(row)

    def _build_order_insert_columns(self, order: OrderRecord | Mapping[str, Any]) -> tuple[List[str], List[Any]]:
        builder = getattr(order, "to_insert_columns", None)
        if callable(builder):
            return builder()

        payload: Mapping[str, Any] | None = None
        if isinstance(order, Mapping):
            payload = order
        else:
            dumper = getattr(order, "model_dump", None)
            if callable(dumper):
                payload = dumper()
            else:
                as_dict = getattr(order, "as_dict", None)
                if callable(as_dict):
                    payload = as_dict()
        if payload is None:
            raise AttributeError("OrderRecord payload cannot be serialized for insertion")


        columns: List[str] = []
        values: List[Any] = []
        for field_name, column in OrderRecord._COLUMN_MAP.items():
            value = payload.get(field_name)
            if value is None:
                continue
            if isinstance(value, Enum):
                value = value.value
            elif isinstance(value, datetime):
                value = self._format_datetime(value)
            elif field_name in self._JSON_ORDER_COLUMNS and isinstance(value, (Mapping, list, tuple)):
                value = json.dumps(value)
            elif field_name == "is_deleted":
                value = int(bool(value))
            columns.append(column)
            values.append(value)
        return columns, values

    async def get_by_id(self, order_id: int) -> OrderRecord | None:
        row = await self.fetch_one("SELECT * FROM orders WHERE id = ?", (order_id,))
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def get_by_command_id(self, command_id: str) -> OrderRecord | None:
        columns = await self._get_available_columns()
        if "command_id" not in columns:
            return None
        row = await self.fetch_one("SELECT * FROM orders WHERE command_id = ?", (command_id,))
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def validate_spec_exit_admission_schema(self) -> None:
        """Fail closed only for spec exits unless their durable admission exists.

        Do not use the generic column-introspection fallback: inferred columns
        cannot establish either nullable legacy compatibility or uniqueness.
        """
        required = {"spec_exit_key", "spec_exit_dispatch_state"}
        try:
            columns = await self.fetch_all("PRAGMA table_info(orders)")
        except Exception:
            columns = []
        if columns:
            by_name = {row.get("name"): row for row in columns}
            if not required.issubset(by_name) or any(
                by_name[name].get("notnull") for name in required
            ):
                raise RuntimeError("spec_exit_admission_schema_unavailable")
            indexes = await self.fetch_all("PRAGMA index_list(orders)")
            for index in indexes:
                if not index.get("unique") or index.get("partial"):
                    continue
                name = str(index.get("name") or "").replace("'", "''")
                details = await self.fetch_all(f"PRAGMA index_info('{name}')")
                if len(details) == 1 and details[0].get("name") == "spec_exit_key":
                    self._orders_columns = set(by_name)
                    self._spec_exit_unique_indexes = {str(index["name"])}
                    return
        else:
            columns = await self.fetch_all("SHOW COLUMNS FROM orders")
            by_name = {row.get("Field", row.get("field")): row for row in columns}
            if not required.issubset(by_name) or any(
                str(by_name[name].get("Null", by_name[name].get("null"))).upper() != "YES"
                for name in required
            ):
                raise RuntimeError("spec_exit_admission_schema_unavailable")
            indexes = await self.fetch_all("SHOW INDEX FROM orders")
            grouped: dict[str, list[Mapping[str, Any]]] = {}
            for index in indexes:
                grouped.setdefault(str(index.get("Key_name")), []).append(index)
            for details in grouped.values():
                if (len(details) == 1 and int(details[0].get("Non_unique", 1)) == 0
                        and details[0].get("Column_name") == "spec_exit_key"
                        and details[0].get("Sub_part") is None):
                    self._orders_columns = set(by_name)
                    self._spec_exit_unique_indexes = {str(details[0]["Key_name"])}
                    return
        raise RuntimeError("spec_exit_admission_unique_index_unavailable")

    def _is_spec_exit_key_conflict(self, exc: BaseException) -> bool:
        if not isinstance(exc, (IntegrityError, sqlite3.IntegrityError)):
            return False
        message = str(getattr(exc, "orig", exc)).lower()
        verified_index = any(
            f"'{name.lower()}'" in message or f".{name.lower()}'" in message
            for name in self._spec_exit_unique_indexes
        )
        return (verified_index and "duplicate" in message) or (
            "unique constraint failed: orders.spec_exit_key" in message
        )

    async def get_by_spec_exit_key(self, key: str) -> OrderRecord | None:
        row = await self.fetch_one("SELECT * FROM orders WHERE spec_exit_key = ?", (key,))
        return OrderRecord.from_row(row) if row is not None else None

    async def claim_spec_exit_dispatch(self, order: OrderRecord) -> bool:
        """Commit admitted quantity and dispatch ownership in one CAS.

        An unacknowledged commit must never be treated as permission to send.
        The caller can read the same durable row, but cannot blindly redispatch.
        """
        async with self.session_factory() as session:
            result = await session.execute(
                "UPDATE orders SET spec_exit_dispatch_state = 'DISPATCHING', "
                "status = ?, rejection_reason = NULL, "
                "quantity = ?, quantity_decimal = ?, remaining_quantity = ?, updated_at = ? "
                "WHERE id = ? AND spec_exit_key = ? AND spec_exit_dispatch_state = 'PREPARED' "
                "AND status IN (?, ?) AND COALESCE(filled_quantity, 0) = 0 "
                "AND adapter_order_id IS NULL AND adapter_order_ref IS NULL "
                "AND broker_order_id IS NULL AND broker_permanent_id IS NULL "
                "AND executed_at IS NULL AND is_deleted = 0",
                (OrderStatus.PENDING_SUBMIT.value, order.quantity, order.quantity_decimal, order.quantity,
                 self._format_datetime(datetime.now(timezone.utc)), order.id,
                 order.spec_exit_key, OrderStatus.PENDING_SUBMIT.value, OrderStatus.REJECTED.value),
            )
            won = result.rowcount == 1
            await session.commit()
        return won

    async def reject_prepared_spec_exit(self, order: OrderRecord, reason: str) -> None:
        """A losing admission check cannot reject another worker's dispatch."""
        await self.execute(
            "UPDATE orders SET status = ?, rejection_reason = ?, updated_at = ? "
            "WHERE id = ? AND spec_exit_key = ? AND spec_exit_dispatch_state = 'PREPARED' "
            "AND status IN (?, ?) AND COALESCE(filled_quantity, 0) = 0 "
            "AND adapter_order_id IS NULL AND adapter_order_ref IS NULL "
            "AND broker_order_id IS NULL AND broker_permanent_id IS NULL "
            "AND executed_at IS NULL AND is_deleted = 0",
            (OrderStatus.REJECTED.value, reason,
             self._format_datetime(datetime.now(timezone.utc)), order.id,
             order.spec_exit_key, OrderStatus.PENDING_SUBMIT.value, OrderStatus.REJECTED.value),
        )

    async def mark_spec_exit_order_known(self, order: OrderRecord) -> OrderRecord:
        """Expose known broker identity/outcome without changing broker lifecycle state."""
        await self.execute(
            "UPDATE orders SET spec_exit_dispatch_state = 'ORDER_KNOWN', updated_at = ? "
            "WHERE id = ? AND spec_exit_key = ? AND spec_exit_dispatch_state = 'DISPATCHING' "
            "AND (adapter_order_id IS NOT NULL OR adapter_order_ref IS NOT NULL "
            "OR broker_order_id IS NOT NULL OR broker_permanent_id IS NOT NULL "
            "OR executed_at IS NOT NULL OR COALESCE(filled_quantity, 0) > 0 OR status = ?)",
            (self._format_datetime(datetime.now(timezone.utc)), order.id, order.spec_exit_key,
             OrderStatus.REJECTED.value),
        )
        refreshed = await self.get_by_id(order.id)
        if refreshed is None:
            raise RuntimeError("spec_exit_admission_record_unavailable")
        return refreshed

    async def get_by_adapter_order_id(
        self, adapter_id: str, adapter_order_id: str
    ) -> OrderRecord | None:
        columns = await self._get_available_columns()
        if "adapter_order_id" not in columns:
            return None
        row = await self.fetch_one(
            "SELECT * FROM orders WHERE adapter_id = ? AND adapter_order_id = ?",
            (adapter_id, adapter_order_id),
        )
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def restore_managed_stop_order_id(
        self, order: OrderRecord, rejected: OrderRecord, identifier: str,
    ) -> bool:
        """Move a misattributed IBKR ID after a verified native open-order read."""
        async with self.session_factory() as session:
            now = self._format_datetime(datetime.now(timezone.utc))
            released = await session.execute(
                "UPDATE orders SET adapter_order_id = NULL, broker_order_id = NULL, updated_at = ? "
                "WHERE id = ? AND adapter_id = ? AND adapter_order_id = ? AND is_deleted = 0 "
                "AND status = 'Rejected' AND rejection_reason = 'close_quantity_already_filled_or_reserved' "
                "AND COALESCE(adapter_order_ref, '') = '' AND COALESCE(broker_permanent_id, '') = '' "
                "AND COALESCE(broker_order_id, '') IN ('', ?) AND executed_at IS NULL "
                "AND COALESCE(filled_quantity, 0) = 0 AND COALESCE(remaining_quantity, 0) = 0 "
                "AND NOT EXISTS (SELECT 1 FROM order_fills WHERE order_id = ?)",
                (now, rejected.id, order.adapter_id, identifier, identifier, rejected.id),
            )
            if released.rowcount != 1:
                return False
            assigned = await session.execute(
                "UPDATE orders SET adapter_order_id = ?, broker_order_id = ?, updated_at = ? "
                "WHERE id = ? AND adapter_id = ? AND account = ? AND contract_fingerprint = ? "
                "AND adapter_order_ref = ? AND client_order_id = ? AND is_deleted = 0 "
                "AND status IN ('PendingSubmit', 'PreSubmitted', 'Submitted') "
                "AND COALESCE(adapter_order_id, '') IN ('', '0', '0000') "
                "AND COALESCE(broker_order_id, '') IN ('', '0', '0000')",
                (identifier, identifier, now, order.id, order.adapter_id, order.account,
                 order.contract_fingerprint, order.adapter_order_ref, order.client_order_id),
            )
            if assigned.rowcount != 1:
                await session.rollback()
                return False
            await session.commit()
        self._record_changed(rejected.id)
        self._record_changed(order.id)
        return True

    async def get_by_adapter_order_ref(
        self, adapter_id: str, adapter_order_ref: str
    ) -> OrderRecord | None:
        columns = await self._get_available_columns()
        if "adapter_order_ref" not in columns:
            return None
        row = await self.fetch_one(
            "SELECT * FROM orders WHERE adapter_id = ? AND adapter_order_ref = ?",
            (adapter_id, adapter_order_ref),
        )
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def get_by_client_order_id(self, client_order_id: str) -> OrderRecord | None:
        columns = await self._get_available_columns()
        if "client_order_id" not in columns:
            return None
        row = await self.fetch_one(
            "SELECT * FROM orders WHERE client_order_id = ?",
            (client_order_id,),
        )
        if row is None:
            return None
        return OrderRecord.from_row(row)

    async def find_native_future_protection_parent(
        self, *, account: str, contract_fingerprint: str, client_order_ref: str,
    ) -> OrderRecord | None:
        """Recover a lost native parent id only from an exact deterministic link.

        IB completed orders can erase parentId. Account, instrument and admitted
        opening intent stay mandatory; a time/price/symbol match is insufficient.
        """
        from hashlib import sha256

        rows = await self.fetch_all(
            "SELECT * FROM orders WHERE adapter_id = ? AND account = ? "
            "AND sec_type = ? AND symbol = ? AND contract_fingerprint = ? "
            "AND position_effect = ? AND quantity = 1 AND is_deleted = 0 "
            "AND metrics_owner_id LIKE ? AND client_order_id IS NOT NULL",
            ("ibkr_paper", account, "FUT", "MNQ", contract_fingerprint,
             PositionEffect.OPEN.value, "spec-deployment:%"),
        )
        matches = [OrderRecord.from_row(row) for row in rows
                   if row.get("client_order_id") and client_order_ref == "fprot-" +
                   sha256(str(row["client_order_id"]).encode()).hexdigest()[:40]]
        return matches[0] if len(matches) == 1 else None

    async def get_by_identifiers(
        self,
        *,
        id: int | None = None,
        adapter_id: str | None = None,
        adapter_order_id: str | None = None,
        adapter_order_ref: str | None = None,
        client_order_id: str | None = None,
    ) -> OrderRecord | None:
        if id is not None:
            record = await self.get_by_id(id)
            if record is not None:
                return record
        if adapter_order_id:
            if not adapter_id:
                raise ValueError("adapter_id is required with adapter_order_id")
            record = await self.get_by_adapter_order_id(adapter_id, adapter_order_id)
            if record is not None:
                return record
        if adapter_order_ref:
            if not adapter_id:
                raise ValueError("adapter_id is required with adapter_order_ref")
            record = await self.get_by_adapter_order_ref(adapter_id, adapter_order_ref)
            if record is not None:
                return record
        if client_order_id:
            return await self.get_by_client_order_id(client_order_id)
        return None


    async def validate_account_history_scope_schema(self) -> None:
        """Never silently drop either dimension of an exact account filter."""
        if not {"account", "adapter_id"} <= await self._get_available_columns():
            raise ValueError("exact account history filtering unavailable")

    async def list(self, query: OrderQuery) -> List[OrderRecord]:
        where_sql, params = await self._build_filters(query)
        sql = "SELECT * FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        sql += f" {self._DEFAULT_SORT} LIMIT ? OFFSET ?"
        params.append(query.normalized_limit())
        params.append(max(query.offset, 0))
        rows = await self.fetch_all(sql, params)
        return [OrderRecord.from_row(row) for row in rows]

    async def list_for_api(self, query: OrderQuery, *, paginate: bool = True) -> List[OrderRecord]:
        return await self._list_order_columns(query, self._LIST_COLUMNS, paginate=paginate)

    async def list_for_history(self, query: OrderQuery) -> List[OrderRecord]:
        return await self._list_order_columns(query, self._HISTORY_COLUMNS, paginate=False)

    async def _list_order_columns(
        self, query: OrderQuery, columns: Sequence[str], *, paginate: bool,
    ) -> List[OrderRecord]:
        available = await self._get_available_columns()
        selected_columns = [column for column in columns if column in available]
        if not selected_columns:
            return await self.list(query)
        where_sql, params = await self._build_filters(query)
        sql = f"SELECT {', '.join(selected_columns)} FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        sql += f" {self._DEFAULT_SORT}"
        if paginate:
            sql += " LIMIT ? OFFSET ?"
            params.append(query.normalized_limit())
            params.append(max(query.offset, 0))
        rows = await self.fetch_all(sql, params)
        return [OrderRecord.from_row(row) for row in rows]

    async def read_order_entries(self, order_ids: set[int]) -> list[OrderRecord]:
        available = await self._get_available_columns()
        columns = [column for column in (
            "id", "account", "adapter_id", "symbol", "contract_fingerprint", "local_symbol",
            "instrument_id", "side", "filled_quantity", "avg_fill_price", "fill_price", "commission",
        ) if column in available]
        entries = []
        ids = sorted(order_ids)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            placeholders = ", ".join("?" for _ in batch)
            rows = await self.fetch_all(f"SELECT {', '.join(columns)} FROM orders WHERE id IN ({placeholders})", batch)
            entries.extend(OrderRecord.from_row(row) for row in rows)
        return entries

    async def count(self, query: OrderQuery) -> int:
        where_sql, params = await self._build_filters(query)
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

    async def count_broker_switch_blockers(self) -> int:
        legacy_orders = OrderQuery(statuses=[
            OrderStatus.PENDING_SUBMIT, OrderStatus.PRESUBMITTED,
            OrderStatus.SUBMITTED, OrderStatus.UNKNOWN,
        ])
        where_sql, params = await self._build_filters(legacy_orders)
        try:
            # Grouped legs keep their original order rows for the execution ledger.
            # Count the authoritative group once, even if its legs were hidden.
            result = await self.fetch_one(f"""
                SELECT (
                    SELECT COUNT(*) FROM orders WHERE {where_sql}
                    AND NOT EXISTS (
                        SELECT 1 FROM option_order_leg AS leg
                        JOIN option_order_group AS grp ON grp.group_id = leg.group_id
                        WHERE leg.order_id = orders.id
                    )
                ) + (
                    SELECT COUNT(*) FROM option_order_group
                    WHERE status IS NULL OR status NOT IN ('FILLED', 'CANCELED', 'REJECTED', 'EXPIRED')
                ) AS total
            """, params)
        except (DBAPIError, sqlite3.OperationalError) as exc:
            if not _is_missing_table(exc):
                raise
            # An installation predating native option groups has neither table.
            # A partial schema must never silently fall back to stale leg status.
            for table in ("option_order_leg", "option_order_group"):
                try:
                    await self.fetch_one(f"SELECT 1 FROM {table} WHERE 1 = 0")
                except (DBAPIError, sqlite3.OperationalError) as probe_error:
                    if not _is_missing_table(probe_error):
                        raise
                else:
                    raise exc
            return await self.count(legacy_orders)
        if result is None:
            raise RuntimeError("Broker switch order count unavailable")
        return int(result["total"])

    async def list_for_pnl_calendar(self, query: OrderQuery) -> List[OrderRecord]:
        window_start = query.created_from
        window_end = query.created_to
        filter_query = replace(query, created_from=None, created_to=None)
        where_sql, params = await self._build_filters(filter_query)
        available = await self._get_available_columns()
        selected_columns = [column for column in self._PNL_CALENDAR_COLUMNS if column in available]
        if not selected_columns:
            selected_columns = ["*"]
        conditions: List[str] = []
        if where_sql:
            conditions.append(where_sql)
        timestamp_expr = None
        if {"executed_at", "updated_at", "created_at"}.issubset(available):
            timestamp_expr = "COALESCE(executed_at, updated_at, created_at)"
        elif {"executed_at", "created_at"}.issubset(available):
            timestamp_expr = "COALESCE(executed_at, created_at)"
        elif "created_at" in available:
            timestamp_expr = "created_at"
        if timestamp_expr and window_start is not None:
            conditions.append(f"{timestamp_expr} >= ?")
            params.append(self._format_datetime(window_start))
        if timestamp_expr and window_end is not None:
            conditions.append(f"{timestamp_expr} <= ?")
            params.append(self._format_datetime(window_end))
        metric_columns = [column for column in ("realized_pnl", "pnl") if column in available]
        if metric_columns:
            conditions.append("(" + " OR ".join(f"{column} IS NOT NULL" for column in metric_columns) + ")")
        sql = f"SELECT {', '.join(selected_columns)} FROM orders"
        if conditions:
            sql += " WHERE " + " AND ".join(f"({condition})" for condition in conditions)
        sql += f" {self._DEFAULT_SORT}"
        rows = await self.fetch_all(sql, params)
        return [OrderRecord.from_row(row) for row in rows]

    @staticmethod
    def _is_duplicate_fill_error(exc: IntegrityError) -> bool:
        origin = getattr(exc, "orig", None) or exc
        message = str(origin).lower()
        if "uq_order_fills_adapter_exec" in message:
            return True
        return "adapter_execution_id" in message and ("duplicate" in message or "unique" in message)

    @staticmethod
    def _is_duplicate_adapter_ref_error(exc: IntegrityError) -> bool:
        origin = getattr(exc, "orig", None) or exc
        message = str(origin).lower()
        if "uq_orders_adapter_ref" in message:
            return True
        return "adapter_order_ref" in message and ("duplicate" in message or "unique" in message)

    async def update_fields(
        self, order_id: int, fields: Mapping[str, Any], *,
        working_recovery_identity: tuple[str, str, str] | None = None,
    ) -> OrderRecord | None:
        fields = dict(fields)
        if "spec_exit_key" in fields or "spec_exit_dispatch_state" in fields:
            raise ValueError("spec exit identity and dispatch phase require their dedicated CAS methods")
        if "adapter_id" in fields:
            current = await self.get_by_id(order_id)
            incoming_adapter = self._normalise_identifier(fields.get("adapter_id"))
            if current is None or incoming_adapter != current.adapter_id:
                raise ValueError("adapter_id is immutable for persisted orders")
            fields.pop("adapter_id", None)
        if "adapter_metadata" in fields:
            fields["adapter_metadata"] = validate_adapter_metadata(
                fields.get("adapter_metadata")
            )
        self._hydrate_broker_neutral_fields(fields)
        perm_value = None
        if "adapter_order_ref" in fields:
            perm_value = self._normalise_identifier(fields.get("adapter_order_ref"))
            fields["adapter_order_ref"] = perm_value
            if perm_value:
                existing = await self.get_by_id(order_id)
                if existing is None or not existing.adapter_id:
                    raise ValueError("adapter_id is required before assigning adapter_order_ref")
                await self._release_conflicting_adapter_ref(
                    order_id, existing.adapter_id, perm_value
                )
        available = await self._get_available_columns()
        assignments: List[str] = []
        values: List[Any] = []
        for column, value in fields.items():
            if column not in available:
                continue
            if column == "status" and isinstance(value, OrderStatus):
                value = value.value
            elif column == "order_source" and isinstance(value, OrderSource):
                value = value.value
            elif column == "order_type" and isinstance(value, OrderType):
                value = value.value
            elif column == "position_effect" and isinstance(value, PositionEffect):
                value = value.value
            elif isinstance(value, Enum):
                value = value.value
            elif column in self._JSON_ORDER_COLUMNS and isinstance(value, (Mapping, list, tuple)):
                value = json.dumps(value)
            elif isinstance(value, datetime):
                value = self._format_datetime(value)
            elif column in {"is_deleted", "reduce_only"}:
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
        if working_recovery_identity is not None:
            # A cancellation, fill or identity change can win after the
            # working snapshot was buffered for persistence.
            sql += (" AND adapter_id = ? AND adapter_order_id = ? AND adapter_order_ref = ?"
                    " AND status IN ('Inactive', 'PreSubmitted', 'Submitted')"
                    " AND COALESCE(rejection_reason, '') = '' AND is_deleted = 0")
            values.extend(working_recovery_identity)

        # Execute update and fetch in a single retry block to share the session connection
        delays = self._retry_policy.delays() or [0.0]
        attempt = 0
        perm_conflict_cleared = False
        while True:
            try:
                async with self.session_factory() as session:
                    result = await session.execute(sql, values)
                    if working_recovery_identity is None or result.rowcount:
                        session.after_commit(lambda:self._record_changed(order_id))
                    await session.commit()

                    fetch_sql = "SELECT * FROM orders WHERE id = ?"
                    result = await session.execute(fetch_sql, (order_id,))
                    rows = await self._consume(result, many=False)
                    if not rows:
                        return None
                    return OrderRecord.from_row(rows[0])
            except IntegrityError as exc:
                if perm_value and not perm_conflict_cleared and self._is_duplicate_adapter_ref_error(exc):
                    perm_conflict_cleared = True
                    await self._release_conflicting_adapter_ref(order_id, perm_value)
                    continue
                delay = delays[min(attempt, len(delays) - 1)]
                attempt += 1
                if attempt >= len(delays):
                    raise
                if delay:
                    await asyncio.sleep(delay)
            except Exception:
                delay = delays[min(attempt, len(delays) - 1)]
                attempt += 1
                if attempt >= len(delays):
                    raise
                if delay:
                    await asyncio.sleep(delay)

    async def mark_deleted(self, order_ids: Sequence[int]) -> None:
        available = await self._get_available_columns()
        if "is_deleted" not in available:
            raise RuntimeError("orders table does not support soft deletion (missing is_deleted column)")
        if not order_ids:
            return
        placeholders = ", ".join(["?"] * len(order_ids))
        now = self._format_datetime(datetime.now(timezone.utc))
        params: List[Any] = [now, *order_ids]
        await self.execute(
            f"UPDATE orders SET is_deleted = 1, updated_at = ? WHERE id IN ({placeholders})",
            params,
        )
        for order_id in order_ids:
            self._record_changed(order_id)

    async def list_close_admission_orders(
        self, *, symbol: str, adapter_id: str, account: str | None
    ) -> List[OrderRecord]:
        """Read durable reservations and fills, including cancelled partial fills.

        Do not use the performance/report query: it excludes non-FILLED orders.
        Account and adapter isolation are mandatory for execution admission.
        """
        available = await self._get_available_columns()
        # A native stop is an independent closing order even though it has an
        # entry parent. Only synthetic per-fill copies duplicate an order.
        distinct_orders = " AND COALESCE(source, '') <> 'child_fill'" if "source" in available else ""
        rows = await self.fetch_all(
            "SELECT * FROM orders WHERE is_deleted = 0 AND symbol = ? "
            "AND adapter_id = ? AND UPPER(TRIM(COALESCE(account, ''))) = ? "
            + distinct_orders,
            [symbol, adapter_id, str(account or "").strip().upper()],
        )
        return [OrderRecord.from_row(row) for row in rows]

    async def list_position_stop_candidates(
        self, *, symbol: str, adapter_id: str, account: str,
        contracts: tuple[str, ...], lifecycles: tuple[str, ...],
    ) -> list[OrderRecord]:
        if not contracts or not lifecycles or len(lifecycles) > 32:
            return []
        contract_ids = ", ".join("?" for _ in contracts)
        cycle_ids = ", ".join("?" for _ in lifecycles)
        rows = await self.fetch_all(
            "SELECT * FROM orders WHERE is_deleted = 0 AND symbol = ? "
            "AND adapter_id = ? AND account = ? AND order_type = 'STP' "
            "AND order_source = 'risk' AND rule_id LIKE 'spec-ee:%:broker-stop' "
            "AND status NOT IN ('Filled', 'Cancelled', 'ApiCancelled', 'Rejected') "
            f"AND contract_fingerprint IN ({contract_ids}) "
            "AND REPLACE(JSON_EXTRACT(CASE WHEN JSON_VALID(raw_payload) THEN raw_payload ELSE '{}' END, "
            "'$.metadata.strategy_position_scope.positionId'), '\"', '') "
            f"IN ({cycle_ids}) ORDER BY id DESC LIMIT 33",
            [symbol, adapter_id, account, *contracts, *lifecycles],
        )
        return [OrderRecord.from_row(row) for row in rows]

    async def list_open_orders(self) -> List[OrderRecord]:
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

    async def list_orders_missing_trade_metrics(
        self,
        *,
        tolerance: float = 1e-9,
        lookback_hours: float = 24.0,
    ) -> List[OrderRecord]:
        available = await self._get_available_columns()
        if "filled_quantity" not in available:
            return []

        metric_columns = [
            column for column in ("commission", "realized_pnl", "unrealized_pnl", "pnl") if column in available
        ]
        if not metric_columns:
            return []

        abs_tolerance = abs(float(tolerance))
        metric_clauses: List[str] = []
        params: List[Any] = []
        for column in metric_columns:
            metric_clauses.append(f"({column} IS NULL OR ABS({column}) <= ?)")
            params.append(abs_tolerance)

        conditions = []
        quantity_positive = "filled_quantity IS NOT NULL AND filled_quantity > 0"
        filled_status = "status = ?"
        remaining_exhausted = "remaining_quantity IS NOT NULL AND remaining_quantity <= 0"
        executed_present = "executed_at IS NOT NULL"
        # Consider orders as candidates for trade metric backfill if:
        # - they have positive filled quantity, or
        # - they reached a terminal filled status, or
        # - remaining quantity is exhausted, or
        # - an execution timestamp is present.
        conditions.append("(" + " OR ".join([quantity_positive, filled_status, remaining_exhausted, executed_present]) + ")")
        if "is_deleted" in available:
            conditions.append("is_deleted = 0")
        identifier_clauses: List[str] = []
        for identifier_column in ("adapter_order_id", "adapter_order_ref", "client_order_id", "command_id"):
            if identifier_column in available:
                identifier_clauses.append(
                    f"({identifier_column} IS NOT NULL AND {identifier_column} <> '')"
                )
        if identifier_clauses:
            conditions.append("(" + " OR ".join(identifier_clauses) + ")")
        if "source" in available:
            conditions.append("COALESCE(source, '') <> 'child_fill'")
        if metric_clauses:
            conditions.append("(" + " OR ".join(metric_clauses) + ")")
        if lookback_hours > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=float(lookback_hours))
            cutoff_fmt = self._format_datetime(cutoff)
            if "executed_at" in available and "created_at" in available:
                conditions.append(
                    "((executed_at IS NOT NULL AND executed_at >= ?) OR ((executed_at IS NULL OR executed_at = '') AND created_at >= ?))"
                )
                params.extend([cutoff_fmt, cutoff_fmt])
            elif "executed_at" in available:
                conditions.append("(executed_at IS NOT NULL AND executed_at >= ?)")
                params.append(cutoff_fmt)
            elif "created_at" in available:
                conditions.append("created_at >= ?")
                params.append(cutoff_fmt)


        where_sql = " AND ".join(conditions)
        order_by: List[str] = []
        if "executed_at" in available:
            order_by.append("executed_at ASC")
        if "created_at" in available:
            order_by.append("created_at ASC")
        if "id" in available:
            order_by.append("id ASC")

        sql = "SELECT * FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        if order_by:
            sql += " ORDER BY " + ", ".join(order_by)

        # Include the filled status value parameter when available
        params_with_status: List[Any] = list(params)
        params_with_status.insert(0, OrderStatus.FILLED.value)
        rows = await self.fetch_all(sql, params_with_status)
        return [OrderRecord.from_row(row) for row in rows]

    async def get_fill_by_adapter_execution_id(
        self, adapter_id: str, adapter_execution_id: str
    ) -> OrderFillRecord | None:
        row = await self.fetch_one(
            "SELECT * FROM order_fills WHERE adapter_id = ? AND adapter_execution_id = ?",
            (adapter_id, adapter_execution_id),
        )
        if row is None:
            return None
        return OrderFillRecord.from_row(row)

    async def get_fill_by_source_hash(
        self, adapter_id: str, source_hash: str
    ) -> OrderFillRecord | None:
        row = await self.fetch_one(
            "SELECT * FROM order_fills WHERE adapter_id = ? AND source_hash = ?",
            (adapter_id, source_hash),
        )
        if row is None:
            return None
        return OrderFillRecord.from_row(row)


    async def list_fills_for_order(self, order_id: int) -> List[OrderFillRecord]:
        rows = await self.fetch_all(
            "SELECT * FROM order_fills WHERE order_id = ? ORDER BY fill_time ASC, id ASC",
            (order_id,),
        )
        return [OrderFillRecord.from_row(row) for row in rows]

    async def list_filled_pnl_fills(
        self,
        start_time: datetime,
        end_time: datetime,
    ) -> List[OrderFillRecord]:
        sql = (
            "SELECT f.* FROM order_fills f "
            "JOIN orders o ON f.order_id = o.id "
            "WHERE o.status = ? "
            "AND f.realized_pnl IS NOT NULL "
            "AND f.fill_time >= ? "
            "AND f.fill_time < ? "
            "ORDER BY f.fill_time ASC, f.id ASC"
        )
        rows = await self.fetch_all(
            sql,
            (
                OrderStatus.FILLED.value,
                self._format_datetime(start_time),
                self._format_datetime(end_time),
            ),
        )
        return [OrderFillRecord.from_row(row) for row in rows]

    async def insert_fill(self, fill: OrderFillRecord) -> tuple[OrderFillRecord, bool]:
        if isinstance(fill.adapter_execution_id, str) and fill.adapter_execution_id.startswith("opt:"):
            raise ValueError("Option executions require the exact revision-aware fill repository")
        if not fill.adapter_execution_id:
            raise ValueError("adapter_execution_id is required for order fill persistence")
        if not fill.adapter_id:
            raise ValueError("adapter_id is required for order fill persistence")
        fill.adapter_metadata = validate_adapter_metadata(fill.adapter_metadata)

        if fill.order_id is None:
            raise ValueError("order_id is required for order fill persistence")
        columns: List[str] = []
        values: List[Any] = []
        available_fill_columns = await self._get_fill_table_columns()
        if getattr(fill, "source_hash", None) and "source_hash" in available_fill_columns:
            existing = await self.get_fill_by_source_hash(  # type: ignore[arg-type]
                fill.adapter_id, fill.source_hash
            )
            if existing is not None:
                return existing, False
        for field_name in (
            "order_id",
            "adapter_id",
            "adapter_execution_id",
            "adapter_metadata",
            "fill_time",
            "quantity",
            "price",
            "commission",
            "commission_decimal",
            "realized_pnl",
            "currency",
            "commission_currency",
            "pnl_currency",
            "price_multiplier",
            "source_hash",
        ):
            value = getattr(fill, field_name)
            if value is None:
                continue
            if isinstance(value, datetime):
                value = self._format_datetime(value)
            elif field_name == "adapter_metadata":
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            elif field_name == "commission_decimal":
                value = self._canonical_legacy_decimal(value)
            elif field_name == "commission":
                value = self._round_commission(value)
            elif field_name == "realized_pnl":
                value = self._round_currency(value)
            if field_name in available_fill_columns:
                columns.append(field_name)
                values.append(value)
        if "fill_time" not in columns:
            columns.append("fill_time")
            values.append(self._format_datetime(datetime.now(timezone.utc)))
        sql = f"INSERT INTO order_fills ({', '.join(columns)}) VALUES ({', '.join(['?'] * len(columns))})"
        inserted = False
        try:
            await self.execute(sql, values)
            inserted = True
        except Exception as exc:
            if not self._is_duplicate_fill_error(exc):
                raise
        row = await self.fetch_one(
            "SELECT * FROM order_fills WHERE adapter_id = ? AND adapter_execution_id = ?",
            (fill.adapter_id, fill.adapter_execution_id),
        )
        if row is None:
            raise RuntimeError("Failed to fetch persisted order fill")
        stored = OrderFillRecord.from_row(row)
        if inserted:
            self._fill_changed(stored)
        else:
            merge_updates: dict[str, Any] = {}
            for field_name in (
                "fill_time",
                "quantity",
                "price",
                "commission",
                "commission_decimal",
                "realized_pnl",
                "currency",
                "commission_currency",
                "pnl_currency",
                "price_multiplier",
            ):
                incoming = getattr(fill, field_name, None)
                if incoming is None:
                    continue
                current = getattr(stored, field_name, None)
                if current is None:
                    merge_updates[field_name] = incoming
                    continue
                if field_name in {"commission", "realized_pnl", "quantity", "price", "price_multiplier"}:
                    try:
                        if abs(float(current) - float(incoming)) > 1e-9:
                            merge_updates[field_name] = incoming
                    except (TypeError, ValueError):
                        continue
                elif field_name == "commission_decimal":
                    if self._canonical_legacy_decimal(current) != self._canonical_legacy_decimal(incoming):
                        merge_updates[field_name] = incoming
                elif field_name in {"currency", "commission_currency", "pnl_currency"}:
                    if str(current).strip().upper() != str(incoming).strip().upper():
                        merge_updates[field_name] = incoming
            if merge_updates:
                refreshed = await self.update_fill_fields(
                    fill.adapter_id, fill.adapter_execution_id, **merge_updates
                )
                if refreshed is not None:
                    stored = refreshed
        return stored, inserted

    async def aggregate_fill_metrics(self, order_id: int) -> dict[str, Any] | None:
        rows = await self.fetch_all(
            "SELECT * FROM order_fills WHERE order_id = ? ORDER BY fill_time ASC, id ASC",
            (order_id,),
        )
        if not rows:
            return None
        if any(str(row.get("adapter_execution_id") or "").startswith("opt:") for row in rows):
            # Option rows have a separate exact projection. Missing legacy
            # DOUBLE values must not be interpreted as zero cash or quantity.
            return None

        def _f(value: Any) -> float:
            try:
                return float(value)
            except Exception:
                return 0.0

        fills = [OrderFillRecord.from_row(r) for r in rows]
        fill_groups: dict[tuple[str, str], list[OrderFillRecord]] = {}
        for fill in fills:
            raw_execution_id = str(fill.adapter_execution_id or "").strip()
            canonical_execution_id = raw_execution_id
            if "::" in raw_execution_id:
                suffix = raw_execution_id.rsplit("::", 1)[-1].strip()
                if suffix:
                    canonical_execution_id = suffix
            key = (str(fill.adapter_id or ""), canonical_execution_id)
            fill_groups.setdefault(key, []).append(fill)
        filled_qty = 0.0
        notional = 0.0
        commission_total = 0.0
        commission_authoritative_zero = False
        realized_total = 0.0
        has_commission = False
        has_realized_pnl = False
        has_nonzero_realized_evidence = False
        last_fill: datetime | None = None
        last_fill_price: float | None = None

        for group in fill_groups.values():
            f = group[0]
            qty = _f(f.quantity)
            price = _f(f.price)
            mul = _f(f.price_multiplier) if getattr(f, "price_multiplier", None) is not None else 1.0
            filled_qty += qty
            notional += qty * price * (mul or 1.0)
            commission_candidates = [
                candidate for candidate in group if candidate.commission is not None
            ]
            if commission_candidates:
                has_commission = True
                commission_total += _f(commission_candidates[-1].commission)
            for candidate in group:
                metadata = candidate.adapter_metadata
                if isinstance(metadata, Mapping):
                    extensions = metadata.get("extensions")
                    accounting = (
                        extensions.get("accounting")
                        if isinstance(extensions, Mapping)
                        else None
                    )
                    commission_policy = (
                        accounting.get("commission")
                        if isinstance(accounting, Mapping)
                        else None
                    )
                    authoritative = (
                        commission_policy.get("authoritativeZero")
                        if isinstance(commission_policy, Mapping)
                        else None
                    )
                    if authoritative is True or authoritative == 1 or (
                        isinstance(authoritative, str)
                        and authoritative.strip().lower()
                        in {"1", "true", "yes", "on"}
                    ):
                        commission_authoritative_zero = True
            realized_candidates = [
                candidate
                for candidate in group
                if candidate.realized_pnl is not None
            ]
            if realized_candidates:
                has_realized_pnl = True
                contribution = _f(realized_candidates[-1].realized_pnl)
                realized_total += contribution
                has_nonzero_realized_evidence |= abs(contribution) > 1e-9
            group_times = [
                candidate.fill_time
                for candidate in group
                if candidate.fill_time is not None
            ]
            if group_times:
                group_last_fill = max(group_times)
                if last_fill is None or group_last_fill > last_fill:
                    last_fill = group_last_fill
                    priced = next(
                        (
                            candidate
                            for candidate in reversed(group)
                            if _f(candidate.price) > 0
                        ),
                        None,
                    )
                    if priced is not None:
                        last_fill_price = _f(priced.price)
            elif price > 0 and last_fill_price is None:
                last_fill_price = price

        avg_price = (notional / filled_qty) if filled_qty else None
        commission_total_value = self._round_commission(commission_total) if has_commission else None
        if (
            commission_total_value is not None
            and abs(float(commission_total_value)) <= 1e-9
            and not commission_authoritative_zero
        ):
            commission_total_value = None
        realized_total_value = self._round_currency(realized_total) if has_realized_pnl else None
        realized_authoritative_zero = bool(
            has_nonzero_realized_evidence and abs(realized_total) <= 1e-9
        )
        if (realized_total_value is not None and abs(float(realized_total_value)) <= 1e-9
                and not realized_authoritative_zero):
            realized_total_value = None

        return {
            "filled_quantity": filled_qty,
            "avg_price": avg_price,
            "commission": commission_total_value,
            "costs_total": commission_total_value,
            "commission_authoritative_zero": commission_authoritative_zero,
            "realized_pnl": realized_total_value,
            "realized_authoritative_zero": realized_authoritative_zero,
            "last_fill_time": last_fill,
            "last_fill_price": last_fill_price,
        }

    async def _build_filters(self, query: OrderQuery) -> tuple[str, List[Any]]:
        conditions: List[str] = []
        params: List[Any] = []
        available = await self._get_available_columns()

        if query.exact_account_scope and (
            not query.account or not query.adapter_id
            or not {"account", "adapter_id"} <= available
        ):
            raise ValueError("exact account history filtering unavailable")

        if not query.include_deleted and "is_deleted" in available:
            conditions.append("is_deleted = 0")
        if not query.include_child_orders and "source" in available:
            conditions.append("COALESCE(source, '') <> 'child_fill'")
        if query.exclude_options:
            for column, values in (
                ("sec_type", "'OPT', 'FOP', 'OPTION', 'FUTURE_OPTION'"),
                ("asset_class", "'US_OPTION', 'OPTION', 'OPTIONS', 'FUTURE_OPTION'"),
                ("order_source", "'OPTIONS', 'OPTION'"),
            ):
                if column in available:
                    conditions.append(f"UPPER(TRIM(COALESCE({column}, ''))) NOT IN ({values})")
        if query.command_id and "command_id" in available:
            conditions.append("command_id = ?")
            params.append(query.command_id)
        if query.symbol and "symbol" in available:
            conditions.append("symbol = ?")
            params.append(query.symbol)
        if query.adapter_id and "adapter_id" in available:
            if query.exact_account_scope:
                conditions.append("HEX(LOWER(TRIM(adapter_id))) = HEX(?)")
                params.append(query.adapter_id.strip().lower())
            else:
                conditions.append("adapter_id = ?")
                params.append(query.adapter_id)
        if query.statuses and "status" in available:
            placeholders = ", ".join(["?"] * len(query.statuses))
            conditions.append(f"status IN ({placeholders})")
            params.extend([status.value for status in query.statuses])
        if query.active_only and "status" in available:
            conditions.append("status NOT IN ('Cancelled', 'ApiCancelled', 'Inactive', 'Rejected')")
        identifier_conditions: List[str] = []
        identifier_params: List[Any] = []
        if query.strategy and "strategy" in available:
            identifier_conditions.append("strategy = ?")
            identifier_params.append(query.strategy)
        if query.decision_trace_id and "decision_trace_id" in available:
            conditions.append("decision_trace_id = ?")
            params.append(query.decision_trace_id)
        if query.sim_run_id and "sim_run_id" in available:
            conditions.append("sim_run_id = ?")
            params.append(query.sim_run_id)
        if query.exec_plan_id and "exec_plan_id" in available:
            conditions.append("exec_plan_id = ?")
            params.append(query.exec_plan_id)
        if query.package_id is not None and "package_id" in available:
            conditions.append("package_id = ?")
            params.append(query.package_id)
        if query.package_version_id is not None and "package_version_id" in available:
            conditions.append("package_version_id = ?")
            params.append(query.package_version_id)
        if query.deployment_id is not None and "deployment_id" in available:
            conditions.append("deployment_id = ?")
            params.append(query.deployment_id)
        if query.position_group_id is not None and "position_group_id" in available:
            conditions.append("position_group_id = ?")
            params.append(query.position_group_id)
        if query.order_spec_id and "order_spec_id" in available:
            conditions.append("order_spec_id = ?")
            params.append(query.order_spec_id)
        owner_value = query.metrics_owner_id
        if owner_value and "metrics_owner_id" in available:
            identifier_conditions.append("metrics_owner_id = ?")
            identifier_params.append(owner_value)
        elif owner_value and "strategy" in available and not query.strategy:
            identifier_conditions.append("strategy = ?")
            identifier_params.append(owner_value)
        attributed_strategy_value = self._normalise_identifier(
            getattr(query, "attributed_strategy_id", None)
        )
        if attributed_strategy_value and "entry_strategy_ids" in available:
            identifier_conditions.append("entry_strategy_ids LIKE ?")
            identifier_params.append(f'%{json.dumps(attributed_strategy_value)}%')
        if identifier_conditions:
            condition_sql = " OR ".join(identifier_conditions)
            if len(identifier_conditions) > 1:
                condition_sql = f"({condition_sql})"
            conditions.append(condition_sql)
            params.extend(identifier_params)
        if query.order_source and "order_source" in available:
            source_condition = "order_source = ?"
            params.append(query.order_source.value)
            if query.include_copilot_owned and query.order_source is OrderSource.COPILOT and "metrics_owner_id" in available:
                source_condition = f"({source_condition} OR metrics_owner_id LIKE ?)"
                params.append("copilot-plan:%")
            conditions.append(source_condition)
        if query.position_effects and "position_effect" in available:
            placeholders = ", ".join("?" for _ in query.position_effects)
            conditions.append(f"position_effect IN ({placeholders})")
            params.extend(
                effect.value if isinstance(effect, PositionEffect) else str(effect)
                for effect in query.position_effects
            )
        if query.rule_id and "rule_id" in available:
            conditions.append("rule_id = ?")
            params.append(query.rule_id)
        if query.account:
            if "account" not in available:
                conditions.append("1=0")
            elif query.exact_account_scope:
                # Match the supported identity normalization without changing
                # case. HEX avoids case-insensitive collation broadening;
                # TRIM/HEX are available in both MySQL and SQLite.
                conditions.append("HEX(TRIM(account)) = HEX(?)")
                params.append(query.account.strip(" "))
            else:
                conditions.append("account = ?")
                params.append(query.account)
        if query.created_from and "created_at" in available:
            conditions.append("created_at >= ?")
            params.append(self._format_datetime(query.created_from))
        if query.created_to and "created_at" in available:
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

    async def _release_conflicting_adapter_ref(
        self, order_id: int, adapter_id: str, adapter_order_ref: str
    ) -> None:
        row = await self.fetch_one(
            "SELECT id FROM orders WHERE adapter_id = ? AND adapter_order_ref = ? AND id <> ? LIMIT 1",
            (adapter_id, adapter_order_ref, order_id),
        )
        if row is None:
            return
        conflict_id = row.get("id") if isinstance(row, Mapping) else row[0]
        if conflict_id is None:
            return
        await self.execute("UPDATE orders SET adapter_order_ref = NULL WHERE id = ?", (conflict_id,))
        self._LOGGER.info(
            "Released permId %s from prior order %s before reassignment",
            adapter_order_ref,
            conflict_id,
            extra={
                "orders.adapter_id": adapter_id,
                "orders.adapter_order_ref": adapter_order_ref,
                "orders.conflict_id": conflict_id,
                "orders.target_id": order_id,
            },
        )

    @staticmethod
    def _normalise_identifier(value: Any) -> str | None:
        if value in (None, ""):
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _round_currency(value: float | None) -> float | None:
        if value is None:
            return None
        policy = MoneyRoundingPolicy(places=2)
        return policy.round(value)

    @staticmethod
    def _round_commission(value: float | None) -> float | None:
        if value is None:
            return None
        return float(
            Decimal(str(value)).quantize(
                Decimal("0.00000001"), rounding=ROUND_HALF_UP
            )
        )

    async def find_candidates_for_trade_match(
        self,
        *,
        symbols: Sequence[str] | None,
        account: str | None,
        side: OrderSide | None,
        event_time: datetime | None,
        window: timedelta,
        limit: int = 50,
        include_inactive: bool = False,
    ) -> List[OrderRecord]:
        """Locate recently-updated orders that could match a broker execution."""

        available = await self._get_available_columns()
        symbol_values: List[str] = []
        if symbols:
            seen: set[str] = set()
            for symbol in symbols:
                if symbol is None:
                    continue
                text = str(symbol).strip().upper()
                if not text or text in seen:
                    continue
                seen.add(text)
                symbol_values.append(text)

        if "symbol" in available and not symbol_values:
            if account is None and event_time is None:
                # Without any scoping keys this would devolve into a full table scan.
                return []

        window = window if window > timedelta(0) else timedelta(minutes=5)
        center = event_time or datetime.now(timezone.utc)
        if center.tzinfo is None:
            center = center.replace(tzinfo=timezone.utc)
        else:
            center = center.astimezone(timezone.utc)
        start = center - window
        end = center + window
        start_fmt = self._format_datetime(start)
        end_fmt = self._format_datetime(end)

        conditions: List[str] = []
        params: List[Any] = []

        if "is_deleted" in available:
            conditions.append("is_deleted = 0")

        statuses = [
            OrderStatus.PENDING_SUBMIT.value,
            OrderStatus.PRESUBMITTED.value,
            OrderStatus.SUBMITTED.value,
            OrderStatus.FILLED.value,
            OrderStatus.UNKNOWN.value,
        ]
        if include_inactive:
            statuses.extend(
                [
                    OrderStatus.INACTIVE.value,
                    OrderStatus.REJECTED.value,
                ]
            )
        placeholders = ", ".join(["?"] * len(statuses))
        conditions.append(f"status IN ({placeholders})")
        params.extend(statuses)

        if symbol_values and "symbol" in available:
            in_placeholders = ", ".join(["?"] * len(symbol_values))
            like_clause = " OR ".join(["UPPER(symbol) LIKE ?"] * len(symbol_values))
            conditions.append(f"(UPPER(symbol) IN ({in_placeholders}) OR {like_clause})")
            params.extend(symbol_values)
            params.extend([f"{v}%" for v in symbol_values])

        if account and "account" in available:
            conditions.append("(account = ? OR account IS NULL OR account = '')")
            params.append(account)

        if side and "side" in available:
            conditions.append("side = ?")
            params.append(side.value)

        time_clauses: List[str] = []
        if "executed_at" in available:
            time_clauses.append("(executed_at BETWEEN ? AND ?)")
            params.extend([start_fmt, end_fmt])
        if "order_timestamp" in available:
            time_clauses.append("(order_timestamp BETWEEN ? AND ?)")
            params.extend([start_fmt, end_fmt])
        if "created_at" in available:
            # Newly-persisted orders can receive IB fill events before
            # order_timestamp/executed_at have been populated. Keep created_at
            # in the window so realtime matching does not miss those updates.
            time_clauses.append("(created_at BETWEEN ? AND ?)")
            params.extend([start_fmt, end_fmt])

        if time_clauses:
            if len(time_clauses) == 1:
                conditions.append(time_clauses[0])
            else:
                conditions.append("(" + " OR ".join(time_clauses) + ")")

        sql = "SELECT * FROM orders"
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)

        order_columns: List[str] = []
        for column in ("executed_at", "created_at", "id"):
            if column in available and column not in order_columns:
                order_columns.append(column)

        if order_columns:
            order_clause = ", ".join(f"{column} DESC" for column in order_columns)
            sql += f" ORDER BY {order_clause}"

        if limit > 0:
            sql += " LIMIT ?"
            params.append(int(limit))

        rows = await self.fetch_all(sql, params)
        return [OrderRecord.from_row(row) for row in rows]

    async def find_commission_backfill_candidates(
        self,
        *,
        symbols: Sequence[str] | None,
        account: str | None,
        event_time: datetime | None,
        window: timedelta,
        limit: int = 100,
    ) -> List[OrderRecord]:
        """Locate filled orders missing commission for manual metric backfill."""

        columns = await self._get_available_columns()
        required = {"status", "commission"}
        if not required.issubset(columns):
            return []

        conditions: List[str] = ["status = ?", "commission IS NULL"]
        params: List[Any] = [OrderStatus.FILLED.value]

        symbol_values: List[str] = []
        if symbols and "symbol" in columns:
            seen: set[str] = set()
            for symbol in symbols:
                if symbol is None:
                    continue
                text = str(symbol).strip().upper()
                if not text or text in seen:
                    continue
                seen.add(text)
                symbol_values.append(text)
            if symbol_values:
                placeholders = ", ".join(["?"] * len(symbol_values))
                like_clause = " OR ".join(["UPPER(symbol) LIKE ?"] * len(symbol_values))
                conditions.append(f"(UPPER(symbol) IN ({placeholders}) OR {like_clause})")
                params.extend(symbol_values)
                params.extend([f"{value}%" for value in symbol_values])

        if account and "account" in columns:
            conditions.append("(account = ? OR account IS NULL OR account = '')")
            params.append(account)

        if (
            event_time is not None
            and window > timedelta(0)
            and "executed_at" in columns
        ):
            center = event_time
            if center.tzinfo is None:
                center = center.replace(tzinfo=timezone.utc)
            else:
                center = center.astimezone(timezone.utc)
            start = center - window
            end = center + window
            conditions.append("(executed_at BETWEEN ? AND ?)")
            params.append(self._format_datetime(start))
            params.append(self._format_datetime(end))

        sql = "SELECT * FROM orders"
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        if "executed_at" in columns:
            sql += " ORDER BY executed_at DESC"
        elif "created_at" in columns:
            sql += " ORDER BY created_at DESC"
        if limit > 0:
            sql += " LIMIT ?"
            params.append(int(limit))

        rows = await self.fetch_all(sql, params)
        return [OrderRecord.from_row(row) for row in rows]

    async def _fetch_inserted_row(self, session) -> Mapping[str, Any] | None:
        """Retrieve the most recently inserted order using the provided session."""

        # Try SQLite first (``last_insert_rowid``) and fall back to MariaDB's
        # ``LAST_INSERT_ID`` when running in production.
        for sql in ("SELECT last_insert_rowid() AS inserted_id", "SELECT LAST_INSERT_ID() AS inserted_id"):
            try:
                result = await session.execute(sql)
            except Exception:  # pragma: no cover - backend specific
                continue
            rows = await self._consume(result, many=False)
            if not rows:
                continue
            row = rows[0]
            inserted_id = row.get("inserted_id")
            if inserted_id in (None, 0):
                continue
            result = await session.execute(
                "SELECT * FROM orders WHERE id = ?",
                (int(inserted_id),),
            )
            record_rows = await self._consume(result, many=False)
            if record_rows:
                return record_rows[0]

        # Fallback for unexpected backends: fetch the latest record.
        result = await session.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1")
        rows = await self._consume(result, many=False)
        return rows[0] if rows else None

    async def _get_available_columns(self) -> set[str]:
        cached = self._orders_columns
        if cached is not None:
            return cached
        async with self._columns_lock:
            if self._orders_columns is not None:
                return self._orders_columns
            columns: set[str] = set()
            try:
                pragma_rows = await self.fetch_all("PRAGMA table_info(orders)")
            except Exception:
                pragma_rows = []
            for row in pragma_rows or []:
                name = row.get("name")
                if isinstance(name, str) and name:
                    columns.add(name)
            if not columns:
                try:
                    describe_rows = await self.fetch_all("SHOW COLUMNS FROM orders")
                except Exception:
                    describe_rows = []
                for row in describe_rows or []:
                    field = row.get("Field") or row.get("field")
                    if isinstance(field, str) and field:
                        columns.add(field)
            if not columns:
                columns = set(OrderRecord._COLUMN_MAP.values())
            self._orders_columns = columns
            return columns

    async def ensure_sim_persistence_columns(self) -> None:
        """Ensure simulation-related explicit columns exist for orders persistence."""

        available = await self._get_available_columns()
        alter_sql: list[str] = []
        if "workflow_id" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN workflow_id VARCHAR(191) NULL")
        if "spec_hash" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN spec_hash VARCHAR(191) NULL")
        if "decision_trace_id" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN decision_trace_id VARCHAR(191) NULL")
        if "sim_run_id" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN sim_run_id VARCHAR(191) NULL")
        if "exec_plan_id" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN exec_plan_id VARCHAR(191) NULL")
        for sql in alter_sql:
            try:
                await self.execute(sql)
            except Exception:
                self._LOGGER.exception("Failed to apply orders schema migration sql=%s", sql)

        # Best-effort backfill from raw_payload.
        try:
            await self.execute(
                """
                UPDATE orders
                SET workflow_id = COALESCE(
                    NULLIF(RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.workflow_id'), '"', ''))), ''),
                    NULLIF(RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.workflowId'), '"', ''))), '')
                )
                WHERE workflow_id IS NULL
                  AND raw_payload IS NOT NULL
                  AND (
                    JSON_EXTRACT(raw_payload, '$.workflow_id') IS NOT NULL
                    OR JSON_EXTRACT(raw_payload, '$.workflowId') IS NOT NULL
                  )
                """
            )
        except Exception:
            pass
        try:
            await self.execute(
                """
                UPDATE orders
                SET spec_hash = COALESCE(
                    NULLIF(RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.spec_hash'), '"', ''))), ''),
                    NULLIF(RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.specHash'), '"', ''))), '')
                )
                WHERE spec_hash IS NULL
                  AND raw_payload IS NOT NULL
                  AND (
                    JSON_EXTRACT(raw_payload, '$.spec_hash') IS NOT NULL
                    OR JSON_EXTRACT(raw_payload, '$.specHash') IS NOT NULL
                  )
                """
            )
        except Exception:
            pass
        try:
            await self.execute(
                """
                UPDATE orders
                SET decision_trace_id = NULLIF(RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.decision_trace_id'), '"', ''))), '')
                WHERE decision_trace_id IS NULL
                  AND raw_payload IS NOT NULL
                  AND JSON_EXTRACT(raw_payload, '$.decision_trace_id') IS NOT NULL
                """
            )
        except Exception:
            pass
        try:
            await self.execute(
                """
                UPDATE orders
                SET sim_run_id = NULLIF(RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.sim_run_id'), '"', ''))), '')
                WHERE sim_run_id IS NULL
                  AND raw_payload IS NOT NULL
                  AND JSON_EXTRACT(raw_payload, '$.sim_run_id') IS NOT NULL
                """
            )
        except Exception:
            pass
        try:
            await self.execute(
                """
                UPDATE orders
                SET exec_plan_id = NULLIF(RTRIM(LTRIM(REPLACE(JSON_EXTRACT(raw_payload, '$.exec_plan_id'), '"', ''))), '')
                WHERE exec_plan_id IS NULL
                  AND raw_payload IS NOT NULL
                  AND JSON_EXTRACT(raw_payload, '$.exec_plan_id') IS NOT NULL
                """
            )
        except Exception:
            pass

        for idx_sql in (
            "CREATE INDEX IF NOT EXISTS idx_orders_workflow_id ON orders (workflow_id)",
            "CREATE INDEX IF NOT EXISTS idx_orders_spec_hash ON orders (spec_hash)",
            "CREATE INDEX IF NOT EXISTS idx_orders_decision_trace_id ON orders (decision_trace_id)",
            "CREATE INDEX IF NOT EXISTS idx_orders_sim_run_id ON orders (sim_run_id)",
            "CREATE INDEX IF NOT EXISTS idx_orders_exec_plan_id ON orders (exec_plan_id)",
        ):
            try:
                await self.execute(idx_sql)
            except Exception:
                pass

        self._orders_columns = None
        await self._get_available_columns()

    async def ensure_broker_neutral_columns(self) -> None:
        """Apply the additive Phase 2 broker-neutral order schema."""

        available = await self._get_available_columns()
        desired_columns = {
            "instrument_id": "VARCHAR(191) NULL",
            "asset_class": "VARCHAR(64) NULL",
            "venue": "VARCHAR(64) NULL",
            "execution_target_id": "VARCHAR(191) NULL",
            "broker_order_id": "VARCHAR(191) NULL",
            "broker_permanent_id": "VARCHAR(191) NULL",
            "broker_native_status": "VARCHAR(64) NULL",
            "quantity_decimal": "DECIMAL(38,18) NULL",
            "price_decimal": "DECIMAL(38,18) NULL",
        }
        for column, definition in desired_columns.items():
            if column in available:
                continue
            sql = f"ALTER TABLE orders ADD COLUMN {column} {definition}"
            try:
                await self.execute(sql)
            except Exception:
                self._LOGGER.exception(
                    "Failed to apply broker-neutral orders schema migration sql=%s",
                    sql,
                )

        self._orders_columns = None
        available = await self._get_available_columns()
        backfills = (
            ("broker_order_id", "adapter_order_id"),
            ("broker_permanent_id", "adapter_order_ref"),
            ("broker_native_status", "status"),
            ("venue", "exchange"),
            ("quantity_decimal", "quantity"),
            ("price_decimal", "COALESCE(limit_price, price)"),
        )
        for target, source in backfills:
            source_columns = {
                token
                for token in source.replace("COALESCE(", "").replace(")", "").split(", ")
            }
            if target not in available or not source_columns.issubset(available):
                continue
            try:
                await self.execute(
                    f"UPDATE orders SET {target} = {source} "
                    f"WHERE {target} IS NULL AND {source} IS NOT NULL"
                )
            except Exception:
                self._LOGGER.exception(
                    "Failed to backfill broker-neutral orders field target=%s",
                    target,
                )

        for index_sql in (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_execution_target_broker_order "
            "ON orders (execution_target_id, broker_order_id)",
            "CREATE INDEX IF NOT EXISTS idx_orders_instrument_created "
            "ON orders (instrument_id, created_at, id)",
            "CREATE INDEX IF NOT EXISTS idx_orders_execution_target_created "
            "ON orders (execution_target_id, created_at, id)",
        ):
            try:
                await self.execute(index_sql)
            except Exception:
                self._LOGGER.exception(
                    "Failed to apply broker-neutral orders index sql=%s",
                    index_sql,
                )

        self._orders_columns = None
        await self._get_available_columns()

    async def ensure_crypto_strategy_schema(self) -> None:
        """Apply the installed, additive crypto migrations during Orders startup."""
        migrations = Path(__file__).with_name("migrations")
        ledger_sql = """
            SELECT COLUMN_NAME AS name, IS_NULLABLE AS nullable FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'funding_ledger'
              AND COLUMN_NAME IN ('signed_contracts_decimal', 'mark_notional_decimal', 'funding_rate_decimal')
        """
        unique_key_sql = """
            SELECT COLUMN_NAME AS name, NON_UNIQUE AS non_unique FROM information_schema.STATISTICS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'orders'
              AND INDEX_NAME = 'uq_orders_crypto_strategy_command'
        """
        funding_columns = await self.fetch_all(ledger_sql)
        perpetual_columns = {"execution_policy_id", "reduce_only", "margin_mode", "leverage_decimal"}
        if not funding_columns or not perpetual_columns.issubset(await self._get_available_columns()):
            bootstrap = (migrations / "20260815_100000_phase5_perpetual_paper.sql").read_text(encoding="utf-8")
            for statement in split_sql_statements(bootstrap):
                await self.execute(statement)
            self._orders_columns = None
            funding_columns = await self.fetch_all(ledger_sql)
        if len(funding_columns) != 3:
            raise RuntimeError("crypto_strategy_funding_ledger_schema_unavailable")
        if any(row["nullable"] != "YES" for row in funding_columns):
            await self.execute((migrations / "20261215_100000_funding_bill_observations.sql").read_text(encoding="utf-8"))
        expected_index = [{"name": "crypto_strategy_command_id", "non_unique": 0}]
        if await self.fetch_all(unique_key_sql) != expected_index:
            await self.execute((migrations / "20261215_110000_crypto_strategy_commands.sql").read_text(encoding="utf-8"))
            if await self.fetch_all(unique_key_sql) != expected_index:
                raise RuntimeError("crypto_strategy_idempotency_schema_unavailable")
            self._orders_columns = None
        self._crypto_strategy_schema_ready = True

    async def ensure_trade_attribution_columns(self) -> None:
        """Ensure explicit trade attribution columns exist for close-order persistence."""

        available = await self._get_available_columns()
        alter_sql: list[str] = []
        if "position_side" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN position_side VARCHAR(16) NULL")
        if "position_opened_at" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN position_opened_at DATETIME NULL")
        if "entry_order_links" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN entry_order_links LONGTEXT NULL")
        if "entry_strategy_ids" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN entry_strategy_ids LONGTEXT NULL")
        if "entry_strategy_names" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN entry_strategy_names LONGTEXT NULL")
        if "position_effect" not in available:
            alter_sql.append("ALTER TABLE orders ADD COLUMN position_effect VARCHAR(16) NULL")
        for sql in alter_sql:
            try:
                await self.execute(sql)
            except Exception:
                self._LOGGER.exception(
                    "Failed to apply trade attribution schema migration sql=%s",
                    sql,
                )

        self._orders_columns = None
        await self._get_available_columns()

    async def ensure_option_contract_columns(self) -> None:
        """Ensure option contract identity columns exist for order persistence."""

        available = await self._get_available_columns()
        desired_columns = {
            "last_trade_date": "VARCHAR(32) NULL",
            "strike": "DOUBLE NULL",
            "option_right": "VARCHAR(8) NULL",
            "underlying_symbol": "VARCHAR(64) NULL",
            "primary_exchange": "VARCHAR(64) NULL",
            "local_symbol": "VARCHAR(191) NULL",
            "trading_class": "VARCHAR(64) NULL",
            "contract_fingerprint": "VARCHAR(191) NULL",
        }
        for column, definition in desired_columns.items():
            if column in available:
                continue
            sql = f"ALTER TABLE orders ADD COLUMN {column} {definition}"
            try:
                await self.execute(sql)
            except Exception:
                self._LOGGER.exception(
                    "Failed to apply option contract schema migration sql=%s",
                    sql,
                )

        self._orders_columns = None
        await self._get_available_columns()

    async def list_filled_orders_for_attribution(
        self,
        *,
        symbol: str | None = None,
        account: str | None = None,
        executed_to: datetime | None = None,
        only_missing: bool = False,
    ) -> List[OrderRecord]:
        available = await self._get_available_columns()
        conditions: List[str] = ["status = ?"]
        params: List[Any] = [OrderStatus.FILLED.value]

        if "is_deleted" in available:
            conditions.append("is_deleted = 0")
        if "source" in available:
            conditions.append("COALESCE(source, '') <> 'child_fill'")
        if symbol and "symbol" in available:
            conditions.append("symbol = ?")
            params.append(symbol)
        if account and "account" in available:
            conditions.append("(account = ? OR account IS NULL OR account = '')")
            params.append(account)
        if executed_to is not None and "executed_at" in available:
            conditions.append("executed_at <= ?")
            params.append(self._format_datetime(executed_to))
        if only_missing:
            missing_conditions: List[str] = []
            if "position_opened_at" in available:
                missing_conditions.append("position_opened_at IS NULL")
            if "position_side" in available:
                missing_conditions.append("(position_side IS NULL OR position_side = '')")
            if "entry_order_links" in available:
                missing_conditions.append(
                    "(entry_order_links IS NULL OR entry_order_links = '' OR entry_order_links = '[]')"
                )
            if "entry_strategy_ids" in available:
                missing_conditions.append(
                    "(entry_strategy_ids IS NULL OR entry_strategy_ids = '' OR entry_strategy_ids = '[]')"
                )
            if "entry_strategy_names" in available:
                missing_conditions.append(
                    "(entry_strategy_names IS NULL OR entry_strategy_names = '' OR entry_strategy_names = '[]')"
                )
            owner_columns = [
                column
                for column in ("strategy", "strategy_name", "metrics_owner_id")
                if column in available
            ]
            if "entry_strategy_ids" in available and owner_columns:
                owner_missing = " OR ".join(
                    f"{column} IS NULL OR {column} = ''" for column in owner_columns
                )
                missing_conditions.append(
                    "("
                    "entry_strategy_ids IS NOT NULL "
                    "AND entry_strategy_ids <> '' "
                    "AND entry_strategy_ids <> '[]' "
                    f"AND ({owner_missing})"
                    ")"
                )
            if missing_conditions:
                conditions.append("(" + " OR ".join(missing_conditions) + ")")

        sql = "SELECT * FROM orders"
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        order_parts: List[str] = []
        for column in ("executed_at", "created_at", "id"):
            if column in available and column not in order_parts:
                order_parts.append(f"{column} ASC")
        if order_parts:
            sql += " ORDER BY " + ", ".join(order_parts)

        rows = await self.fetch_all(sql, params)
        records = [OrderRecord.from_row(row) for row in rows]
        if records:
            # Accountless order annotations are not financial account evidence.
            # Recover only from that order's own immutable native executions.
            ids = [r.id for r in records if r.id is not None]
            evidence = {}
            for start in range(0, len(ids), 500):
                part = ids[start:start + 500]
                facts = await self.fetch_all('SELECT order_id, adapter_metadata FROM order_fills WHERE order_id IN ('
                                            + ','.join('?' for _ in part) + ')', part)
                for fact in facts:
                    metadata = fact.get('adapter_metadata') or {}
                    if isinstance(metadata, str):
                        metadata = json.loads(metadata)
                    native = (((metadata.get('extensions') or {}).get('accounting') or {}).get('executionEvidence') or {}).get('account')
                    if native:
                        evidence.setdefault(fact['order_id'], set()).add(str(native).strip())
            for record in records:
                proven = evidence.get(record.id, set())
                if len(proven) == 1 and (not record.account or record.account in proven):
                    record.account = next(iter(proven))
                elif proven:
                    record.account = None
            if account:
                records = [r for r in records if r.account == account]
        return records

    async def _get_fill_table_columns(self) -> set[str]:
        columns: set[str] = set()
        try:
            pragma_rows = await self.fetch_all("PRAGMA table_info(order_fills)")
        except Exception:
            pragma_rows = []
        for row in pragma_rows or []:
            name = row.get("name")
            if isinstance(name, str) and name:
                columns.add(name)
        if not columns:
            try:
                describe_rows = await self.fetch_all("SHOW COLUMNS FROM order_fills")
            except Exception:
                describe_rows = []
            for row in describe_rows or []:
                field = row.get("Field") or row.get("field")
                if isinstance(field, str) and field:
                    columns.add(field)
        return columns or {col for col in OrderFillRecord._COLUMN_MAP.values()}

    async def update_fill_fields(
        self, adapter_id: str, adapter_execution_id: str, **fields: Any
    ) -> OrderFillRecord | None:
        """Update mutable fields on an existing fill identified by ``adapter_execution_id``."""

        if isinstance(adapter_execution_id, str) and adapter_execution_id.startswith("opt:"):
            raise ValueError("Option execution revisions cannot be overwritten through the legacy fill API")

        if not adapter_execution_id:
            raise ValueError("adapter_execution_id is required for updating fill details")
        if not adapter_id:
            raise ValueError("adapter_id is required for updating fill details")

        assignments: List[str] = []
        values: List[Any] = []

        available_fill_columns = await self._get_fill_table_columns()
        for column, value in fields.items():
            if value is None:
                continue
            if column not in {
                "fill_time",
                "quantity",
                "price",
                "commission",
                "commission_decimal",
                "realized_pnl",
                "currency",
                "commission_currency",
                "pnl_currency",
                "price_multiplier",
            }:
                continue
            if column not in available_fill_columns:
                continue
            if column == "fill_time" and isinstance(value, datetime):
                value = self._format_datetime(value)
            elif column == "commission_decimal":
                value = self._canonical_legacy_decimal(value)
            elif column == "commission":
                value = self._round_commission(value)
            elif column == "realized_pnl":
                value = self._round_currency(value)
            assignments.append(f"{column} = ?")
            values.append(value)

        if not assignments:
            return await self.get_fill_by_adapter_execution_id(
                adapter_id, adapter_execution_id
            )

        values.extend((adapter_id, adapter_execution_id))
        sql = f"UPDATE order_fills SET {', '.join(assignments)} WHERE adapter_id = ? AND adapter_execution_id = ?"
        await self.execute(sql, values)
        updated = await self.get_fill_by_adapter_execution_id(adapter_id, adapter_execution_id)
        self._fill_changed(updated, timestamp_changed=fields.get('fill_time') is not None)
        return updated

    async def move_fill_to_order(
        self,
        adapter_id: str,
        adapter_execution_id: str,
        new_order_id: int,
    ) -> tuple[OrderFillRecord | None, OrderFillRecord | None]:
        """Reassign an existing fill to a different order.

        Returns a tuple of the previous fill snapshot and the updated record.
        """

        if isinstance(adapter_execution_id, str) and adapter_execution_id.startswith("opt:"):
            raise ValueError("Option execution ownership is immutable")
        current = await self.get_fill_by_adapter_execution_id(
            adapter_id, adapter_execution_id
        )
        if current is None:
            return None, None
        if current.order_id == new_order_id:
            return current, current
        await self.execute(
            "UPDATE order_fills SET order_id = ? WHERE adapter_id = ? AND adapter_execution_id = ?",
            (new_order_id, adapter_id, adapter_execution_id),
        )
        updated = await self.get_fill_by_adapter_execution_id(
            adapter_id, adapter_execution_id
        )
        self._fill_changed(updated)
        return current, updated

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if value in (None, ""):
            return None
        text = str(value).strip()
        if not text:
            return None
        # Support timestamps formatted as ``YYYY-MM-DD HH:MM:SS``.
        text = text.replace(" ", "T", 1)
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed


class TradeLogRepository(BaseRepository):
    """Data access object handling persistence for trade logs."""

    _DEFAULT_SORT = "ORDER BY `date` DESC, id DESC"

    async def list(
        self,
        start: date | None = None,
        end: date | None = None,
        user_id: int | None = None,
        account_id: int | None = None,
    ) -> List[TradeLogRecord]:
        conditions: List[str] = []
        params: List[Any] = []
        if start is not None:
            conditions.append("`date` >= ?")
            params.append(start.isoformat())
        if end is not None:
            conditions.append("`date` <= ?")
            params.append(end.isoformat())
        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(int(user_id))
        if account_id is not None:
            conditions.append("account_id = ?")
            params.append(int(account_id))

        sql = "SELECT * FROM trade_logs"
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += f" {self._DEFAULT_SORT}"

        rows = await self.fetch_all(sql, params)
        return [TradeLogRecord.from_row(row) for row in rows]

    async def get_by_id(
        self,
        log_id: int,
    ) -> TradeLogRecord | None:
        row = await self.fetch_one("SELECT * FROM trade_logs WHERE id = ?", (log_id,))
        if row is None:
            return None
        return TradeLogRecord.from_row(row)

    async def get_by_id_for_owner(
        self,
        log_id: int,
        user_id: int | None = None,
        account_id: int | None = None,
    ) -> TradeLogRecord | None:
        conditions = ["id = ?"]
        params: List[Any] = [int(log_id)]
        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(int(user_id))
        if account_id is not None:
            conditions.append("account_id = ?")
            params.append(int(account_id))

        sql = "SELECT * FROM trade_logs WHERE " + " AND ".join(conditions)
        row = await self.fetch_one(sql, params)
        if row is None:
            return None
        return TradeLogRecord.from_row(row)

    async def create(self, record: TradeLogRecord | Mapping[str, Any]) -> TradeLogRecord:
        columns, values = self._build_trade_log_insert_columns(record)
        if not columns:
            raise ValueError("no persistable fields for trade logs table")

        placeholders = ", ".join(["?"] * len(columns))
        sql = f"INSERT INTO trade_logs ({', '.join(columns)}) VALUES ({placeholders})"

        delays = self._retry_policy.delays() or [0.0]
        attempt = 0
        while True:
            try:
                async with self.session_factory() as session:
                    await session.execute(sql, values)
                    row = await self._fetch_inserted_row(session)
                break
            except Exception:
                delay = delays[min(attempt, len(delays) - 1)]
                attempt += 1
                if attempt >= len(delays):
                    raise
                if delay:
                    await asyncio.sleep(delay)

        if row is None:
            raise RuntimeError("Failed to fetch created trade log")
        return TradeLogRecord.from_row(row)

    async def update(self, log_id: int, payload: Mapping[str, Any]) -> TradeLogRecord | None:
        assignments, params = self._build_trade_log_update_columns(payload)
        if not assignments:
            return await self.get_by_id(log_id)

        sql = f"UPDATE trade_logs SET {', '.join(assignments)} WHERE id = ?"
        params.append(int(log_id))
        await self.execute(sql, params)
        return await self.get_by_id(log_id)

    async def update_for_owner(
        self,
        log_id: int,
        payload: Mapping[str, Any],
        user_id: int | None = None,
        account_id: int | None = None,
    ) -> TradeLogRecord | None:
        assignments, params = self._build_trade_log_update_columns(payload)
        if not assignments:
            return await self.get_by_id_for_owner(
                log_id,
                user_id=user_id,
                account_id=account_id,
            )

        conditions = ["id = ?"]
        params.append(int(log_id))
        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(int(user_id))
        if account_id is not None:
            conditions.append("account_id = ?")
            params.append(int(account_id))

        sql = f"UPDATE trade_logs SET {', '.join(assignments)} WHERE " + " AND ".join(conditions)
        await self.execute(sql, params)
        return await self.get_by_id_for_owner(
            log_id,
            user_id=user_id,
            account_id=account_id,
        )

    async def delete(self, log_id: int) -> bool:
        result = await self.execute("DELETE FROM trade_logs WHERE id = ?", (log_id,))
        if hasattr(result, "rowcount"):
            return bool(result.rowcount)
        return True

    async def delete_for_owner(
        self,
        log_id: int,
        user_id: int | None = None,
        account_id: int | None = None,
    ) -> bool:
        conditions = ["id = ?"]
        params: List[Any] = [int(log_id)]
        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(int(user_id))
        if account_id is not None:
            conditions.append("account_id = ?")
            params.append(int(account_id))
        sql = "DELETE FROM trade_logs WHERE " + " AND ".join(conditions)
        result = await self.execute(sql, params)
        if hasattr(result, "rowcount"):
            return bool(result.rowcount)
        return True

    def _build_trade_log_insert_columns(
        self, record: TradeLogRecord | Mapping[str, Any]
    ) -> tuple[List[str], List[Any]]:
        payload: Mapping[str, Any] | None = None
        if isinstance(record, Mapping):
            payload = record
        else:
            dumper = getattr(record, "model_dump", None)
            if callable(dumper):
                payload = dumper()
            else:
                as_dict = getattr(record, "as_dict", None)
                if callable(as_dict):
                    payload = as_dict()
        if payload is None:
            raise AttributeError("TradeLogRecord payload cannot be serialized for insertion")

        columns: List[str] = []
        values: List[Any] = []
        for field_name, column in TradeLogRecord._COLUMN_MAP.items():
            value = payload.get(field_name)
            if value is None:
                continue
            if isinstance(value, TradeLogType):
                value = value.value
            elif isinstance(value, date):
                value = value.isoformat()
            elif field_name == "associated_trades" and not isinstance(value, str):
                value = json.dumps(value, default=str)
            elif field_name in {
                "success_planned_trades",
                "mistake_violated_plans",
                "mistake_emotional_factors",
            }:
                if isinstance(value, str):
                    value = json.dumps(value)
                else:
                    value = json.dumps(value, default=str)
            elif field_name == "follows_daily_limit":
                value = int(bool(value))
            columns.append(column)
            values.append(value)
        return columns, values

    def _build_trade_log_update_columns(
        self, payload: Mapping[str, Any]
    ) -> tuple[List[str], List[Any]]:
        assignments: List[str] = []
        params: List[Any] = []
        for field_name, column in TradeLogRecord._COLUMN_MAP.items():
            if field_name not in payload:
                continue
            value = payload[field_name]
            if value is None:
                assignments.append(f"{column} = ?")
                params.append(None)
                continue
            if isinstance(value, TradeLogType):
                value = value.value
            elif isinstance(value, date):
                value = value.isoformat()
            elif field_name == "associated_trades" and not isinstance(value, str):
                value = json.dumps(value, default=str)
            elif field_name in {
                "success_planned_trades",
                "mistake_violated_plans",
                "mistake_emotional_factors",
            }:
                if isinstance(value, str):
                    value = json.dumps(value)
                else:
                    value = json.dumps(value, default=str)
            elif field_name == "follows_daily_limit":
                value = int(bool(value))
            assignments.append(f"{column} = ?")
            params.append(value)
        return assignments, params

    async def _fetch_inserted_row(self, session) -> Mapping[str, Any] | None:
        for sql in ("SELECT last_insert_rowid() AS inserted_id", "SELECT LAST_INSERT_ID() AS inserted_id"):
            try:
                result = await session.execute(sql)
            except Exception:  # pragma: no cover - backend specific
                continue
            rows = await self._consume(result, many=False)
            if not rows:
                continue
            row = rows[0]
            inserted_id = row.get("inserted_id")
            if inserted_id in (None, 0):
                continue
            result = await session.execute(
                "SELECT * FROM trade_logs WHERE id = ?",
                (int(inserted_id),),
            )
            record_rows = await self._consume(result, many=False)
            if record_rows:
                return record_rows[0]

        result = await session.execute("SELECT * FROM trade_logs ORDER BY id DESC LIMIT 1")
        rows = await self._consume(result, many=False)
        return rows[0] if rows else None


__all__ = ["OrderRepository", "TradeLogRepository"]
