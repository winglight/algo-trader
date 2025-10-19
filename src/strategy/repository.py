"""Persistence helpers for strategy configurations."""

from __future__ import annotations

import json
from asyncio import Lock
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from pydantic import BaseModel, Field, model_validator

from ..database import BaseRepository
from .registry import StrategyConfigModel, StrategyScheduleModel, TimeWindowModel

__all__ = [
    "StrategyRepository",
    "StrategyRiskSettingsRepository",
    "STRATEGIES_SCHEMA",
    "STRATEGY_RISK_SETTINGS_SCHEMA",
    "StrategyRecord",
    "StrategyRiskSettingsRecord",
    "StrategyRiskSettingsModel",
]


STRATEGIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug VARCHAR(191) NOT NULL UNIQUE,
    strategy_type VARCHAR(191) NOT NULL,
    strategy_origin VARCHAR(32) NOT NULL DEFAULT 'internal',
    title VARCHAR(191) NOT NULL,
    description TEXT NULL,
    file_path TEXT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    parameters TEXT NULL,
    schedule TEXT NULL,
    primary_symbol VARCHAR(191) NULL,
    data_source VARCHAR(191) NULL,
    trigger_count INTEGER NOT NULL DEFAULT 0,
    last_triggered_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


STRATEGY_RISK_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_risk_settings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id INTEGER NOT NULL UNIQUE,
    max_position INTEGER NULL,
    forbid_pyramiding TINYINT(1) NOT NULL DEFAULT 0,
    loss_threshold DOUBLE NULL,
    loss_duration_minutes INTEGER NULL,
    notify_on_breach TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(strategy_id) REFERENCES strategies(id) ON DELETE CASCADE
);
"""


@dataclass(slots=True)
class StrategyRecord:
    """Serializable representation of a persisted strategy."""

    id: int
    slug: str
    strategy_type: str
    strategy_origin: str
    title: str
    description: str | None
    file_path: str | None
    enabled: bool
    parameters: dict[str, Any]
    schedule: StrategyScheduleModel | None
    primary_symbol: str | None
    data_source: str | None
    trigger_count: int
    last_triggered_at: datetime | None
    created_at: datetime
    updated_at: datetime
    db_id: int | None = None

    def __post_init__(self) -> None:
        if self.db_id is None:
            object.__setattr__(self, "db_id", self.id)

    @property
    def strategy_id(self) -> str:
        """Backward compatible alias for the strategy slug."""

        return self.slug

    def to_config(self) -> StrategyConfigModel:
        return StrategyConfigModel(
            id=self.id,
            strategy_id=self.slug,
            strategy_type=self.strategy_type,
            strategy_origin=self.strategy_origin,
            title=self.title,
            description=self.description,
            file_path=self.file_path,
            enabled=self.enabled,
            parameters=dict(self.parameters),
            schedule=self.schedule,
            primary_symbol=self.primary_symbol,
            data_source=self.data_source,
            trigger_count=self.trigger_count,
            last_triggered_at=self.last_triggered_at,
        )


class StrategyRiskSettingsModel(BaseModel):
    id: int | None = Field(
        None,
        description="Database identifier for the persisted risk settings row",
    )
    strategy_id: int
    max_position: int | None = Field(None, description="Maximum concurrent positions")
    forbid_pyramiding: bool = Field(
        False, description="Whether adding to losing positions is disallowed",
    )
    loss_threshold: float | None = Field(
        None, description="Floating loss threshold that triggers enforcement",
    )
    loss_duration_minutes: int | None = Field(
        None, description="Duration in minutes before the floating loss rule triggers",
    )
    notify_on_breach: bool = Field(
        True, description="Whether to raise notifications when a rule triggers",
    )
    created_at: datetime | None = None
    updated_at: datetime | None = None
    db_id: int | None = Field(
        None,
        description="Deprecated alias for :attr:`id`. Will be removed in a future release.",
    )

    @model_validator(mode="after")
    def _synchronize_identifiers(self) -> "StrategyRiskSettingsModel":
        if self.db_id is None:
            self.db_id = self.id
        elif self.id is None:
            self.id = self.db_id
        return self


@dataclass(slots=True)
class StrategyRiskSettingsRecord:
    id: int
    strategy_id: int
    max_position: int | None
    forbid_pyramiding: bool
    loss_threshold: float | None
    loss_duration_minutes: int | None
    notify_on_breach: bool
    created_at: datetime
    updated_at: datetime
    db_id: int | None = None

    def __post_init__(self) -> None:
        if self.db_id is None:
            object.__setattr__(self, "db_id", self.id)

    def to_model(self) -> StrategyRiskSettingsModel:
        return StrategyRiskSettingsModel(
            id=self.id,
            strategy_id=self.strategy_id,
            max_position=self.max_position,
            forbid_pyramiding=self.forbid_pyramiding,
            loss_threshold=self.loss_threshold,
            loss_duration_minutes=self.loss_duration_minutes,
            notify_on_breach=self.notify_on_breach,
            created_at=self.created_at,
            updated_at=self.updated_at,
            db_id=self.db_id,
        )


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_datetime(value: datetime) -> str:
    normalised = _normalize_datetime(value)
    return normalised.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _serialize_datetime(value: datetime | None) -> str:
    value = value or datetime.now(timezone.utc)
    return _format_datetime(value)


def _serialize_optional_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _format_datetime(value)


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


def _deserialize_optional_datetime(raw: Any) -> datetime | None:
    if raw in (None, "", b""):
        return None
    return _deserialize_datetime(raw)


def _normalize_optional_str(value: Any) -> str | None:
    if value in (None, "", b""):
        return None
    text = str(value).strip()
    return text or None


def _normalize_file_path(value: Any) -> str | None:
    path = _normalize_optional_str(value)
    if path is None:
        return None
    return path.replace("\\", "/")


def _coerce_optional_int(value: Any) -> int | None:
    if value in (None, "", b""):
        return None
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _coerce_int_default(value: Any, *, default: int = 0) -> int:
    coerced = _coerce_optional_int(value)
    return coerced if coerced is not None else default


def _coerce_optional_float(value: Any) -> float | None:
    if value in (None, "", b""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_bool(value: Any, *, default: bool) -> bool:
    if value in (None, "", b""):
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "on"}:
        return True
    if text in {"false", "0", "no", "off"}:
        return False
    return default


class StrategyRepository(BaseRepository):
    """CRUD operations for persisted strategy configurations."""

    _DEFAULT_SORT = "ORDER BY created_at DESC, slug"

    def __init__(
        self,
        session_factory,
        retry_policy=None,
        *,
        ensure_schema: bool = False,
    ) -> None:
        super().__init__(session_factory, retry_policy)
        self._ensure_schema_enabled = ensure_schema
        self._schema_initialized = False
        self._schema_lock = Lock()
        self._file_path_column_checked = False
        self._file_path_column_available = False
        self._file_path_lock = Lock()

    async def _ensure_schema(self) -> None:
        if not self._ensure_schema_enabled or self._schema_initialized:
            return
        async with self._schema_lock:
            if self._schema_initialized:
                return
            async with self.session_factory() as session:
                await session.execute(STRATEGIES_SCHEMA)
                await session.commit()
            self._schema_initialized = True

    async def _ensure_file_path_column(self) -> None:
        if self._file_path_column_checked:
            return
        async with self._file_path_lock:
            if self._file_path_column_checked:
                return
            try:
                await self.fetch_one("SELECT file_path FROM strategies LIMIT 0")
            except Exception:  # noqa: BLE001 - fall back to attempting migration
                try:
                    await self.execute(
                        "ALTER TABLE strategies ADD COLUMN file_path TEXT NULL",
                    )
                except Exception:  # noqa: BLE001 - column addition failed
                    self._file_path_column_available = False
                else:
                    self._file_path_column_available = True
            else:
                self._file_path_column_available = True
            finally:
                self._file_path_column_checked = True

    async def save(self, config: StrategyConfigModel) -> StrategyRecord:
        await self._ensure_schema()
        await self._ensure_file_path_column()
        now = datetime.now(timezone.utc)
        params_json = _serialize_parameters(config.parameters)
        schedule_json = _serialize_schedule(config.schedule)
        updated_at = _serialize_datetime(now)
        origin = (config.strategy_origin or "internal").strip() or "internal"
        slug = (config.strategy_id or "").strip()
        if not slug:
            raise ValueError("Strategy configuration requires a non-empty slug")
        primary_symbol_value: Any = config.primary_symbol
        if not primary_symbol_value:
            candidate = (
                config.parameters.get("symbol") if isinstance(config.parameters, Mapping) else None
            )
            if isinstance(candidate, str) and candidate.strip():
                primary_symbol_value = candidate
        primary_symbol = (str(primary_symbol_value).strip() if primary_symbol_value else "") or None
        data_source = (config.data_source or "").strip() or None
        trigger_count = int(config.trigger_count or 0)
        last_triggered_at = _serialize_optional_datetime(config.last_triggered_at)

        include_file_path = self._file_path_column_available
        file_path = _normalize_file_path(config.file_path) if include_file_path else None

        assignments = [
            "slug = ?",
            "strategy_type = ?",
            "strategy_origin = ?",
            "title = ?",
            "description = ?",
        ]
        parameters: list[Any] = [
            slug,
            config.strategy_type,
            origin,
            config.title,
            config.description,
        ]
        if include_file_path:
            assignments.append("file_path = ?")
            parameters.append(file_path)
        assignments.extend(
            [
                "enabled = ?",
                "parameters = ?",
                "schedule = ?",
                "primary_symbol = ?",
                "data_source = ?",
                "trigger_count = ?",
                "last_triggered_at = ?",
                "updated_at = ?",
            ]
        )
        parameters.extend(
            [
                int(config.enabled),
                params_json,
                schedule_json,
                primary_symbol,
                data_source,
                trigger_count,
                last_triggered_at,
                updated_at,
            ]
        )
        where_clauses: list[str] = []
        where_parameters: list[Any] = []
        if config.id is not None:
            where_clauses.append("id = ?")
            where_parameters.append(int(config.id))
        if slug:
            where_clauses.append("slug = ?")
            where_parameters.append(slug)
        if not where_clauses:
            raise ValueError("Strategy configuration requires an identifier to persist")
        update_sql = (
            "UPDATE strategies SET " + ", ".join(assignments) + " WHERE " + " OR ".join(where_clauses)
        )
        try:
            result = await self.execute(update_sql, parameters + where_parameters)
        except Exception as exc:  # pragma: no cover - legacy column support
            message = str(exc).lower()
            if "no such column" in message and "slug" in message:
                legacy_assignments = assignments[1:]
                legacy_parameters = parameters[1:] + [slug]
                legacy_sql = "UPDATE strategies SET " + ", ".join(legacy_assignments) + " WHERE strategy_id = ?"
                result = await self.execute(legacy_sql, legacy_parameters)
            else:
                raise
        if result.rowcount == 0:
            created_at = _serialize_datetime(now)
            columns = [
                "slug",
                "strategy_type",
                "strategy_origin",
                "title",
                "description",
            ]
            values: list[Any] = [
                slug,
                config.strategy_type,
                origin,
                config.title,
                config.description,
            ]
            if include_file_path:
                columns.append("file_path")
                values.append(file_path)
            columns.extend(
                [
                    "enabled",
                    "parameters",
                    "schedule",
                    "primary_symbol",
                    "data_source",
                    "trigger_count",
                    "last_triggered_at",
                    "created_at",
                    "updated_at",
                ]
            )
            values.extend(
                [
                    int(config.enabled),
                    params_json,
                    schedule_json,
                    primary_symbol,
                    data_source,
                    trigger_count,
                    last_triggered_at,
                    created_at,
                    updated_at,
                ]
            )
            placeholders = ", ".join(["?"] * len(columns))
            insert_sql = (
                "INSERT INTO strategies ("
                + ", ".join(columns)
                + ") VALUES ("
                + placeholders
                + ")"
            )
            try:
                await self.execute(insert_sql, values)
            except Exception as exc:  # pragma: no cover - legacy column support
                message = str(exc).lower()
                if "no such column" in message and "slug" in message:
                    legacy_columns = [
                        "strategy_id",
                        "strategy_type",
                        "strategy_origin",
                        "title",
                        "description",
                    ]
                    legacy_values = [
                        slug,
                        config.strategy_type,
                        origin,
                        config.title,
                        config.description,
                    ]
                    if include_file_path:
                        legacy_columns.append("file_path")
                        legacy_values.append(file_path)
                    legacy_columns.extend(
                        [
                            "enabled",
                            "parameters",
                            "schedule",
                            "primary_symbol",
                            "data_source",
                            "trigger_count",
                            "last_triggered_at",
                            "created_at",
                            "updated_at",
                        ]
                    )
                    legacy_values.extend(
                        [
                            int(config.enabled),
                            params_json,
                            schedule_json,
                            primary_symbol,
                            data_source,
                            trigger_count,
                            last_triggered_at,
                            created_at,
                            updated_at,
                        ]
                    )
                    placeholders = ", ".join(["?"] * len(legacy_columns))
                    legacy_insert = (
                        "INSERT INTO strategies ("
                        + ", ".join(legacy_columns)
                        + ") VALUES ("
                        + placeholders
                        + ")"
                    )
                    await self.execute(legacy_insert, legacy_values)
                else:
                    raise
        record = await self.get_record(slug)
        if record is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Strategy {slug} was not persisted")
        return record

    async def get(self, strategy_id: int | str) -> StrategyConfigModel | None:
        record = await self.get_record(strategy_id)
        if record is None:
            return None
        return record.to_config()

    async def get_record(self, strategy_id: int | str) -> StrategyRecord | None:
        attempts: list[tuple[str, tuple[Any, ...]]] = []
        if isinstance(strategy_id, int):
            attempts.append(("SELECT * FROM strategies WHERE id = ?", (strategy_id,)))
            slug = None
        else:
            slug = (str(strategy_id).strip() or None)
            numeric: int | None = None
            if slug is not None and slug.isdigit():
                numeric = int(slug)
                attempts.append(("SELECT * FROM strategies WHERE id = ?", (numeric,)))
        if slug:
            attempts.append(("SELECT * FROM strategies WHERE slug = ?", (slug,)))
            attempts.append(("SELECT * FROM strategies WHERE strategy_id = ?", (slug,)))
        for sql, params in attempts:
            try:
                row = await self.fetch_one(sql, params)
            except Exception as exc:  # pragma: no cover - legacy column support
                message = str(exc).lower()
                if "no such column" in message and any(
                    name in sql.lower() for name in ("slug", "strategy_id")
                ):
                    continue
                raise
            if row is not None:
                return self._row_to_record(row)
        return None

    async def list(self) -> list[StrategyRecord]:
        rows = await self.fetch_all(
            "SELECT * FROM strategies " + self._DEFAULT_SORT
        )
        return [self._row_to_record(row) for row in rows]

    async def delete(self, strategy_id: int | str) -> bool:
        slug = None
        identifier = strategy_id
        if isinstance(identifier, int):
            queries = [("DELETE FROM strategies WHERE id = ?", (identifier,))]
        else:
            slug = str(identifier).strip()
            queries = [("DELETE FROM strategies WHERE slug = ?", (slug,))]
            if slug.isdigit():
                queries.insert(0, ("DELETE FROM strategies WHERE id = ?", (int(slug),)))
        queries.append(("DELETE FROM strategies WHERE strategy_id = ?", (slug or identifier,)))
        for sql, params in queries:
            try:
                result = await self.execute(sql, params)
            except Exception as exc:  # pragma: no cover - legacy column support
                message = str(exc).lower()
                if "no such column" in message and any(
                    name in sql.lower() for name in ("slug", "strategy_id")
                ):
                    continue
                raise
            if result.rowcount:
                return True
        return False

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
        strategy_origin = _normalize_optional_str(data.get("strategy_origin")) or "internal"
        file_path = _normalize_file_path(data.get("file_path"))
        primary_symbol = _normalize_optional_str(data.get("primary_symbol"))
        data_source = _normalize_optional_str(data.get("data_source"))
        trigger_count = _coerce_int_default(data.get("trigger_count"), default=0)
        last_triggered_at = _deserialize_optional_datetime(data.get("last_triggered_at"))
        identifier = _coerce_optional_int(data.get("id"))
        if identifier is None:  # pragma: no cover - legacy rows without numeric id
            identifier = _coerce_int_default(data.get("db_id"), default=0)
        slug = (
            _normalize_optional_str(data.get("slug"))
            or _normalize_optional_str(data.get("strategy_id"))
            or ""
        )
        return StrategyRecord(
            id=int(identifier),
            slug=slug,
            strategy_type=str(data.get("strategy_type")),
            strategy_origin=strategy_origin,
            title=str(data.get("title", "")),
            description=str(description) if description is not None else None,
            file_path=file_path,
            enabled=bool(data.get("enabled", 0)),
            parameters=parameters,
            schedule=schedule,
            primary_symbol=primary_symbol,
            data_source=data_source,
            trigger_count=trigger_count,
            last_triggered_at=last_triggered_at,
            created_at=created_at,
            updated_at=updated_at,
            db_id=identifier,
        )


class StrategyRiskSettingsRepository(BaseRepository):
    """CRUD access for per-strategy risk controls."""

    def __init__(
        self,
        session_factory,
        retry_policy=None,
        *,
        ensure_schema: bool = False,
    ) -> None:
        """Create repository.

        Parameters
        ----------
        ensure_schema:
            When set to ``True`` the repository will attempt to create the
            ``strategy_risk_settings`` table on first use.  The default is
            ``False`` so that production deployments rely on migrations to
            manage the schema and avoid executing SQLite-flavoured DDL against
            MariaDB.
        """
        super().__init__(session_factory, retry_policy)
        self._ensure_schema_enabled = ensure_schema
        self._schema_initialized = False
        self._schema_lock = Lock()

    async def _ensure_schema(self) -> None:
        if not self._ensure_schema_enabled or self._schema_initialized:
            return
        async with self._schema_lock:
            if self._schema_initialized:
                return
            async with self.session_factory() as session:
                await session.execute(STRATEGY_RISK_SETTINGS_SCHEMA)
                await session.commit()
            self._schema_initialized = True

    async def save(self, settings: StrategyRiskSettingsModel) -> StrategyRiskSettingsRecord:
        await self._ensure_schema()
        now = datetime.now(timezone.utc)
        updated_at = _serialize_datetime(now)
        max_position = _coerce_optional_int(settings.max_position)
        loss_threshold = (
            float(settings.loss_threshold)
            if settings.loss_threshold is not None
            else None
        )
        loss_duration = _coerce_optional_int(settings.loss_duration_minutes)
        forbid = int(bool(settings.forbid_pyramiding))
        notify = int(bool(settings.notify_on_breach))
        strategy_fk = int(settings.strategy_id)
        assignments = [
            "max_position = ?",
            "forbid_pyramiding = ?",
            "loss_threshold = ?",
            "loss_duration_minutes = ?",
            "notify_on_breach = ?",
            "updated_at = ?",
        ]
        parameters: list[Any] = [
            max_position,
            forbid,
            loss_threshold,
            loss_duration,
            notify,
            updated_at,
        ]
        where_clauses: list[str] = []
        where_params: list[Any] = []
        if settings.id is not None:
            where_clauses.append("id = ?")
            where_params.append(int(settings.id))
        where_clauses.append("strategy_id = ?")
        where_params.append(strategy_fk)
        update_sql = (
            "UPDATE strategy_risk_settings SET "
            + ", ".join(assignments)
            + " WHERE "
            + " OR ".join(where_clauses)
        )
        result = await self.execute(update_sql, parameters + where_params)
        if result.rowcount == 0:
            created_at = _serialize_datetime(now)
            await self.execute(
                (
                    "INSERT INTO strategy_risk_settings (strategy_id, max_position, "
                    "forbid_pyramiding, loss_threshold, loss_duration_minutes, "
                    "notify_on_breach, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                [
                    strategy_fk,
                    max_position,
                    forbid,
                    loss_threshold,
                    loss_duration,
                    notify,
                    created_at,
                    updated_at,
                ],
            )
        record = await self.get_record(strategy_fk)
        if record is None:  # pragma: no cover - defensive
            raise RuntimeError(
                f"Risk settings for strategy {strategy_fk} were not persisted"
            )
        return record

    async def get(self, strategy_id: int | str) -> StrategyRiskSettingsModel | None:
        await self._ensure_schema()
        record = await self.get_record(strategy_id)
        if record is None:
            return None
        return record.to_model()

    async def get_record(self, strategy_id: int | str) -> StrategyRiskSettingsRecord | None:
        await self._ensure_schema()
        attempts: list[tuple[str, tuple[Any, ...]]] = []
        if isinstance(strategy_id, int):
            attempts.append(("SELECT * FROM strategy_risk_settings WHERE id = ?", (strategy_id,)))
            fk = strategy_id
        else:
            text = str(strategy_id).strip()
            fk = None
            if text.isdigit():
                fk = int(text)
                attempts.append(("SELECT * FROM strategy_risk_settings WHERE id = ?", (fk,)))
            attempts.append(("SELECT * FROM strategy_risk_settings WHERE strategy_id = ?", (text,)))
        if isinstance(fk, int):
            attempts.append(("SELECT * FROM strategy_risk_settings WHERE strategy_id = ?", (fk,)))
        for sql, params in attempts:
            try:
                row = await self.fetch_one(sql, params)
            except Exception as exc:  # pragma: no cover - legacy column support
                message = str(exc).lower()
                if "datatype mismatch" in message and isinstance(params[0], str):
                    continue
                raise
            if row is not None:
                return self._row_to_record(row)
        return None

    async def list(self) -> list[StrategyRiskSettingsRecord]:
        await self._ensure_schema()
        rows = await self.fetch_all("SELECT * FROM strategy_risk_settings")
        return [self._row_to_record(row) for row in rows]

    async def delete(self, strategy_id: int | str) -> bool:
        await self._ensure_schema()
        attempts: list[tuple[str, tuple[Any, ...]]] = []
        if isinstance(strategy_id, int):
            attempts.append(("DELETE FROM strategy_risk_settings WHERE id = ?", (strategy_id,)))
            attempts.append(("DELETE FROM strategy_risk_settings WHERE strategy_id = ?", (strategy_id,)))
        else:
            text = str(strategy_id).strip()
            if text.isdigit():
                numeric = int(text)
                attempts.append(("DELETE FROM strategy_risk_settings WHERE id = ?", (numeric,)))
                attempts.append(("DELETE FROM strategy_risk_settings WHERE strategy_id = ?", (numeric,)))
            attempts.append(("DELETE FROM strategy_risk_settings WHERE strategy_id = ?", (text,)))
        for sql, params in attempts:
            try:
                result = await self.execute(sql, params)
            except Exception as exc:  # pragma: no cover - legacy compatibility
                message = str(exc).lower()
                if "datatype mismatch" in message and isinstance(params[0], str):
                    continue
                raise
            if result.rowcount:
                return True
        return False

    @staticmethod
    def _row_to_record(row: Any) -> StrategyRiskSettingsRecord:
        if isinstance(row, Mapping):
            data = dict(row)
        elif hasattr(row, "_mapping"):
            data = dict(row._mapping)
        elif hasattr(row, "keys") and callable(row.keys):
            keys = row.keys()
            data = {key: row[key] for key in keys}
        else:
            data = dict(row)
        created_at = _deserialize_datetime(data.get("created_at"))
        updated_at = _deserialize_datetime(data.get("updated_at"))
        max_position = _coerce_optional_int(data.get("max_position"))
        loss_threshold = _coerce_optional_float(data.get("loss_threshold"))
        loss_duration = _coerce_optional_int(data.get("loss_duration_minutes"))
        forbid = _coerce_bool(data.get("forbid_pyramiding"), default=False)
        notify = _coerce_bool(data.get("notify_on_breach"), default=True)
        identifier = _coerce_optional_int(data.get("id"))
        if identifier is None:  # pragma: no cover - legacy rows without numeric id
            identifier = _coerce_int_default(data.get("db_id"), default=0)
        strategy_fk = _coerce_optional_int(data.get("strategy_id"))
        if strategy_fk is None:
            legacy_identifier = _normalize_optional_str(data.get("strategy_id"))
            if legacy_identifier and legacy_identifier.isdigit():
                strategy_fk = int(legacy_identifier)
            else:  # pragma: no cover - legacy fallback
                strategy_fk = 0
        return StrategyRiskSettingsRecord(
            id=int(identifier),
            strategy_id=int(strategy_fk),
            max_position=max_position,
            forbid_pyramiding=forbid,
            loss_threshold=loss_threshold,
            loss_duration_minutes=loss_duration,
            notify_on_breach=notify,
            created_at=created_at,
            updated_at=updated_at,
            db_id=identifier,
        )
