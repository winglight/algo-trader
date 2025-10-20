"""Database helpers for persisting optimizer plans."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ..database import BaseRepository
from .plan_store import OptimizerPlan

__all__ = [
    "OptimizerPlanRepository",
    "OPTIMIZER_PLANS_SCHEMA",
]


OPTIMIZER_PLANS_SCHEMA = """
CREATE TABLE IF NOT EXISTS optimizer_plans (
    id INTEGER PRIMARY KEY AUTO_INCREMENT,
    name VARCHAR(255) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    algorithm VARCHAR(64) NOT NULL,
    base_metrics JSON NULL,
    feature_metrics JSON NULL,
    parameters JSON NULL,
    start_date VARCHAR(32) NULL,
    end_date VARCHAR(32) NULL,
    frequency_minutes INTEGER NULL,
    iterations INTEGER NULL,
    created_at VARCHAR(64) NOT NULL,
    updated_at VARCHAR(64) NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    last_run_at VARCHAR(64) NULL
)
"""


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)
    return value.isoformat()


def _deserialize_datetime(raw: Any) -> datetime:
    if raw in (None, "", b""):
        return datetime.now(UTC)
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=UTC)
        return raw.astimezone(UTC)
    try:
        value = datetime.fromisoformat(str(raw))
    except ValueError:
        return datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)
    return value


def _serialize_list(values: Sequence[str] | None) -> str:
    return json.dumps(list(values or []))


def _serialize_mapping(values: Mapping[str, Any] | None) -> str:
    return json.dumps(dict(values or {}))


def _deserialize_list(raw: Any) -> list[str]:
    if raw in (None, "", b"", []):
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return [str(item) for item in data]
    return []


def _deserialize_dict(raw: Any) -> dict[str, Any]:
    if raw in (None, "", b"", {}):
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    if isinstance(data, Mapping):
        return dict(data)
    return {}


def _deserialize_plan(row: Mapping[str, Any]) -> OptimizerPlan:
    identifier = row.get("id") or row.get("plan_id")
    return OptimizerPlan(
        name=str(row["name"]),
        symbol=str(row["symbol"]),
        algorithm=str(row["algorithm"]),
        base_metrics=_deserialize_list(row.get("base_metrics")),
        feature_metrics=_deserialize_list(row.get("feature_metrics")),
        parameters=_deserialize_dict(row.get("parameters")),
        start_date=str(row.get("start_date") or "") or None,
        end_date=str(row.get("end_date") or "") or None,
        frequency_minutes=_safe_int(row.get("frequency_minutes")),
        iterations=_safe_int(row.get("iterations")),
        created_at=_deserialize_datetime(row.get("created_at")),
        updated_at=_deserialize_datetime(row.get("updated_at")),
        is_active=bool(row.get("is_active")),
        last_run_at=_deserialize_datetime(row.get("last_run_at"))
        if row.get("last_run_at")
        else None,
        id=str(identifier) if identifier is not None else "",
    )


def _safe_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class OptimizerPlanRepository(BaseRepository):
    """Data access helper for optimizer plan persistence."""

    def __init__(self, session_factory, retry_policy=None) -> None:  # type: ignore[override]
        super().__init__(session_factory, retry_policy)
        self._schema_lock = asyncio.Lock()
        self._schema_checked = False
        self._has_plan_id_column = False

    async def ensure_schema(self) -> None:
        async with self._schema_lock:
            if self._schema_checked:
                return
            try:
                await self.execute(OPTIMIZER_PLANS_SCHEMA)
            except Exception as exc:  # noqa: BLE001
                if "AUTO_INCREMENT" in str(exc).upper():
                    fallback_schema = OPTIMIZER_PLANS_SCHEMA.replace(
                        "AUTO_INCREMENT", "AUTOINCREMENT"
                    )
                    await self.execute(fallback_schema)
                else:
                    raise
            try:
                columns = await self.fetch_all("PRAGMA table_info(optimizer_plans)")
            except Exception:  # noqa: BLE001
                columns = []
            self._has_plan_id_column = any(
                column.get("name") == "plan_id" for column in columns
            )
            if any(column.get("name") == "strategy" for column in columns):
                try:
                    await self.execute("ALTER TABLE optimizer_plans DROP COLUMN strategy")
                except Exception:  # noqa: BLE001
                    pass
            self._schema_checked = True

    async def create(self, plan: OptimizerPlan) -> OptimizerPlan:
        await self.ensure_schema()
        legacy_identifier = plan.id or str(uuid4()) if self._has_plan_id_column else None
        if self._has_plan_id_column:
            sql = (
                "INSERT INTO optimizer_plans (plan_id, name, symbol, algorithm, "
                "base_metrics, feature_metrics, parameters, start_date, end_date, "
                "frequency_minutes, iterations, created_at, updated_at, is_active, last_run_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            params: Sequence[Any] = [
                legacy_identifier,
                plan.name,
                plan.symbol,
                plan.algorithm,
                _serialize_list(plan.base_metrics),
                _serialize_list(plan.feature_metrics),
                _serialize_mapping(plan.parameters),
                plan.start_date,
                plan.end_date,
                plan.frequency_minutes,
                plan.iterations,
                _serialize_datetime(plan.created_at),
                _serialize_datetime(plan.updated_at),
                1 if plan.is_active else 0,
                _serialize_datetime(plan.last_run_at),
            ]
        else:
            sql = (
                "INSERT INTO optimizer_plans (name, symbol, algorithm, base_metrics, "
                "feature_metrics, parameters, start_date, end_date, frequency_minutes, "
                "iterations, created_at, updated_at, is_active, last_run_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            params = [
                plan.name,
                plan.symbol,
                plan.algorithm,
                _serialize_list(plan.base_metrics),
                _serialize_list(plan.feature_metrics),
                _serialize_mapping(plan.parameters),
                plan.start_date,
                plan.end_date,
                plan.frequency_minutes,
                plan.iterations,
                _serialize_datetime(plan.created_at),
                _serialize_datetime(plan.updated_at),
                1 if plan.is_active else 0,
                _serialize_datetime(plan.last_run_at),
            ]
        result = await self.execute(sql, params)
        inserted_id = getattr(result, "lastrowid", None)
        refreshed: OptimizerPlan | None = None
        if inserted_id is not None:
            refreshed = await self.get(str(inserted_id))
        elif legacy_identifier is not None:
            refreshed = await self.get(str(legacy_identifier))
        if refreshed is None:
            row = await self.fetch_one(
                "SELECT * FROM optimizer_plans ORDER BY id DESC LIMIT 1"
            )
            if row is not None:
                refreshed = _deserialize_plan(row)
        if refreshed is None:  # pragma: no cover - defensive guard
            raise RuntimeError(f"Optimizer plan {plan.id} was not persisted")
        return refreshed

    async def update(self, plan: OptimizerPlan) -> OptimizerPlan:
        await self.ensure_schema()
        params = [
            plan.name,
            plan.symbol,
            plan.algorithm,
            _serialize_list(plan.base_metrics),
            _serialize_list(plan.feature_metrics),
            _serialize_mapping(plan.parameters),
            plan.start_date,
            plan.end_date,
            plan.frequency_minutes,
            plan.iterations,
            _serialize_datetime(plan.created_at),
            _serialize_datetime(plan.updated_at),
            1 if plan.is_active else 0,
            _serialize_datetime(plan.last_run_at),
        ]
        target_identifier = None
        try:
            target_identifier = str(int(plan.id)) if plan.id else None
        except (TypeError, ValueError):
            target_identifier = None
        if target_identifier is not None:
            sql = (
                "UPDATE optimizer_plans SET "
                "name = ?, "
                "symbol = ?, "
                "algorithm = ?, "
                "base_metrics = ?, "
                "feature_metrics = ?, "
                "parameters = ?, "
                "start_date = ?, "
                "end_date = ?, "
                "frequency_minutes = ?, "
                "iterations = ?, "
                "created_at = ?, "
                "updated_at = ?, "
                "is_active = ?, "
                "last_run_at = ? "
                "WHERE id = ?"
            )
            await self.execute(sql, [*params, int(target_identifier)])
            refreshed = await self.get(target_identifier)
        elif self._has_plan_id_column:
            sql = (
                "UPDATE optimizer_plans SET "
                "name = ?, "
                "symbol = ?, "
                "algorithm = ?, "
                "base_metrics = ?, "
                "feature_metrics = ?, "
                "parameters = ?, "
                "start_date = ?, "
                "end_date = ?, "
                "frequency_minutes = ?, "
                "iterations = ?, "
                "created_at = ?, "
                "updated_at = ?, "
                "is_active = ?, "
                "last_run_at = ? "
                "WHERE plan_id = ?"
            )
            await self.execute(sql, [*params, plan.id])
            refreshed = await self.get(plan.id)
        else:  # pragma: no cover - invalid state guard
            raise ValueError("Optimizer plan missing identifier for update")
        if refreshed is None:  # pragma: no cover - defensive guard
            raise RuntimeError(f"Optimizer plan {plan.id} was not found after update")
        return refreshed

    async def delete(self, plan_id: str) -> bool:
        await self.ensure_schema()
        existing = await self.get(plan_id)
        if existing is None:
            return False
        try:
            identifier = int(plan_id)
        except (TypeError, ValueError):
            identifier = None
        if identifier is not None:
            await self.execute("DELETE FROM optimizer_plans WHERE id = ?", [identifier])
        elif self._has_plan_id_column:
            await self.execute("DELETE FROM optimizer_plans WHERE plan_id = ?", [plan_id])
        else:
            await self.execute("DELETE FROM optimizer_plans WHERE id = ?", [existing.id])
        return True

    async def get(self, plan_id: str) -> OptimizerPlan | None:
        await self.ensure_schema()
        row = None
        try:
            identifier = int(plan_id)
        except (TypeError, ValueError):
            identifier = None
        if identifier is not None:
            row = await self.fetch_one(
                "SELECT * FROM optimizer_plans WHERE id = ?", [identifier]
            )
        if row is None and self._has_plan_id_column:
            row = await self.fetch_one(
                "SELECT * FROM optimizer_plans WHERE plan_id = ?", [plan_id]
            )
        if row is None:
            return None
        return _deserialize_plan(row)

    async def list_plans(self) -> list[OptimizerPlan]:
        await self.ensure_schema()
        rows = await self.fetch_all(
            "SELECT * FROM optimizer_plans ORDER BY updated_at DESC, created_at DESC"
        )
        return [_deserialize_plan(row) for row in rows]

