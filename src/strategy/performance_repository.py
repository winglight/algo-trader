"""Database-backed helpers for strategy performance analytics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from typing import Any

from src.orders.models import OrderQuery, OrderRecord, OrderStatus
from src.orders.repository import OrderRepository

from .metrics import FillEvent

LOGGER = logging.getLogger(__name__)

__all__ = [
    "StrategyPerformanceRepository",
    "FillQueryResult",
    "OrderPageResult",
]


def _normalise_strategy(strategy_id: int | str) -> str:
    if isinstance(strategy_id, int):
        return str(strategy_id)
    text = str(strategy_id).strip()
    if not text:
        raise ValueError("strategy identifier required")
    return text


def _parse_timestamp(value: Any) -> datetime | None:
    if value in (None, "", b""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _ensure_timezone(value: datetime | None) -> datetime | None:
    """Normalise datetimes so comparisons don't mix naive and aware values."""

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _format_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("start datetime must be timezone-aware")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _load_json(value: Any) -> Any:
    if value in (None, "", b""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None


def _normalise_identifier(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


@dataclass(slots=True)
class FillQueryResult:
    """Collection of fills retrieved for a strategy/period combination."""

    fills: list[FillEvent]
    last_fill_at: datetime | None


@dataclass(slots=True)
class OrderPageResult:
    """Paginated order payload derived from the orders table."""

    items: list[dict[str, Any]]
    total: int
    page: int
    page_size: int
    last_fill_at: datetime | None


class StrategyPerformanceRepository:
    """Query helper that maps order rows into performance artefacts."""

    _ORDER_SORT_ASC = "ORDER BY executed_at IS NULL, executed_at ASC, created_at ASC, id ASC"
    _ORDER_SORT_DESC = "ORDER BY executed_at IS NULL, executed_at DESC, created_at DESC, id DESC"

    def __init__(self, session_factory, retry_policy=None) -> None:
        self._orders = OrderRepository(session_factory, retry_policy)

    async def fetch_fills(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
    ) -> FillQueryResult:
        where_sql, params = await self._build_period_filters(
            start=start,
            end=None,
            filled_only=True,
        )
        sql = "SELECT * FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        sql += f" {self._ORDER_SORT_ASC}"
        rows = await self._orders.fetch_all(sql, params)
        target_owner = _normalise_strategy(strategy_id)
        fills: list[FillEvent] = []
        last_fill: datetime | None = None
        open_lots: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in rows:
            record = OrderRecord.from_row(row)
            timestamp = (
                record.executed_at
                or record.order_timestamp
                or _parse_timestamp(row.get("executed_at"))
                or _parse_timestamp(row.get("created_at"))
            )
            timestamp = _ensure_timezone(timestamp)
            if timestamp is None:
                continue
            quantity = _coerce_float(record.filled_quantity or record.quantity or 0.0)
            if quantity in (None, 0.0):
                continue
            side = record.side.value if record.side is not None else (record.action or "")
            side_value = str(side or "").upper() or "BUY"
            signed_quantity = abs(float(quantity)) if side_value == "BUY" else -abs(float(quantity))
            symbol_key = str(record.symbol or "").strip().upper()
            account_key = _normalise_identifier(record.account) or ""
            lot_key = (symbol_key, account_key)
            lots = open_lots.setdefault(lot_key, [])
            owner_identifier = (
                _normalise_identifier(record.metrics_owner_id)
                or _normalise_identifier(record.strategy)
            )
            closing_owners: set[str] = set()
            remaining = signed_quantity
            while lots and abs(remaining) > 1e-9:
                lot = lots[0]
                lot_remaining = _coerce_float(lot.get("remaining")) or 0.0
                if abs(lot_remaining) <= 1e-9:
                    lots.pop(0)
                    continue
                if lot_remaining * remaining >= 0:
                    break
                matched = min(abs(remaining), abs(lot_remaining))
                lot_owner = _normalise_identifier(lot.get("owner_id"))
                if lot_owner is not None:
                    closing_owners.add(lot_owner)
                if lot_remaining > 0:
                    lot_remaining -= matched
                    remaining += matched
                else:
                    lot_remaining += matched
                    remaining -= matched
                lot["remaining"] = lot_remaining
                if abs(lot_remaining) <= 1e-9:
                    lots.pop(0)
            price = (
                record.fill_price
                or record.avg_fill_price
                or record.limit_price
                or record.price
                or 0.0
            )
            pnl = (
                record.realized_pnl
                if record.realized_pnl is not None
                else record.pnl
                if record.pnl is not None
                else 0.0
            )
            metadata: dict[str, Any] = {
                "order_id": record.id,
                "symbol": record.symbol,
                "quantity": record.quantity,
                "filled_quantity": record.filled_quantity,
                "commission": record.commission,
                "order_source": record.order_source.value if record.order_source else None,
            }
            if record.metrics_owner_id is not None:
                metadata["metrics_owner_id"] = record.metrics_owner_id
            raw_payload = row.get("raw_payload")
            payload = _load_json(raw_payload)
            if payload:
                metadata["raw_payload"] = payload
            clean_metadata = {key: value for key, value in metadata.items() if value is not None}
            if owner_identifier == target_owner:
                fills.append(
                    FillEvent(
                        strategy_id=strategy_id,
                        timestamp=timestamp,
                        quantity=abs(float(quantity)),
                        price=float(price or 0.0),
                        side=side_value,
                        pnl=float(pnl or 0.0),
                        order_id=str(record.id) if record.id is not None else None,
                        metadata=clean_metadata or None,
                        strategy_name=record.strategy_name,
                    )
                )
            elif owner_identifier is None and closing_owners and target_owner in closing_owners:
                owner_count = max(1, len(closing_owners))
                synthetic_metadata = dict(clean_metadata)
                synthetic_metadata["attribution_mode"] = "entry_owner_fallback"
                synthetic_metadata["attributed_owners"] = sorted(closing_owners)
                fills.append(
                    FillEvent(
                        strategy_id=strategy_id,
                        timestamp=timestamp,
                        quantity=abs(float(quantity)) / owner_count,
                        price=float(price or 0.0),
                        side=side_value,
                        pnl=float(pnl or 0.0) / owner_count,
                        order_id=str(record.id) if record.id is not None else None,
                        metadata=synthetic_metadata,
                        strategy_name=None,
                    )
                )
            if abs(remaining) > 1e-9:
                lots.append(
                    {
                        "remaining": remaining,
                        "owner_id": owner_identifier,
                    }
                )
            last_fill = _ensure_timezone(last_fill)
            if last_fill is None or timestamp > last_fill:
                last_fill = timestamp
        LOGGER.info(
            "Fetched %d fills for strategy=%s (start=%s)",
            len(fills),
            strategy_id,
            start.isoformat() if start else None,
        )
        return FillQueryResult(fills=fills, last_fill_at=last_fill)

    async def _build_period_filters(
        self,
        *,
        start: datetime | None,
        end: datetime | None = None,
        filled_only: bool = True,
    ) -> tuple[str, list[Any]]:
        statuses: list[OrderStatus] | None = None
        if filled_only:
            statuses = [OrderStatus.FILLED]
        query = OrderQuery(
            statuses=statuses,
            include_deleted=False,
        )
        where_sql, params = await self._orders._build_filters(query)  # type: ignore[attr-defined]

        conditions: list[str] = []
        if where_sql:
            conditions.append(where_sql)
        if start is not None:
            formatted = _format_datetime(start)
            conditions.append(
                "((executed_at IS NOT NULL AND executed_at >= ?)"
                " OR (executed_at IS NULL AND created_at >= ?))"
            )
            params.extend([formatted, formatted])

        if end is not None:
            formatted = _format_datetime(end)
            conditions.append(
                "((executed_at IS NOT NULL AND executed_at <= ?)"
                " OR (executed_at IS NULL AND created_at <= ?))"
            )
            params.extend([formatted, formatted])
        combined = " AND ".join(conditions)
        return combined, params

    async def fetch_orders_page(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
        filled_only: bool = True,
    ) -> OrderPageResult:
        where_sql, params = await self._build_filters(
            strategy_id,
            start=start,
            end=end,
            filled_only=filled_only,
        )
        
        base_sql = "SELECT * FROM orders"
        if where_sql:
            base_sql += f" WHERE {where_sql}"
        count_sql = f"SELECT COUNT(*) AS total FROM ({base_sql}) AS sub"
        count_rows = await self._orders.fetch_all(count_sql, params)
        total = int(count_rows[0].get("total", 0)) if count_rows else 0
        sql = (
            f"{base_sql} {self._ORDER_SORT_DESC} LIMIT ? OFFSET ?"
        )
        offset = max(page - 1, 0) * page_size
        page_params = list(params) + [page_size, offset]
        rows = await self._orders.fetch_all(sql, page_params)
        items: list[dict[str, Any]] = []
        last_fill: datetime | None = None
        for row in rows:
            record = OrderRecord.from_row(row)
            timestamp = (
                record.executed_at
                or record.order_timestamp
                or _parse_timestamp(row.get("executed_at"))
                or _parse_timestamp(row.get("created_at"))
            )
            timestamp = _ensure_timezone(timestamp)
            updated_marker = _ensure_timezone(_parse_timestamp(row.get("updated_at")))
            last_fill = _ensure_timezone(last_fill)
            for marker in (timestamp, updated_marker):
                if marker and (last_fill is None or marker > last_fill):
                    last_fill = marker
            payload: dict[str, Any] = {
                "id": record.id,
                "symbol": record.symbol,
                "side": record.side.value if record.side else record.action,
                "quantity": record.quantity,
                "filled_quantity": record.filled_quantity,
                "fill_price": record.fill_price,
                "avg_fill_price": record.avg_fill_price,
                "status": record.status.value if record.status else None,
                "executed_at": timestamp.isoformat() if timestamp else None,
                "pnl": record.pnl,
                "realized_pnl": record.realized_pnl,
                "strategy": record.strategy,
                "strategy_name": record.strategy_name,
                "commission": record.commission,
                "order_source": record.order_source.value if record.order_source else None,
                "metrics_owner_id": record.metrics_owner_id,
                "notes": record.notes,
            }
            raw_payload = _load_json(row.get("raw_payload"))
            if raw_payload is not None:
                payload["raw_payload"] = raw_payload
            items.append(payload)
        return OrderPageResult(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            last_fill_at=last_fill,
        )

    async def latest_fill_timestamp(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
    ) -> datetime | None:
        where_sql, params = await self._build_filters(
            strategy_id,
            start=start,
            end=None,
            filled_only=True,
        )
        sql = "SELECT executed_at, created_at, updated_at FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        sql += (
            " ORDER BY updated_at DESC, executed_at IS NULL, executed_at DESC,"
            " created_at DESC, id DESC LIMIT 1"
        )
        rows = await self._orders.fetch_all(sql, params)
        if not rows:
            return None
        row = rows[0]
        return (
            _parse_timestamp(row.get("updated_at"))
            or _parse_timestamp(row.get("executed_at"))
            or _parse_timestamp(row.get("created_at"))
        )

    async def latest_order_activity(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> datetime | None:
        where_sql, params = await self._build_filters(
            strategy_id,
            start=start,
            end=end,
            filled_only=False,
        )
        sql = "SELECT updated_at, executed_at, created_at FROM orders"
        if where_sql:
            sql += f" WHERE {where_sql}"
        sql += (
            " ORDER BY updated_at DESC, executed_at IS NULL, executed_at DESC,"
            " created_at DESC, id DESC LIMIT 1"
        )
        rows = await self._orders.fetch_all(sql, params)
        if not rows:
            return None
        row = rows[0]
        return (
            _parse_timestamp(row.get("updated_at"))
            or _parse_timestamp(row.get("executed_at"))
            or _parse_timestamp(row.get("created_at"))
        )

    async def _build_filters(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None,
        end: datetime | None = None,
        filled_only: bool = True,
    ) -> tuple[str, list[Any]]:
        strategy_value = _normalise_strategy(strategy_id)
        statuses: list[OrderStatus] | None = None
        if filled_only:
            statuses = [OrderStatus.FILLED]
        query = OrderQuery(
            strategy=strategy_value,
            metrics_owner_id=strategy_value,
            statuses=statuses,
            include_deleted=False,
        )
        where_sql, params = await self._orders._build_filters(query)  # type: ignore[attr-defined]
        
        conditions: list[str] = []
        if where_sql:
            conditions.append(where_sql)
        if start is not None:
            formatted = _format_datetime(start)
            conditions.append(
                "((executed_at IS NOT NULL AND executed_at >= ?)"
                " OR (executed_at IS NULL AND created_at >= ?))"
            )
            params.extend([formatted, formatted])
        
        if end is not None:
            formatted = _format_datetime(end)
            conditions.append(
                "((executed_at IS NOT NULL AND executed_at <= ?)"
                " OR (executed_at IS NULL AND created_at <= ?))"
            )
            params.extend([formatted, formatted])
        combined = " AND ".join(conditions)
        return combined, params
