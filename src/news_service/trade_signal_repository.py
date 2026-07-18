"""Database repository for news trade signals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, Mapping, Sequence

from ati_shared_sdk.database.repository import BaseRepository
from ati_shared_sdk.database.settings import RetryPolicy

__all__ = ["NewsTradeSignalRecord", "NewsTradeSignalRepository"]

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class NewsTradeSignalRecord:
    """Normalized representation of a persisted news trade signal."""

    signal_id: str
    symbol: str
    action: str
    quantity: float | None
    stop_loss: float | None
    take_profit: float | None
    confidence: float | None
    prompt_template_id: str | None
    news_ref: str | None
    created_at: datetime
    execution_status: str | None
    execution_order_id: int | None
    execution_reason: str | None


class NewsTradeSignalRepository(BaseRepository):
    """Persist and query news trade signals stored in MariaDB."""

    def __init__(self, session_factory, retry_policy: RetryPolicy | None = None) -> None:
        super().__init__(session_factory, retry_policy)

    async def ensure_schema(self) -> None:
        column_types = await self._load_column_types()
        news_ref_type = column_types.get("news_ref")
        if not _needs_longtext_upgrade(news_ref_type):
            return
        sql_statements = [
            "ALTER TABLE news_trade_signal MODIFY COLUMN news_ref LONGTEXT NULL",
            "ALTER TABLE news_trade_signal ALTER COLUMN news_ref TYPE TEXT",
        ]
        for sql in sql_statements:
            try:
                await self.execute(sql)
                return
            except Exception:
                continue
        LOGGER.warning(
            "Failed to upgrade news_trade_signal.news_ref type to long text; current_type=%s",
            news_ref_type,
        )

    async def record_signal(
        self,
        *,
        signal_id: str,
        symbol: str,
        action: str,
        quantity: float | None,
        stop_loss: float | None,
        take_profit: float | None,
        confidence: float | None,
        prompt_template_id: str | None,
        news_ref: str | None,
        created_at: datetime | None = None,
    ) -> None:
        created_at_value = _serialize_datetime(created_at or datetime.now(timezone.utc))
        await self.execute(
            (
                "INSERT INTO news_trade_signal "
                "(signal_id, symbol, action, quantity, stop_loss, take_profit, confidence, "
                "prompt_template_id, news_ref, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            [
                signal_id,
                symbol,
                action,
                quantity,
                stop_loss,
                take_profit,
                confidence,
                prompt_template_id,
                news_ref,
                created_at_value,
            ],
        )

    async def _load_column_types(self) -> dict[str, str]:
        columns: dict[str, str] = {}
        try:
            describe_rows = await self.fetch_all("SHOW COLUMNS FROM news_trade_signal")
        except Exception:
            describe_rows = []
        for row in describe_rows or []:
            field = str(row.get("Field") or row.get("field") or "").strip().lower()
            if not field:
                continue
            column_type = str(row.get("Type") or row.get("type") or "").strip().lower()
            columns[field] = column_type
        if columns:
            return columns
        try:
            pragma_rows = await self.fetch_all("PRAGMA table_info(news_trade_signal)")
        except Exception:
            pragma_rows = []
        for row in pragma_rows or []:
            field = str(row.get("name") or "").strip().lower()
            if not field:
                continue
            column_type = str(row.get("type") or "").strip().lower()
            columns[field] = column_type
        return columns

    async def list_signals(
        self,
        *,
        symbol: str | None,
        execution_status: str | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> Sequence[NewsTradeSignalRecord]:
        filters, params = _build_signal_filters(
            symbol=symbol,
            execution_status=execution_status,
            status=status,
        )
        if filters is None:
            return []

        query = (
            "SELECT s.signal_id, s.symbol, s.action, s.quantity, s.stop_loss, "
            "s.take_profit, s.confidence, s.prompt_template_id, s.news_ref, s.created_at, "
            "e.status AS execution_status, e.order_id AS execution_order_id, e.reason AS execution_reason "
            "FROM news_trade_signal s "
            "LEFT JOIN news_trade_execution e ON e.id = ("
            "SELECT e2.id FROM news_trade_execution e2 "
            "WHERE e2.signal_id = s.signal_id "
            "ORDER BY e2.created_at DESC, e2.id DESC LIMIT 1"
            ") "
            f"WHERE {' AND '.join(filters)} "
            "ORDER BY s.created_at DESC "
            "LIMIT ? OFFSET ?"
        )
        params.extend([int(limit), int(offset)])
        rows = await self.fetch_all(query, params)
        return [_row_to_record(row) for row in rows]

    async def count_signals(
        self,
        *,
        symbol: str | None,
        execution_status: str | None,
        status: str | None,
    ) -> int:
        filters, params = _build_signal_filters(
            symbol=symbol,
            execution_status=execution_status,
            status=status,
        )
        if filters is None:
            return 0
        query = (
            "SELECT COUNT(*) AS total "
            "FROM news_trade_signal s "
            "LEFT JOIN news_trade_execution e ON e.id = ("
            "SELECT e2.id FROM news_trade_execution e2 "
            "WHERE e2.signal_id = s.signal_id "
            "ORDER BY e2.created_at DESC, e2.id DESC LIMIT 1"
            ") "
            f"WHERE {' AND '.join(filters)}"
        )
        row = await self.fetch_one(query, params)
        if row is None:
            return 0
        total = row.get("total")
        try:
            return int(total)
        except (TypeError, ValueError):
            return 0

    async def list_signals_by_ids(
        self,
        signal_ids: Sequence[str],
    ) -> Sequence[NewsTradeSignalRecord]:
        normalized = [str(item).strip() for item in signal_ids if str(item).strip()]
        if not normalized:
            return []
        placeholders = ", ".join("?" for _ in normalized)
        query = (
            "SELECT s.signal_id, s.symbol, s.action, s.quantity, s.stop_loss, "
            "s.take_profit, s.confidence, s.prompt_template_id, s.news_ref, s.created_at, "
            "e.status AS execution_status, e.order_id AS execution_order_id, e.reason AS execution_reason "
            "FROM news_trade_signal s "
            "LEFT JOIN news_trade_execution e ON e.id = ("
            "SELECT e2.id FROM news_trade_execution e2 "
            "WHERE e2.signal_id = s.signal_id "
            "ORDER BY e2.created_at DESC, e2.id DESC LIMIT 1"
            ") "
            f"WHERE s.signal_id IN ({placeholders}) "
            "ORDER BY s.created_at DESC"
        )
        rows = await self.fetch_all(query, normalized)
        return [_row_to_record(row) for row in rows]


def _build_signal_filters(
    *,
    symbol: str | None,
    execution_status: str | None,
    status: str | None,
) -> tuple[list[str], list[Any]] | tuple[None, None]:
    filters: list[str] = ["1 = 1"]
    params: list[Any] = []

    if symbol:
        filters.append("s.symbol = ?")
        params.append(symbol)

    if execution_status:
        filters.append("LOWER(e.status) = ?")
        params.append(execution_status.lower())

    if status:
        normalized = status.strip().lower()
        if normalized == "new":
            filters.append("e.status IS NULL")
        elif normalized == "executed":
            filters.append("e.status IS NOT NULL")
        else:
            return None, None

    return filters, params


def _row_to_record(row: Mapping[str, Any]) -> NewsTradeSignalRecord:
    return NewsTradeSignalRecord(
        signal_id=str(row.get("signal_id", "")),
        symbol=str(row.get("symbol", "")),
        action=str(row.get("action", "")),
        quantity=_coerce_float(row.get("quantity")),
        stop_loss=_coerce_float(row.get("stop_loss")),
        take_profit=_coerce_float(row.get("take_profit")),
        confidence=_coerce_float(row.get("confidence")),
        prompt_template_id=_coerce_optional_str(row.get("prompt_template_id")),
        news_ref=_coerce_optional_str(row.get("news_ref")),
        created_at=_parse_datetime(row.get("created_at")),
        execution_status=_coerce_optional_str(row.get("execution_status")),
        execution_order_id=_coerce_optional_int(row.get("execution_order_id")),
        execution_reason=_coerce_optional_str(row.get("execution_reason")),
    )


def _coerce_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _needs_longtext_upgrade(column_type: str | None) -> bool:
    if column_type is None:
        return False
    normalized = str(column_type).strip().lower()
    if not normalized:
        return False
    return "longtext" not in normalized and "text" not in normalized


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if value in (None, "", b""):
        return datetime.now(timezone.utc)
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
