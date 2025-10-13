"""Persistence helpers for strategy configurations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from ..database import BaseRepository
from .registry import StrategyConfigModel, StrategyScheduleModel, TimeWindowModel

__all__ = ["StrategyRepository", "STRATEGIES_SCHEMA", "StrategyRecord"]


STRATEGIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    strategy_id VARCHAR(191) NOT NULL PRIMARY KEY,
    strategy_type VARCHAR(191) NOT NULL,
    title VARCHAR(191) NOT NULL,
    description TEXT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    parameters TEXT NULL,
    schedule TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


@dataclass(slots=True)
class StrategyRecord:
    """Serializable representation of a persisted strategy."""

    strategy_id: str
    strategy_type: str
    title: str
    description: str | None
    enabled: bool
    parameters: dict[str, Any]
    schedule: StrategyScheduleModel | None
    created_at: datetime
    updated_at: datetime

    def to_config(self) -> StrategyConfigModel:
        return StrategyConfigModel(
            strategy_id=self.strategy_id,
            strategy_type=self.strategy_type,
            title=self.title,
            description=self.description,
            enabled=self.enabled,
            parameters=dict(self.parameters),
            schedule=self.schedule,
        )


def _serialize_datetime(value: datetime | None) -> str:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        dt = value.replace(tzinfo=timezone.utc)
    else:
        dt = value.astimezone(timezone.utc)
    return dt.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _serialize_parameters(parameters: Mapping[str, Any]) -> str:
    return json.dumps(dict(parameters or {}))


def _deserialize_parameters(raw: Any) -> dict[str, Any]:
    if raw in (None, "", b""):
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


def _serialize_schedule(schedule: StrategyScheduleModel | None) -> str | None:
    if schedule is None:
        return None
    windows: list[dict[str, Any]] = []
    for window in schedule.windows:
        start = window.start.strftime("%H:%M:%S") if hasattr(window.start, "strftime") else str(window.start)
        end = window.end.strftime("%H:%M:%S") if hasattr(window.end, "strftime") else str(window.end)
        windows.append({"start": start, "end": end})
    payload = {"skip_weekends": schedule.skip_weekends, "windows": windows}
    return json.dumps(payload)


def _deserialize_schedule(raw: Any) -> StrategyScheduleModel | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, Mapping):
        data = dict(raw)
    else:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(data, Mapping):
            return None
    skip_weekends = bool(data.get("skip_weekends", True))
    windows_raw = data.get("windows") or []
    windows: list[TimeWindowModel] = []
    if isinstance(windows_raw, list):
        for entry in windows_raw:
            if not isinstance(entry, Mapping):
                continue
            windows.append(
                TimeWindowModel(
                    start=str(entry.get("start", "00:00:00")),
                    end=str(entry.get("end", "23:59:59")),
                )
            )
    return StrategyScheduleModel(skip_weekends=skip_weekends, windows=windows)


def _deserialize_datetime(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    if raw in (None, "", b""):
        return datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class StrategyRepository(BaseRepository):
    """CRUD operations for persisted strategy configurations."""

    _DEFAULT_SORT = "ORDER BY created_at DESC, strategy_id"

    async def save(self, config: StrategyConfigModel) -> StrategyRecord:
        now = datetime.now(timezone.utc)
        params_json = _serialize_parameters(config.parameters)
        schedule_json = _serialize_schedule(config.schedule)
        updated_at = _serialize_datetime(now)
        result = await self.execute(
            (
                "UPDATE strategies SET "
                "strategy_type = ?, title = ?, description = ?, enabled = ?, "
                "parameters = ?, schedule = ?, updated_at = ? "
                "WHERE strategy_id = ?"
            ),
            [
                config.strategy_type,
                config.title,
                config.description,
                int(config.enabled),
                params_json,
                schedule_json,
                updated_at,
                config.strategy_id,
            ],
        )
        if result.rowcount == 0:
            created_at = _serialize_datetime(now)
            await self.execute(
                (
                    "INSERT INTO strategies (strategy_id, strategy_type, title, description, "
                    "enabled, parameters, schedule, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                [
                    config.strategy_id,
                    config.strategy_type,
                    config.title,
                    config.description,
                    int(config.enabled),
                    params_json,
                    schedule_json,
                    created_at,
                    updated_at,
                ],
            )
        record = await self.get_record(config.strategy_id)
        if record is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Strategy {config.strategy_id} was not persisted")
        return record

    async def get(self, strategy_id: str) -> StrategyConfigModel | None:
        record = await self.get_record(strategy_id)
        if record is None:
            return None
        return record.to_config()

    async def get_record(self, strategy_id: str) -> StrategyRecord | None:
        row = await self.fetch_one(
            "SELECT * FROM strategies WHERE strategy_id = ?",
            (strategy_id,),
        )
        if row is None:
            return None
        return self._row_to_record(row)

    async def list(self) -> list[StrategyRecord]:
        rows = await self.fetch_all(
            "SELECT * FROM strategies " + self._DEFAULT_SORT
        )
        return [self._row_to_record(row) for row in rows]

    async def delete(self, strategy_id: str) -> bool:
        result = await self.execute(
            "DELETE FROM strategies WHERE strategy_id = ?",
            (strategy_id,),
        )
        return result.rowcount > 0

    @staticmethod
    def _row_to_record(row: Any) -> StrategyRecord:
        if isinstance(row, Mapping):
            data = dict(row)
        elif hasattr(row, "_mapping"):
            data = dict(row._mapping)  # SQLAlchemy Row exposes mapping via _mapping
        elif hasattr(row, "keys") and callable(row.keys):
            keys = row.keys()
            data = {key: row[key] for key in keys}
        else:
            data = dict(row)
        created_at = _deserialize_datetime(data.get("created_at"))
        updated_at = _deserialize_datetime(data.get("updated_at"))
        schedule = _deserialize_schedule(data.get("schedule"))
        parameters = _deserialize_parameters(data.get("parameters"))
        description = data.get("description")
        return StrategyRecord(
            strategy_id=str(data.get("strategy_id")),
            strategy_type=str(data.get("strategy_type")),
            title=str(data.get("title", "")),
            description=str(description) if description is not None else None,
            enabled=bool(data.get("enabled", 0)),
            parameters=parameters,
            schedule=schedule,
            created_at=created_at,
            updated_at=updated_at,
        )
