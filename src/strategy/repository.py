"""Persistence helpers for strategy configurations."""

from __future__ import annotations

import json
import logging
from asyncio import Lock
from dataclasses import asdict, dataclass, is_dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from ..database import BaseRepository
from .registry import StrategyConfigModel, StrategyScheduleModel, TimeWindowModel
from .schedule import DEFAULT_TIMEZONE

__all__ = [
    "StrategyRepository",
    "StrategyRiskSettingsRepository",
    "STRATEGIES_SCHEMA",
    "STRATEGY_RISK_SETTINGS_SCHEMA",
    "StrategyRecord",
    "StrategyRiskSettingsRecord",
    "StrategyRiskSettingsModel",
]
LOGGER = logging.getLogger(__name__)

_MISSING_TIMEZONE_WARNING_EMITTED = False

STRATEGIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_type VARCHAR(191) NOT NULL,
    strategy_origin VARCHAR(32) NOT NULL DEFAULT 'internal',
    title VARCHAR(191) NOT NULL,
    description TEXT NULL,
    file_path TEXT NULL,
    enabled TINYINT(1) NOT NULL DEFAULT 1,
    parameters TEXT NULL,
    schedule TEXT NULL,
    scanner_profile TEXT NULL,
    scanner_schedule TEXT NULL,
    scanner_filter_definitions TEXT NULL,
    scanner_tag_filters TEXT NULL,
    child_strategy_type VARCHAR(191) NULL,
    child_parameters TEXT NULL,
    max_children INTEGER NULL,
    selection_limit INTEGER NULL,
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
    strategy_ref_id INTEGER NOT NULL UNIQUE,
    max_position INTEGER NULL,
    forbid_pyramiding TINYINT(1) NOT NULL DEFAULT 0,
    loss_threshold DOUBLE NULL,
    loss_duration_minutes INTEGER NULL,
    notify_on_breach TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(strategy_ref_id) REFERENCES strategies(id) ON DELETE CASCADE
);
"""


@dataclass(slots=True)
class StrategyRecord:
    """Serializable representation of a persisted strategy."""

    id: int
    strategy_type: str
    strategy_origin: str
    title: str
    description: str | None
    file_path: str | None
    enabled: bool
    parameters: dict[str, Any]
    schedule: StrategyScheduleModel | None
    scanner_profile: dict[str, Any] | None
    scanner_schedule: dict[str, Any] | None
    scanner_filter_definitions: dict[str, Any] | None
    child_strategy_type: str | None
    child_parameters: dict[str, Any]
    max_children: int | None
    selection_limit: int | None
    primary_symbol: str | None
    data_source: str | None
    trigger_count: int
    last_triggered_at: datetime | None
    created_at: datetime
    updated_at: datetime
    scanner_tag_filters: dict[str, Any] | None = None
    db_id: int | None = None

    def __post_init__(self) -> None:
        if self.db_id is None:
            object.__setattr__(self, "db_id", self.id)
        if self.child_parameters is None:
            object.__setattr__(self, "child_parameters", {})
        if self.scanner_filter_definitions is None:
            object.__setattr__(self, "scanner_filter_definitions", {})
        if self.scanner_tag_filters is None:
            object.__setattr__(self, "scanner_tag_filters", {})

    @property
    def name(self) -> str:
        """Return the runtime name associated with the strategy instance."""

        return self.title



    def to_config(self) -> StrategyConfigModel:
        return StrategyConfigModel(
            id=self.id,
            strategy_type=self.strategy_type,
            strategy_origin=self.strategy_origin,
            title=self.title,
            description=self.description,
            file_path=self.file_path,
            enabled=self.enabled,
            parameters=dict(self.parameters),
            schedule=self.schedule,
            scanner_profile=dict(self.scanner_profile) if self.scanner_profile else None,
            scanner_schedule=dict(self.scanner_schedule) if self.scanner_schedule else None,
            scanner_filter_definitions=dict(self.scanner_filter_definitions)
            if self.scanner_filter_definitions
            else None,
            scanner_tag_filters=dict(self.scanner_tag_filters)
            if self.scanner_tag_filters
            else None,
            child_strategy_type=self.child_strategy_type,
            child_parameters=dict(self.child_parameters),
            max_children=self.max_children,
            selection_limit=self.selection_limit,
            primary_symbol=self.primary_symbol,
            data_source=self.data_source,
            trigger_count=self.trigger_count,
            last_triggered_at=self.last_triggered_at,
        )


class StrategyRiskSettingsModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: int | None = Field(
        None,
        description="Database identifier for the persisted risk settings row",
    )
    strategy_ref_id: int = Field(
        ...,
        validation_alias=AliasChoices("strategy_ref_id", "strategy_id"),
        description="Foreign key reference to the owning strategy",
    )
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

    @property
    def strategy_id(self) -> int:
        """Backward compatible accessor for the strategy foreign key."""

        return self.strategy_ref_id


@dataclass(slots=True)
class StrategyRiskSettingsRecord:
    id: int
    strategy_ref_id: int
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
            strategy_ref_id=self.strategy_ref_id,
            max_position=self.max_position,
            forbid_pyramiding=self.forbid_pyramiding,
            loss_threshold=self.loss_threshold,
            loss_duration_minutes=self.loss_duration_minutes,
            notify_on_breach=self.notify_on_breach,
            created_at=self.created_at,
            updated_at=self.updated_at,
            db_id=self.db_id,
        )

    @property
    def strategy_id(self) -> int:
        """Backward compatible accessor for the strategy foreign key."""

        return self.strategy_ref_id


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


def _ensure_mapping(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if is_dataclass(value):
        return asdict(value)
    describe = getattr(value, "describe", None)
    if callable(describe):
        try:
            described = describe()
        except Exception:  # pragma: no cover - defensive
            described = None
        if isinstance(described, Mapping):
            return dict(described)
    to_payload = getattr(value, "to_ib_payload", None)
    if callable(to_payload):
        try:
            payload = to_payload()
        except Exception:  # pragma: no cover - defensive
            payload = None
        if isinstance(payload, Mapping):
            return dict(payload)
    return None


def _serialize_optional_mapping(value: Any) -> str | None:
    if value in (None, "", b""):
        return None
    mapping = _ensure_mapping(value)
    if mapping is not None:
        return json.dumps(mapping)
    try:
        return json.dumps(value)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return None


def _deserialize_mapping(raw: Any) -> dict[str, Any] | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(data, Mapping):
        return dict(data)
    return None


def _serialize_schedule(schedule: StrategyScheduleModel | None) -> str | None:
    if schedule is None:
        return None
    windows: list[dict[str, Any]] = []
    for window in schedule.windows:
        start = window.start.strftime("%H:%M:%S") if hasattr(window.start, "strftime") else str(window.start)
        end = window.end.strftime("%H:%M:%S") if hasattr(window.end, "strftime") else str(window.end)
        windows.append({"start": start, "end": end})
    timezone_value = (schedule.timezone or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    payload = {
        "skip_weekends": schedule.skip_weekends,
        "windows": windows,
        "timezone": timezone_value,
    }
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
    timezone_raw = data.get("timezone")
    if isinstance(timezone_raw, str) and timezone_raw.strip():
        timezone_value: str | None = timezone_raw.strip()
        timezone_notice: str | None = None
    else:
        timezone_value = DEFAULT_TIMEZONE
        timezone_notice = (
            "Schedule timezone defaulted to %s; please verify configured windows." % DEFAULT_TIMEZONE
        )
        global _MISSING_TIMEZONE_WARNING_EMITTED
        if not _MISSING_TIMEZONE_WARNING_EMITTED:
            LOGGER.warning(
                "Persisted strategy schedule missing timezone; defaulting to %s", DEFAULT_TIMEZONE
            )
            _MISSING_TIMEZONE_WARNING_EMITTED = True
    return StrategyScheduleModel(
        skip_weekends=skip_weekends,
        windows=windows,
        timezone=timezone_value,
        timezone_notice=timezone_notice,
    )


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

    _DEFAULT_SORT = "ORDER BY created_at DESC, id DESC"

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
        self._scanner_columns_checked = False
        self._scanner_columns_available = False
        self._scanner_columns_lock = Lock()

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

    async def _ensure_scanner_columns(self) -> None:
        if self._scanner_columns_checked:
            return
        async with self._scanner_columns_lock:
            if self._scanner_columns_checked:
                return
            try:
                await self.fetch_one(
                    """
                    SELECT scanner_profile, scanner_schedule, child_strategy_type,
                           scanner_filter_definitions, scanner_tag_filters,
                           child_parameters, max_children, selection_limit
                      FROM strategies
                     LIMIT 0
                    """
                )
            except Exception:
                statements = [
                    "ALTER TABLE strategies ADD COLUMN scanner_profile TEXT NULL",
                    "ALTER TABLE strategies ADD COLUMN scanner_schedule TEXT NULL",
                    "ALTER TABLE strategies ADD COLUMN scanner_filter_definitions TEXT NULL",
                    "ALTER TABLE strategies ADD COLUMN scanner_tag_filters TEXT NULL",
                    "ALTER TABLE strategies ADD COLUMN child_strategy_type VARCHAR(191) NULL",
                    "ALTER TABLE strategies ADD COLUMN child_parameters TEXT NULL",
                    "ALTER TABLE strategies ADD COLUMN max_children INTEGER NULL",
                    "ALTER TABLE strategies ADD COLUMN selection_limit INTEGER NULL",
                ]
                try:
                    for statement in statements:
                        try:
                            await self.execute(statement)
                        except Exception:  # pragma: no cover - defensive
                            continue
                    await self.fetch_one(
                        """
                        SELECT scanner_profile, scanner_schedule, child_strategy_type,
                               scanner_filter_definitions, scanner_tag_filters,
                               child_parameters, max_children, selection_limit
                          FROM strategies
                         LIMIT 0
                        """
                    )
                except Exception:
                    self._scanner_columns_available = False
                else:
                    self._scanner_columns_available = True
            else:
                self._scanner_columns_available = True
            finally:
                self._scanner_columns_checked = True

    async def save(self, config: StrategyConfigModel) -> StrategyRecord:
        await self._ensure_schema()
        await self._ensure_file_path_column()
        await self._ensure_scanner_columns()
        identifier = config.id
        now = datetime.now(timezone.utc)
        params_json = _serialize_parameters(config.parameters)
        schedule_json = _serialize_schedule(config.schedule)
        updated_at = _serialize_datetime(now)
        origin = (config.strategy_origin or "internal").strip() or "internal"
        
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
        include_scanner = self._scanner_columns_available
        scanner_profile_json = _serialize_optional_mapping(config.scanner_profile)
        scanner_schedule_json = _serialize_optional_mapping(config.scanner_schedule)
        scanner_filter_defs_json = _serialize_optional_mapping(config.scanner_filter_definitions)
        scanner_tag_filters_json = _serialize_optional_mapping(config.scanner_tag_filters)
        child_strategy_type = (
            (config.child_strategy_type or "").strip() or None
        )
        child_parameters_json = _serialize_parameters(config.child_parameters or {})
        max_children = _coerce_optional_int(config.max_children)
        selection_limit = _coerce_optional_int(config.selection_limit)

        assignments = [
            "strategy_type = ?",
            "strategy_origin = ?",
            "title = ?",
            "description = ?",
        ]
        parameters: list[Any] = [
            config.strategy_type,
            origin,
            config.title,
            config.description,
        ]
        if include_file_path:
            assignments.append("file_path = ?")
            parameters.append(file_path)
        if include_scanner:
            assignments.extend(
                [
                    "scanner_profile = ?",
                    "scanner_schedule = ?",
                    "scanner_filter_definitions = ?",
                    "scanner_tag_filters = ?",
                    "child_strategy_type = ?",
                    "child_parameters = ?",
                    "max_children = ?",
                    "selection_limit = ?",
                ]
            )
            parameters.extend(
                [
                    scanner_profile_json,
                    scanner_schedule_json,
                    scanner_filter_defs_json,
                    scanner_tag_filters_json,
                    child_strategy_type,
                    child_parameters_json,
                    max_children,
                    selection_limit,
                ]
            )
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

        update_result = None
        if identifier is not None:
            update_sql = "UPDATE strategies SET " + ", ".join(assignments) + " WHERE id = ?"
            update_result = await self.execute(update_sql, parameters + [int(identifier)])

        if update_result is None or update_result.rowcount == 0:
            created_at = _serialize_datetime(now)
            columns = [
                "strategy_type",
                "strategy_origin",
                "title",
                "description",
            ]
            values: list[Any] = [
                config.strategy_type,
                origin,
                config.title,
                config.description,
            ]
            if include_file_path:
                columns.append("file_path")
                values.append(file_path)
            if include_scanner:
                columns.extend(
                    [
                        "scanner_profile",
                        "scanner_schedule",
                        "scanner_filter_definitions",
                        "scanner_tag_filters",
                        "child_strategy_type",
                        "child_parameters",
                        "max_children",
                        "selection_limit",
                    ]
                )
                values.extend(
                    [
                        scanner_profile_json,
                        scanner_schedule_json,
                        scanner_filter_defs_json,
                        scanner_tag_filters_json,
                        child_strategy_type,
                        child_parameters_json,
                        max_children,
                        selection_limit,
                    ]
                )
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
            
            # Execute INSERT statement
            placeholders = ", ".join(["?"] * len(columns))
            insert_sql = f"INSERT INTO strategies ({', '.join(columns)}) VALUES ({placeholders})"
            insert_result = await self.execute(insert_sql, values)
            identifier = insert_result.lastrowid

        # Get the final record
        record = None
        if identifier is not None:
            record = await self.get_record(identifier)
        if record is None:  # pragma: no cover - defensive
            strategy_title = config.title or "Unknown"
            raise RuntimeError(f"Strategy '{strategy_title}' was not persisted")
        return record

    async def get(self, record_id: int) -> StrategyConfigModel | None:
        record = await self.get_record(record_id)
        if record is None:
            return None
        return record.to_config()

    async def get_record(self, record_id: int | str) -> StrategyRecord | None:
        await self._ensure_schema()
        identifier: int | None = None
        if isinstance(record_id, int):
            identifier = record_id
        else:
            text = (record_id or "").strip()
            if not text:
                return None
            if text.isdigit():
                identifier = int(text)
            else:
                return await self.get_by_title(text)

        if identifier is None:
            return None

        row = await self.fetch_one("SELECT * FROM strategies WHERE id = ?", (identifier,))

        if row is None:
            return None
        return self._row_to_record(row)

    async def get_by_title(self, title: str) -> StrategyRecord | None:
        await self._ensure_schema()
        normalised = (title or "").strip()
        if not normalised:
            return None
        row = await self.fetch_one(
            "SELECT * FROM strategies WHERE title = ? ORDER BY updated_at DESC, id DESC LIMIT 1",
            (normalised,),
        )
        if row is None:
            return None
        return self._row_to_record(row)

    async def list(self) -> list[StrategyRecord]:
        rows = await self.fetch_all(
            "SELECT * FROM strategies " + self._DEFAULT_SORT
        )
        return [self._row_to_record(row) for row in rows]

    async def delete(self, record_id: int) -> bool:
        result = await self.execute("DELETE FROM strategies WHERE id = ?", (record_id,))
        return bool(result.rowcount)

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
        scanner_profile = _deserialize_mapping(data.get("scanner_profile"))
        scanner_schedule = _deserialize_mapping(data.get("scanner_schedule"))
        scanner_filter_definitions = _deserialize_mapping(
            data.get("scanner_filter_definitions")
        )
        scanner_tag_filters = _deserialize_mapping(data.get("scanner_tag_filters"))
        child_strategy_type = _normalize_optional_str(data.get("child_strategy_type"))
        child_parameters = _deserialize_parameters(data.get("child_parameters"))
        max_children = _coerce_optional_int(data.get("max_children"))
        selection_limit = _coerce_optional_int(data.get("selection_limit"))
        identifier = _coerce_optional_int(data.get("id"))
        if identifier is None:  # pragma: no cover - legacy rows without numeric id
            identifier = _coerce_int_default(data.get("db_id"), default=0)

        return StrategyRecord(
            id=int(identifier),
            strategy_type=str(data.get("strategy_type")),
            strategy_origin=strategy_origin,
            title=str(data.get("title", "")),
            description=str(description) if description is not None else None,
            file_path=file_path,
            enabled=bool(data.get("enabled", 0)),
            parameters=parameters,
            schedule=schedule,
            scanner_profile=scanner_profile,
            scanner_schedule=scanner_schedule,
            scanner_filter_definitions=scanner_filter_definitions,
            scanner_tag_filters=scanner_tag_filters,
            child_strategy_type=child_strategy_type,
            child_parameters=child_parameters,
            max_children=max_children,
            selection_limit=selection_limit,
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
        strategy_ref = self._coerce_strategy_ref_id(settings.strategy_ref_id)
        if strategy_ref is None:
            raise ValueError("Strategy risk settings require an integer strategy identifier")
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
        where_params: list[Any] = []
        clauses: list[str] = []
        if settings.id is not None:
            clauses.append("id = ?")
            where_params.append(int(settings.id))
        clauses.append("strategy_ref_id = ?")
        where_params.append(strategy_ref)
        update_sql = (
            "UPDATE strategy_risk_settings SET "
            + ", ".join(assignments)
            + " WHERE "
            + " OR ".join(clauses)
        )
        result = await self.execute(update_sql, parameters + where_params)
        if result.rowcount == 0:
            created_at = _serialize_datetime(now)
            await self.execute(
                (
                    "INSERT INTO strategy_risk_settings (strategy_ref_id, max_position, "
                    "forbid_pyramiding, loss_threshold, loss_duration_minutes, "
                    "notify_on_breach, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                [
                    strategy_ref,
                    max_position,
                    forbid,
                    loss_threshold,
                    loss_duration,
                    notify,
                    created_at,
                    updated_at,
                ],
            )
        record = await self.get_record(strategy_ref)
        if record is None:  # pragma: no cover - defensive
            raise RuntimeError(
                f"Risk settings for strategy {strategy_ref} were not persisted"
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
        strategy_ref = self._coerce_strategy_ref_id(strategy_id)
        if strategy_ref is None:
            return None
        row = await self.fetch_one(
            "SELECT * FROM strategy_risk_settings WHERE strategy_ref_id = ?",
            (strategy_ref,),
        )
        if row is None:
            return None
        return self._row_to_record(row)

    async def list(self) -> list[StrategyRiskSettingsRecord]:
        await self._ensure_schema()
        rows = await self.fetch_all("SELECT * FROM strategy_risk_settings")
        return [self._row_to_record(row) for row in rows]

    async def delete(self, strategy_id: int | str) -> bool:
        await self._ensure_schema()
        strategy_ref = self._coerce_strategy_ref_id(strategy_id)
        if strategy_ref is None:
            return False
        result = await self.execute(
            "DELETE FROM strategy_risk_settings WHERE strategy_ref_id = ?",
            (strategy_ref,),
        )
        return bool(result.rowcount)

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
        strategy_fk = _coerce_optional_int(data.get("strategy_ref_id"))
        if strategy_fk is None:
            strategy_fk = _coerce_optional_int(data.get("strategy_id"))
        if strategy_fk is None:
            legacy_identifier = _normalize_optional_str(data.get("strategy_id"))
            if legacy_identifier and legacy_identifier.isdigit():
                strategy_fk = int(legacy_identifier)
            else:  # pragma: no cover - legacy fallback
                strategy_fk = 0
        return StrategyRiskSettingsRecord(
            id=int(identifier),
            strategy_ref_id=int(strategy_fk),
            max_position=max_position,
            forbid_pyramiding=forbid,
            loss_threshold=loss_threshold,
            loss_duration_minutes=loss_duration,
            notify_on_breach=notify,
            created_at=created_at,
            updated_at=updated_at,
            db_id=identifier,
        )

    @staticmethod
    def _coerce_strategy_ref_id(strategy_id: int | str | None) -> int | None:
        if strategy_id is None:
            return None
        if isinstance(strategy_id, int):
            return strategy_id
        text = str(strategy_id).strip()
        if not text:
            return None
        try:
            return int(text)
        except (TypeError, ValueError):
            try:
                return int(float(text))
            except (TypeError, ValueError):
                return None
