"""Database helpers for persisting optimizer plans."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any, Mapping, Sequence

from ..database import BaseRepository
from .plan_store import OptimizerPlan

__all__ = [
    "OptimizerPlanRepository",
    "OPTIMIZER_PLANS_SCHEMA",
]


OPTIMIZER_PLANS_SCHEMA = """
CREATE TABLE IF NOT EXISTS optimizer_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id VARCHAR(191) NOT NULL UNIQUE,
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
    return OptimizerPlan(
        id=str(row["plan_id"]),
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

    async def ensure_schema(self) -> None:
        async with self._schema_lock:
            if self._schema_checked:
                return
            await self.execute(OPTIMIZER_PLANS_SCHEMA)
            try:
                columns = await self.fetch_all("PRAGMA table_info(optimizer_plans)")
            except Exception:  # noqa: BLE001
                columns = []
            column_names = {str(column.get("name")) for column in columns}
            if "plan_id" not in column_names:
                try:
                    await self.execute("ALTER TABLE optimizer_plans ADD COLUMN plan_id VARCHAR(191)")
                    await self.execute(
                        "UPDATE optimizer_plans SET plan_id = CAST(id AS TEXT) WHERE plan_id IS NULL"
                    )
                except Exception:  # noqa: BLE001
                    pass
            if "strategy" in column_names:
                try:
                    await self.execute("ALTER TABLE optimizer_plans DROP COLUMN strategy")
                except Exception:  # noqa: BLE001
                    pass
            self._schema_checked = True

    async def create(self, plan: OptimizerPlan) -> OptimizerPlan:
        await self.ensure_schema()
        sql = (
            "INSERT INTO optimizer_plans (plan_id, name, symbol, algorithm, "
            "base_metrics, feature_metrics, parameters, start_date, end_date, "
            "frequency_minutes, iterations, created_at, updated_at, is_active, last_run_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        await self.execute(
            sql,
            [
                plan.id,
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
            ],
        )
        refreshed = await self.get(plan.id)
        if refreshed is None:  # pragma: no cover - defensive guard
            raise RuntimeError(f"Optimizer plan {plan.id} was not persisted")
        return refreshed

    async def update(self, plan: OptimizerPlan) -> OptimizerPlan:
        await self.ensure_schema()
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
        await self.execute(
            sql,
            [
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
                plan.id,
            ],
        )
        refreshed = await self.get(plan.id)
        if refreshed is None:  # pragma: no cover - defensive guard
            raise RuntimeError(f"Optimizer plan {plan.id} was not found after update")
        return refreshed

    async def delete(self, plan_id: str) -> bool:
        await self.ensure_schema()
        existing = await self.get(plan_id)
        if existing is None:
            return False
        await self.execute("DELETE FROM optimizer_plans WHERE plan_id = ?", [plan_id])
        return True

    async def get(self, plan_id: str) -> OptimizerPlan | None:
        await self.ensure_schema()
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

