"""Database-backed helpers for strategy performance analytics."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

from src.orders.models import OrderQuery, OrderRecord, OrderStatus
from src.orders.repository import OrderRepository

from ati_shared_sdk.common.strategy_performance import FillEvent, FillQueryResult, OrderPageResult

LOGGER = logging.getLogger(__name__)

__all__ = [
    "OrdersStrategyPerformanceRepository",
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


def _normalise_string_list(value: Any) -> list[str]:
    loaded = _load_json(value)
    if not isinstance(loaded, list):
        if isinstance(value, list):
            loaded = value
        else:
            return []
    result: list[str] = []
    seen: set[str] = set()
    for item in loaded:
        text = _normalise_identifier(item)
        if text is None or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result






class OrdersStrategyPerformanceRepository:
    """Query helper that maps order rows into performance artefacts."""

    _ORDER_SORT_ASC = "ORDER BY executed_at IS NULL, executed_at ASC, created_at ASC, id ASC"
    _ORDER_SORT_DESC = "ORDER BY executed_at IS NULL, executed_at DESC, created_at DESC, id DESC"

    def __init__(self, session_factory=None, retry_policy=None, *, repository=None) -> None:
        self._orders = repository if repository is not None else OrderRepository(session_factory, retry_policy)

    async def fetch_fills(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
    ) -> FillQueryResult:
        from src.orders.performance_service import PerformanceService
        snapshot = await PerformanceService(self._orders).query(start=start, owners={_normalise_strategy(strategy_id)})
        if snapshot["quality"]["status"] != "COMPLETE":
            raise ValueError("PERFORMANCE_INCOMPLETE")
        fills = [FillEvent(strategy_id=strategy_id, timestamp=e["at"], quantity=float(e["qty"]),
                           price=float(e["price"]), side=e["side"], pnl=float(e["net"]),
                           order_id=e["orderId"], strategy_name=e["name"],
                           metadata={"symbol": e["symbol"], "commission": float(e["fee"]),
                                     "gross_realized_pnl": float(e["gross"]), "pnl_basis": "NET_REALIZED",
                                     "entry_fill_id": e["entryId"], "calculation_version": snapshot["calculationVersion"]})
                 for e in snapshot["events"]]
        return FillQueryResult(fills=fills, last_fill_at=max((e["at"] for e in snapshot["events"]), default=None))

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
            attributed_strategy_id=strategy_value,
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
