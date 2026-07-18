"""Persistence helpers for screener results."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping

from ati_shared_sdk.database import BaseRepository

LOGGER = logging.getLogger(__name__)

__all__ = [
    "ScreenerResultRepository",
    "SCREENER_RESULTS_SCHEMA",
    "SCREENER_RESULT_SYMBOLS_SCHEMA",
    "ScreenerResultRecord",
    "ScreenerResultSymbolRecord",
]


SCREENER_RESULTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS screener_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_ref_id INTEGER NOT NULL,
    run_id VARCHAR(64) NOT NULL,
    run_at DATETIME NOT NULL,
    trading_date DATE NOT NULL,
    screener_profile TEXT NULL,
    screener_schedule TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


SCREENER_RESULT_SYMBOLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS screener_result_symbols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    result_ref_id INTEGER NOT NULL,
    symbol VARCHAR(191) NOT NULL,
    rank INTEGER NULL,
    metadata TEXT NULL,
    open_price DOUBLE NULL,
    close_price DOUBLE NULL,
    return_rate DOUBLE NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(result_ref_id) REFERENCES screener_results(id) ON DELETE CASCADE
);
"""


def _serialize_json(value: Mapping[str, Any] | None) -> str | None:
    if value is None:
        return None
    try:
        return json.dumps(value, ensure_ascii=False)
    except TypeError:
        return None


def _deserialize_json(raw: Any) -> dict[str, Any] | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8", errors="ignore")
    else:
        text = str(raw)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, Mapping):
        return dict(payload)
    return None


def _serialize_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _deserialize_datetime(raw: Any) -> datetime | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, datetime):
        return raw
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        try:
            value = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _serialize_date(value: date) -> str:
    return value.isoformat()


def _deserialize_date(raw: Any) -> date | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


@dataclass(slots=True)
class ScreenerResultRecord:
    id: int
    strategy_ref_id: int
    run_id: str
    run_at: datetime
    trading_date: date
    screener_profile: dict[str, Any] | None
    screener_schedule: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


@dataclass(slots=True)
class ScreenerResultSymbolRecord:
    id: int
    result_ref_id: int
    symbol: str
    rank: int | None
    metadata: dict[str, Any] | None
    open_price: float | None
    close_price: float | None
    return_rate: float | None
    created_at: datetime
    updated_at: datetime


class ScreenerResultRepository(BaseRepository):
    """CRUD operations for screener result persistence."""

    _DEFAULT_SORT = "ORDER BY run_at DESC, id DESC"

    async def create_result(
        self,
        *,
        strategy_ref_id: int,
        run_id: str,
        run_at: datetime,
        trading_date: date,
        screener_profile: Mapping[str, Any] | None,
        screener_schedule: Mapping[str, Any] | None,
        symbols: Iterable[Mapping[str, Any]],
    ) -> ScreenerResultRecord:
        symbol_list = list(symbols)
        now = datetime.now(timezone.utc)
        run_at_value = _serialize_datetime(run_at)
        created_at = _serialize_datetime(now)
        updated_at = created_at
        profile_json = _serialize_json(screener_profile)
        schedule_json = _serialize_json(screener_schedule)
        trading_date_value = _serialize_date(trading_date)

        insert_sql = (
            "INSERT INTO screener_results (strategy_ref_id, run_id, run_at, trading_date, "
            "screener_profile, screener_schedule, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        )
        result = await self.execute(
            insert_sql,
            [
                int(strategy_ref_id),
                run_id,
                run_at_value,
                trading_date_value,
                profile_json,
                schedule_json,
                created_at,
                updated_at,
            ],
        )
        result_id = int(result.lastrowid)

        await self._insert_symbols(result_id, symbol_list)
        if symbol_list:
            try:
                LOGGER.warning(
                    "Inserted screener symbols | result_id=%s count=%s sample=%s",
                    result_id,
                    len(symbol_list),
                    symbol_list[0],
                )
            except Exception:
                LOGGER.debug("Failed to log screener symbol insert summary", exc_info=True)
        else:
            LOGGER.warning(
                "Screener run saved with empty symbols | result_id=%s",
                result_id,
            )
        record = await self.get_result(result_id)
        if record is None:  # pragma: no cover - defensive
            raise RuntimeError("Failed to persist screener result")
        return record

    async def _insert_symbols(
        self, result_id: int, symbols: Iterable[Mapping[str, Any]]
    ) -> None:
        now = datetime.now(timezone.utc)
        created_at = _serialize_datetime(now)
        updated_at = created_at
        inserted = 0
        for entry in symbols:
            symbol = str(entry.get("symbol") or "").strip()
            if not symbol:
                continue
            rank_value = entry.get("rank")
            try:
                rank = int(rank_value) if rank_value is not None else None
            except (TypeError, ValueError):
                rank = None
            metadata = entry.get("metadata")
            metadata_json = _serialize_json(metadata) if isinstance(metadata, Mapping) else None
            await self.execute(
                (
                    "INSERT INTO screener_result_symbols "
                    "(result_ref_id, symbol, rank, metadata, open_price, close_price, "
                    "return_rate, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                [
                    int(result_id),
                    symbol,
                    rank,
                    metadata_json,
                    entry.get("open_price"),
                    entry.get("close_price"),
                    entry.get("return_rate"),
                    created_at,
                    updated_at,
                ],
            )
            inserted += 1
        if inserted == 0:
            LOGGER.warning(
                "No screener symbols inserted | result_id=%s", result_id
            )

    async def list_results(self, strategy_ref_id: int) -> list[ScreenerResultRecord]:
        rows = await self.fetch_all(
            "SELECT * FROM screener_results WHERE strategy_ref_id = ? " + self._DEFAULT_SORT,
            (int(strategy_ref_id),),
        )
        return [self._row_to_result(row) for row in rows]

    async def delete_by_strategy(self, strategy_ref_id: int) -> int:
        """Delete all persisted screener results for a strategy.

        Deletes symbol rows explicitly before parent result rows so strategy
        removal does not depend on historical database foreign key cascade
        definitions.
        """

        rows = await self.fetch_all(
            "SELECT id FROM screener_results WHERE strategy_ref_id = ?",
            (int(strategy_ref_id),),
        )
        result_ids = [int(row.get("id")) for row in rows if row.get("id") is not None]
        for result_id in result_ids:
            await self.execute(
                "DELETE FROM screener_result_symbols WHERE result_ref_id = ?",
                (result_id,),
            )
        result = await self.execute(
            "DELETE FROM screener_results WHERE strategy_ref_id = ?",
            (int(strategy_ref_id),),
        )
        return int(result.rowcount or 0)

    async def get_result(self, result_id: int) -> ScreenerResultRecord | None:
        row = await self.fetch_one("SELECT * FROM screener_results WHERE id = ?", (int(result_id),))
        if row is None:
            return None
        return self._row_to_result(row)

    async def get_result_by_run_id(
        self, strategy_ref_id: int, run_id: str
    ) -> ScreenerResultRecord | None:
        row = await self.fetch_one(
            "SELECT * FROM screener_results WHERE strategy_ref_id = ? AND run_id = ?",
            (int(strategy_ref_id), run_id),
        )
        if row is None:
            return None
        return self._row_to_result(row)

    async def list_symbols(self, result_ref_id: int) -> list[ScreenerResultSymbolRecord]:
        rows = await self.fetch_all(
            "SELECT * FROM screener_result_symbols WHERE result_ref_id = ? ORDER BY rank ASC, id ASC",
            (int(result_ref_id),),
        )
        return [self._row_to_symbol(row) for row in rows]

    async def list_pending_price_updates(
        self, trading_date: date
    ) -> list[ScreenerResultSymbolRecord]:
        rows = await self.fetch_all(
            (
                "SELECT srs.* FROM screener_result_symbols srs "
                "JOIN screener_results sr ON sr.id = srs.result_ref_id "
                "WHERE sr.trading_date = ? AND (srs.open_price IS NULL OR srs.close_price IS NULL)"
            ),
            (_serialize_date(trading_date),),
        )
        return [self._row_to_symbol(row) for row in rows]

    async def update_symbol_prices(
        self,
        symbol_id: int,
        *,
        open_price: float | None,
        close_price: float | None,
        return_rate: float | None,
    ) -> None:
        updated_at = _serialize_datetime(datetime.now(timezone.utc))
        await self.execute(
            (
                "UPDATE screener_result_symbols SET open_price = ?, close_price = ?, "
                "return_rate = ?, updated_at = ? WHERE id = ?"
            ),
            [open_price, close_price, return_rate, updated_at, int(symbol_id)],
        )

    @staticmethod
    def _row_to_result(row: Any) -> ScreenerResultRecord:
        data = dict(row) if isinstance(row, Mapping) else dict(row._mapping)
        run_at = _deserialize_datetime(data.get("run_at"))
        trading_date = _deserialize_date(data.get("trading_date"))
        created_at = _deserialize_datetime(data.get("created_at"))
        updated_at = _deserialize_datetime(data.get("updated_at"))
        return ScreenerResultRecord(
            id=int(data.get("id")),
            strategy_ref_id=int(data.get("strategy_ref_id")),
            run_id=str(data.get("run_id")),
            run_at=run_at or datetime.now(timezone.utc),
            trading_date=trading_date or date.today(),
            screener_profile=_deserialize_json(data.get("screener_profile")),
            screener_schedule=_deserialize_json(data.get("screener_schedule")),
            created_at=created_at or datetime.now(timezone.utc),
            updated_at=updated_at or datetime.now(timezone.utc),
        )

    @staticmethod
    def _row_to_symbol(row: Any) -> ScreenerResultSymbolRecord:
        data = dict(row) if isinstance(row, Mapping) else dict(row._mapping)
        created_at = _deserialize_datetime(data.get("created_at"))
        updated_at = _deserialize_datetime(data.get("updated_at"))
        return ScreenerResultSymbolRecord(
            id=int(data.get("id")),
            result_ref_id=int(data.get("result_ref_id")),
            symbol=str(data.get("symbol")),
            rank=int(data["rank"]) if data.get("rank") is not None else None,
            metadata=_deserialize_json(data.get("metadata")),
            open_price=data.get("open_price"),
            close_price=data.get("close_price"),
            return_rate=data.get("return_rate"),
            created_at=created_at or datetime.now(timezone.utc),
            updated_at=updated_at or datetime.now(timezone.utc),
        )
