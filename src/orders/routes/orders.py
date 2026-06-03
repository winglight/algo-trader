"""Order management API routes for the Orders service."""


from typing import Any, List, Mapping

from datetime import date, datetime, timezone, timedelta
import logging
import re
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.common.schemas import ExitSignal as RuntimeExitSignal
from src.common.schemas import OrderExecutionResult as RuntimeOrderExecutionResult
from src.common.schemas import OrderIntent as RuntimeOrderIntent
from src.common.orders import OrderSide
from src.orders.models import OrderQuery, OrderSource, OrderStatus, OrderType, OrderRecord
from src.orders.repository import OrderRepository
from src.orders.service import (
    BulkCancelResult,
    OrderExecutionError,
    OrderExecutionService,
    OrderNotFoundError,
    OrderSubmission,
)

__all__ = ["router"]


router = APIRouter(tags=["orders"])
LOGGER = logging.getLogger(__name__)
_MARKET_TZ = ZoneInfo("America/New_York")
_FUTURES_ROOT_PATTERN = re.compile(r"^([A-Z]+)[FGHJKMNQUVXZ]\d{1,4}$")
_NUMERIC_STRATEGY_LABEL_PATTERN = re.compile(r"^\d+$")


class OrderSubmissionPayload(BaseModel):
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str | None = None
    exchange: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str = "STK"
    last_trade_date: str | None = None
    strike: float | None = None
    right: str | None = None
    underlying_symbol: str | None = None
    multiplier: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    contract_fingerprint: str | None = None
    command_id: str | None = None
    client_order_id: str | None = None
    order_source: OrderSource | None = None
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None
    parent_order_id: str | None = None
    notes: str | None = None
    raw_payload: dict[str, Any] | None = None
    workflow_id: str | None = Field(default=None, alias="workflowId")
    spec_hash: str | None = Field(default=None, alias="specHash")
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    invoker: str | None = None
    invoker_type: str | None = None
    invoker_price: float | None = None
    metrics_owner_id: str | None = None
    outside_rth: bool | None = Field(default=None, alias="outsideRth")

    model_config = ConfigDict(
        use_enum_values=False,
        extra="allow",
        populate_by_name=True,
    )

    def to_submission(self) -> OrderSubmission:
        data = self.model_dump()
        field_names = set(OrderSubmission.__dataclass_fields__.keys())

        submission_data: dict[str, Any] = {
            key: value for key, value in data.items() if key in field_names
        }

        extras = {key: value for key, value in data.items() if key not in field_names}

        if extras:
            raw_payload = submission_data.get("raw_payload")
            if raw_payload is None:
                submission_data["raw_payload"] = extras
            elif isinstance(raw_payload, dict):
                # Preserve any explicit raw payload data while tracking extras.
                submission_data["raw_payload"] = {**raw_payload, **extras}

        return OrderSubmission(**submission_data)



class CancelAllPayload(BaseModel):
    reason: str | None = None


class OrderExecutionResponse(BaseModel):
    order: dict[str, Any]
    executionResult: dict[str, Any] | None = None


class CancelOrderPayload(BaseModel):
    id: int | None = None
    ib_order_id: str | None = None
    client_order_id: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_identifier(cls, values: Any) -> Any:
        if not any((values.id, values.ib_order_id, values.client_order_id)):
            raise ValueError("at least one identifier must be provided")
        return values


def _get_service(request: Request) -> OrderExecutionService:
    service = getattr(request.app.state, "order_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Orders service unavailable",
        )
    return service


def _get_repository(request: Request) -> OrderRepository:
    repository = getattr(request.app.state, "order_repository", None)
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Order repository unavailable",
        )
    return repository


def _record_payload(record: OrderRecord) -> dict[str, Any]:
    payload = record.as_dict()
    payload["pnl_estimated"] = False
    raw_payload = payload.get("raw_payload")
    metadata: Mapping[str, Any] | None = None
    if isinstance(raw_payload, Mapping):
        metadata_value = raw_payload.get("metadata")
        if isinstance(metadata_value, Mapping):
            metadata = metadata_value
    execution_kind = None
    if isinstance(metadata, Mapping):
        execution_kind = metadata.get("execution_kind") or metadata.get("executionKind")
    if execution_kind is not None:
        payload["execution_kind"] = str(execution_kind)
    if isinstance(raw_payload, Mapping):
        intent_id = raw_payload.get("intent_id") or raw_payload.get("intentId")
        if intent_id is None and isinstance(metadata, Mapping):
            intent_id = metadata.get("intent_id") or metadata.get("intentId")
        if intent_id is not None:
            payload["intent_id"] = str(intent_id)
        exit_id = raw_payload.get("exit_id") or raw_payload.get("exitId")
        if exit_id is None and isinstance(metadata, Mapping):
            exit_id = metadata.get("exit_id") or metadata.get("exitId")
        if exit_id is not None:
            payload["exit_id"] = str(exit_id)
    if isinstance(record.position_opened_at, datetime):
        payload["position_opened_at"] = _to_iso_string(record.position_opened_at)
    return payload


def _record_list_payload(record: OrderRecord) -> dict[str, Any]:
    payload = _record_payload(record)
    list_payload = {
        key: payload.get(key)
        for key in (
            "id",
            "command_id",
            "order_id",
            "client_order_id",
            "ib_order_id",
            "ib_perm_id",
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
            "pnl_estimated",
            "rejection_reason",
            "created_at",
            "updated_at",
            "executed_at",
            "order_timestamp",
            "order_source",
            "source",
            "strategy",
            "strategy_name",
            "rule_id",
            "display_source_label",
            "display_action_label",
            "decision_trace_id",
            "sim_run_id",
            "exec_plan_id",
            "workflow_id",
            "spec_hash",
            "package_id",
            "package_version_id",
            "deployment_id",
            "position_group_id",
            "execution_kind",
            "intent_id",
            "exit_id",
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
        )
        if payload.get(key) is not None
    }
    notes = list_payload.get("notes")
    if isinstance(notes, str):
        note_parts = [
            part.strip()
            for part in notes.split("|")
            if part.strip() and not part.strip().startswith("exit_config:")
        ]
        compact_notes = " | ".join(note_parts) if note_parts else notes
        if len(compact_notes) > 240:
            compact_notes = f"{compact_notes[:237].rstrip()}..."
        list_payload["notes"] = compact_notes
    return list_payload


def _execution_status_for_order(status_value: OrderStatus | None) -> str:
    if status_value in {OrderStatus.SUBMITTED, OrderStatus.PENDING_SUBMIT, OrderStatus.PRESUBMITTED}:
        return "submitted"
    if status_value is OrderStatus.FILLED:
        return "filled"
    if status_value in {OrderStatus.CANCELLED, OrderStatus.API_CANCELLED}:
        return "cancelled"
    if status_value in {OrderStatus.REJECTED, OrderStatus.INACTIVE}:
        return "rejected"
    return "accepted"


def _build_execution_result(
    *,
    record: OrderRecord,
    intent_id: str | None = None,
    exit_id: str | None = None,
) -> dict[str, Any]:
    result = RuntimeOrderExecutionResult(
        executionId=f"order-exec:{record.id or record.command_id or 'unknown'}",
        status=_execution_status_for_order(record.status),
        ts=datetime.now(timezone.utc).isoformat(),
        orderId=str(record.id) if record.id is not None else None,
        intentId=intent_id,
        exitId=exit_id,
        reason=record.rejection_reason,
        metadata={
            "executionKind": "exit" if exit_id else "intent",
            "commandId": record.command_id,
            "decisionTraceId": record.decision_trace_id,
            "simRunId": record.sim_run_id,
            "execPlanId": record.exec_plan_id,
        },
    )
    return result.model_dump(by_alias=True, mode="json")


def _combine_status_filters(request: Request, initial: List[OrderStatus]) -> List[OrderStatus]:
    filters = list(initial)
    for key in ("status", "statuses"):
        for value in request.query_params.getlist(key):
            try:
                status_enum = OrderStatus(value)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Unknown order status: {value}",
                ) from exc
            if status_enum not in filters:
                filters.append(status_enum)
    return filters


def _normalize_utc_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    return None


def _to_iso_string(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_raw_mapping(record: OrderRecord) -> Mapping[str, Any]:
    raw_payload = record.raw_payload
    if isinstance(raw_payload, Mapping):
        return raw_payload
    return {}


def _resolve_first_mapping_value(raw_payload: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in raw_payload:
            return raw_payload[key]
    return None


def _shift_date_key(value: str, days: int) -> str:
    shifted = datetime.strptime(value, "%Y-%m-%d").date() + timedelta(days=days)
    return shifted.isoformat()


def _normalize_business_trade_date(value: str) -> str:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return value
    if parsed.weekday() == 5:
        return _shift_date_key(value, -1)
    if parsed.weekday() == 6:
        return _shift_date_key(value, 1)
    return value


def _resolve_trade_date(value: datetime | None) -> str:
    if value is None:
        return ""
    return _normalize_business_trade_date(value.astimezone(_MARKET_TZ).date().isoformat())


def _resolve_raw_datetime(record: OrderRecord) -> datetime | None:
    raw_payload = _resolve_raw_mapping(record)
    return _normalize_utc_datetime(
        _resolve_first_mapping_value(
            raw_payload,
            (
                "executed_at",
                "executedAt",
                "filled_at",
                "filledAt",
                "fill_time",
                "fillTime",
                "last_fill_time",
                "lastFillTime",
                "trade_time",
                "tradeTime",
                "timestamp",
                "created_at",
                "createdAt",
                "updated_at",
                "updatedAt",
            ),
        )
    )


def _resolve_open_datetime(record: OrderRecord) -> datetime | None:
    raw_payload = _resolve_raw_mapping(record)
    return _normalize_utc_datetime(
        _resolve_first_mapping_value(
            raw_payload,
            (
                "open_datetime",
                "openDateTime",
                "open_date_time",
                "open_date",
                "open_time",
                "open_timestamp",
                "opened_at",
                "open_at",
                "openedAt",
                "openAt",
            ),
        )
    )


def _resolve_order_datetime(record: OrderRecord) -> datetime | None:
    for candidate in (record.executed_at, record.updated_at, record.created_at, _resolve_raw_datetime(record)):
        resolved = _normalize_utc_datetime(candidate)
        if resolved is not None:
            return resolved
    return None


def _resolve_strategy_fields(record: OrderRecord) -> tuple[str | None, str | None]:
    raw_payload = _resolve_raw_mapping(record)
    strategy = record.strategy
    strategy_name = record.strategy_name
    raw_strategy = _resolve_first_mapping_value(raw_payload, ("strategy", "strategy_name", "strategyName"))
    if isinstance(raw_strategy, str) and raw_strategy.strip():
        if strategy is None:
            strategy = raw_strategy.strip()
        if raw_strategy != strategy and strategy_name is None:
            strategy_name = raw_strategy.strip()
        if raw_strategy == strategy and strategy_name is None and "strategyName" in raw_payload:
            raw_name = raw_payload.get("strategyName")
            if isinstance(raw_name, str) and raw_name.strip():
                strategy_name = raw_name.strip()
    raw_name = _resolve_first_mapping_value(raw_payload, ("strategyName",))
    if isinstance(raw_name, str) and raw_name.strip():
        strategy_name = raw_name.strip()
    return strategy, strategy_name


def _resolve_instrument(record: OrderRecord) -> str | None:
    if record.sec_type:
        return record.sec_type
    raw_payload = _resolve_raw_mapping(record)
    value = _resolve_first_mapping_value(
        raw_payload,
        (
            "instrument",
            "instrument_type",
            "instrumentType",
            "secType",
            "security_type",
            "securityType",
            "asset",
            "asset_class",
            "assetClass",
            "product_type",
            "productType",
        ),
    )
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_base_symbol(symbol: str | None) -> str:
    if symbol is None:
        return ""
    upper = symbol.strip().upper()
    if not upper:
        return ""
    futures_match = _FUTURES_ROOT_PATTERN.match(upper)
    if futures_match:
        return futures_match.group(1)
    letters_match = re.match(r"^[A-Z]+", upper)
    return letters_match.group(0) if letters_match else upper


def _matches_symbol_filter(symbol_filter: str | None, symbol: str | None) -> bool:
    if not symbol_filter:
        return True
    normalized = symbol_filter.strip().upper()
    if not normalized:
        return True
    is_prefix = normalized.endswith("*")
    query = normalized[:-1] if is_prefix else normalized
    base_symbol = _extract_base_symbol(symbol)
    if is_prefix:
        return base_symbol.startswith(query)
    return base_symbol == query


def _resolve_strategy_label(trade: Mapping[str, Any]) -> str:
    strategy_name = trade.get("StrategyName")
    strategy = trade.get("Strategy")
    if isinstance(strategy_name, str) and strategy_name.strip():
        return strategy_name.strip()
    if isinstance(strategy, str) and strategy.strip():
        return strategy.strip()
    return ""


def _clean_strategy_labels(values: list[str]) -> list[str]:
    labels: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        labels.append(text)
    human_labels = [
        item for item in labels if _NUMERIC_STRATEGY_LABEL_PATTERN.fullmatch(item) is None
    ]
    return human_labels or labels


def _resolve_trade_strategy_labels(trade: Mapping[str, Any]) -> list[str]:
    raw_name_values: list[str] = []
    raw_names = trade.get("AttributedStrategyNames")
    if isinstance(raw_names, list):
        for item in raw_names:
            raw_name_values.append(str(item))
    if not raw_name_values:
        fallback_label = _resolve_strategy_label(trade)
        if fallback_label:
            raw_name_values.append(fallback_label)
    return _clean_strategy_labels(raw_name_values)


def _coerce_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed


def _resolve_trade_multiplier(record: OrderRecord) -> float:
    raw_payload = _resolve_raw_mapping(record)
    raw_multiplier = _resolve_first_mapping_value(
        raw_payload,
        ("multiplier", "price_multiplier", "priceMultiplier", "contract_multiplier", "contractMultiplier"),
    )
    parsed = _coerce_float(raw_multiplier)
    if parsed is None or parsed <= 0:
        return 1.0
    return parsed


def _resolve_trade_amount(record: OrderRecord) -> float | None:
    quantity = _coerce_float(
        record.filled_quantity if record.filled_quantity is not None else record.quantity
    )
    if quantity is None or quantity <= 0:
        return None
    price = None
    for candidate in (
        record.avg_fill_price,
        record.fill_price,
        record.price,
        record.limit_price,
        record.stop_price,
    ):
        price = _coerce_float(candidate)
        if price is not None and price > 0:
            break
    if price is None or price <= 0:
        return None
    amount = abs(quantity) * abs(price) * _resolve_trade_multiplier(record)
    return amount if amount > 0 else None


def _resolve_net_roi(net_pnl: Any, trade_amount: Any) -> float | None:
    pnl_value = _coerce_float(net_pnl)
    amount_value = _coerce_float(trade_amount)
    if pnl_value is None or amount_value is None or amount_value <= 0:
        return None
    return pnl_value / amount_value


def _resolve_trade_side(record: OrderRecord) -> str:
    side_value = getattr(record.side, "value", record.side)
    return "Sell" if str(side_value or "").lower() == "sell" else "Buy"


def _build_pnl_calendar_trade(record: OrderRecord) -> dict[str, Any]:
    date_time = _resolve_order_datetime(record)
    strategy, strategy_name = _resolve_strategy_fields(record)
    trade_amount = _resolve_trade_amount(record)
    realized_pnl = float(record.realized_pnl if record.realized_pnl is not None else (record.pnl or 0))
    return {
        "TransactionID": str(record.id) if record.id is not None else (record.command_id or ""),
        "Symbol": record.symbol or "",
        "TradeDate": _resolve_trade_date(date_time),
        "DateTime": _to_iso_string(date_time) or "",
        "Quantity": record.filled_quantity if record.filled_quantity is not None else (record.quantity or 0),
        "FifoPnlRealized": realized_pnl,
        "Buy/Sell": _resolve_trade_side(record),
        "OpenDateTime": _to_iso_string(record.position_opened_at or _resolve_open_datetime(record)),
        "TradeAmount": trade_amount,
        "NetRoi": _resolve_net_roi(realized_pnl, trade_amount),
        "Instrument": _resolve_instrument(record),
        "Strategy": strategy,
        "StrategyName": strategy_name,
        "PositionSide": record.position_side,
        "AttributedStrategyIds": list(record.entry_strategy_ids or []),
        "AttributedStrategyNames": list(record.entry_strategy_names or []),
        "DisplaySourceLabel": record.display_source_label,
        "DisplayActionLabel": record.display_action_label,
    }


def _infer_open_datetimes(trades: list[dict[str, Any]]) -> None:
    symbol_timeline: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        symbol = str(trade.get("Symbol") or "")
        symbol_timeline.setdefault(symbol, []).append(trade)
    for timeline in symbol_timeline.values():
        timeline.sort(key=lambda item: str(item.get("DateTime") or ""))
        for index, trade in enumerate(timeline):
            if trade.get("OpenDateTime"):
                continue
            target_time = _normalize_utc_datetime(trade.get("DateTime"))
            if target_time is None:
                continue
            opposite_side = "Buy" if trade.get("Buy/Sell") == "Sell" else "Sell"
            candidate: dict[str, Any] | None = None
            for previous in timeline[:index]:
                if previous.get("Buy/Sell") != opposite_side:
                    continue
                previous_time = _normalize_utc_datetime(previous.get("DateTime"))
                if previous_time is None or previous_time > target_time:
                    continue
                candidate = previous
            trade["OpenDateTime"] = candidate.get("DateTime") if candidate is not None else None


def _to_day_start_utc(value: date) -> datetime:
    return datetime(value.year, value.month, value.day, tzinfo=_MARKET_TZ).astimezone(timezone.utc)


def _month_bounds(value: date) -> tuple[date, date]:
    month_start = date(value.year, value.month, 1)
    if value.month == 12:
        next_month = date(value.year + 1, 1, 1)
    else:
        next_month = date(value.year, value.month + 1, 1)
    return month_start, next_month - timedelta(days=1)


def _build_pnl_calendar_overview(
    records: list[OrderRecord],
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    mapped_trades = [_build_pnl_calendar_trade(record) for record in records]
    strategy_options = sorted(
        {
            label
            for trade in mapped_trades
            for label in _resolve_trade_strategy_labels(trade)
            if label
        }
    )
    base_symbol_options = sorted({_extract_base_symbol(str(trade.get("Symbol") or "")) for trade in mapped_trades if _extract_base_symbol(str(trade.get("Symbol") or ""))})

    filtered_trades: list[dict[str, Any]] = []
    for trade in mapped_trades:
        trade_date = str(trade.get("TradeDate") or "")
        if start is not None and trade_date and trade_date < start.isoformat():
            continue
        if end is not None and trade_date and trade_date > end.isoformat():
            continue
        if (start is not None or end is not None) and not trade_date:
            continue
        if not _matches_symbol_filter(symbol_filter, str(trade.get("Symbol") or "")):
            continue
        if strategy_filter and strategy_filter != "all" and strategy_filter not in _resolve_trade_strategy_labels(trade):
            continue
        filtered_trades.append(trade)

    group_map: dict[str, dict[str, Any]] = {}
    day_store: dict[str, dict[str, Any]] = {}

    for trade in filtered_trades:
        trade_date = str(trade.get("TradeDate") or "")
        if not trade_date:
            continue
        symbol = str(trade.get("Symbol") or "—")
        instrument = trade.get("Instrument")
        key = f"{trade_date}__{symbol}"
        pnl = float(trade.get("FifoPnlRealized") or 0)
        side = str(trade.get("PositionSide") or ("Long" if trade.get("Buy/Sell") == "Buy" else "Short"))

        group = group_map.get(key)
        if group is None:
            group = {
                "key": key,
                "date": trade_date,
                "symbol": symbol,
                "instrument": instrument,
                "side": side,
                "tradeTimes": 0,
                "netPnl": 0.0,
                "winCount": 0,
                "absPnl": 0.0,
                "tradeAmount": 0.0,
                "openDateTime": trade.get("OpenDateTime"),
                "trades": [],
            }
            group_map[key] = group

        group["tradeTimes"] += 1
        group["netPnl"] += pnl
        group["winCount"] += 1 if pnl > 0 else 0
        group["absPnl"] += abs(pnl)
        group["tradeAmount"] += float(trade.get("TradeAmount") or 0)
        if not group.get("instrument") and instrument:
            group["instrument"] = instrument
        open_date_time = trade.get("OpenDateTime")
        if open_date_time and (not group.get("openDateTime") or str(open_date_time) < str(group.get("openDateTime"))):
            group["openDateTime"] = open_date_time
        group["trades"].append(trade)

        day = day_store.get(trade_date)
        if day is None:
            day = {
                "date": trade_date,
                "netPnl": 0.0,
                "tradeCount": 0,
                "symbolCount": 0,
                "winRate": None,
                "roi": None,
                "trades": [],
                "groups": [],
                "_symbolSet": set(),
                "_winCount": 0,
                "_tradeAmount": 0.0,
            }
            day_store[trade_date] = day

        day["netPnl"] += pnl
        day["tradeCount"] += 1
        day["_winCount"] += 1 if pnl > 0 else 0
        day["_tradeAmount"] += float(trade.get("TradeAmount") or 0)
        day["trades"].append(trade)
        day["_symbolSet"].add(symbol)

    for group in group_map.values():
        group["netRoi"] = _resolve_net_roi(group.get("netPnl"), group.get("tradeAmount"))
        group["roi"] = group["netRoi"]
        day = day_store.get(str(group["date"]))
        if day is not None:
            day["groups"].append(group)

    day_items: list[dict[str, Any]] = []
    for trade_date in sorted(day_store.keys()):
        day = day_store[trade_date]
        symbol_set = day.pop("_symbolSet")
        win_count = day.pop("_winCount")
        trade_amount = day.pop("_tradeAmount")
        day["symbolCount"] = len(symbol_set)
        day["winRate"] = (win_count / day["tradeCount"]) if day["tradeCount"] else None
        day["roi"] = (day["netPnl"] / trade_amount) if trade_amount else None
        day["groups"] = sorted(day["groups"], key=lambda item: float(item["netPnl"]), reverse=True)
        day_items.append(day)

    trade_dates = [item["date"] for item in day_items]
    month_label = month_anchor.strftime("%Y-%m")

    month_net_pnl = 0.0
    month_trade_count = 0
    month_win_count = 0
    month_trade_amount = 0.0
    month_symbols: set[str] = set()
    for day in day_items:
        if not str(day["date"]).startswith(month_label):
            continue
        month_net_pnl += float(day["netPnl"])
        month_trade_count += int(day["tradeCount"])
        month_win_count += len([trade for trade in day["trades"] if float(trade.get("FifoPnlRealized") or 0) > 0])
        month_trade_amount += sum(float(trade.get("TradeAmount") or 0) for trade in day["trades"])
        month_symbols.update(str(trade.get("Symbol") or "") for trade in day["trades"])

    month_summary = {
        "netPnl": month_net_pnl,
        "tradeCount": month_trade_count,
        "symbolCount": len(month_symbols),
        "winRate": (month_win_count / month_trade_count) if month_trade_count else None,
        "roi": (month_net_pnl / month_trade_amount) if month_trade_amount else None,
    }

    total_trades = len(filtered_trades)
    net_pnl = 0.0
    win_count = 0
    loss_count = 0
    total_win = 0.0
    total_loss = 0.0
    duration_sum = 0.0
    duration_count = 0
    for trade in filtered_trades:
        pnl = float(trade.get("FifoPnlRealized") or 0)
        net_pnl += pnl
        if pnl > 0:
            win_count += 1
            total_win += pnl
        elif pnl < 0:
            loss_count += 1
            total_loss += pnl
        open_time = _normalize_utc_datetime(trade.get("OpenDateTime"))
        close_time = _normalize_utc_datetime(trade.get("DateTime"))
        if open_time is not None and close_time is not None and close_time >= open_time:
            duration_sum += (close_time - open_time).total_seconds() / 60
            duration_count += 1

    cumulative = 0.0
    peak = 0.0
    max_drawdown = 0.0
    day_win_count = 0
    day_loss_count = 0
    day_flat_count = 0
    daily_net_values: list[float] = []
    for day in day_items:
        daily_net = float(day["netPnl"])
        daily_net_values.append(daily_net)
        cumulative += daily_net
        peak = max(peak, cumulative)
        max_drawdown = min(max_drawdown, cumulative - peak)
        if daily_net > 0:
            day_win_count += 1
        elif daily_net < 0:
            day_loss_count += 1
        else:
            day_flat_count += 1

    trade_flat_count = total_trades - win_count - loss_count
    avg_win = (total_win / win_count) if win_count else None
    avg_loss = (abs(total_loss) / loss_count) if loss_count else None
    stats = {
        "netPnl": net_pnl,
        "totalTrades": total_trades,
        "winRate": (win_count / total_trades) if total_trades else None,
        "avgTradePnl": (net_pnl / total_trades) if total_trades else None,
        "profitFactor": (total_win / abs(total_loss)) if total_loss else None,
        "avgWinLossRatio": (avg_win / avg_loss) if avg_win is not None and avg_loss else None,
        "maxDrawdown": max_drawdown if trade_dates else None,
        "avgDurationMinutes": (duration_sum / duration_count) if duration_count else None,
        "avgDailyPnl": (net_pnl / len(trade_dates)) if trade_dates else None,
        "profitDayRate": (day_win_count / len(trade_dates)) if trade_dates else None,
        "winCount": win_count,
        "lossCount": loss_count,
        "flatCount": trade_flat_count,
        "dayWinCount": day_win_count,
        "dayLossCount": day_loss_count,
        "dayFlatCount": day_flat_count,
    }

    daily_labels = [trade_date[5:] for trade_date in trade_dates]
    daily_cumulative: list[float] = []
    daily_drawdown: list[float] = []
    cumulative = 0.0
    peak = 0.0
    for value in daily_net_values:
        cumulative += value
        daily_cumulative.append(cumulative)
        peak = max(peak, cumulative)
        daily_drawdown.append(cumulative - peak)

    duration_buckets = [
        ("0-15m", 0, 15),
        ("15-30m", 15, 30),
        ("30-60m", 30, 60),
        ("1-2h", 60, 120),
        ("2-4h", 120, 240),
        ("4h+", 240, float("inf")),
    ]
    duration_stats = [{"net": 0.0, "trades": 0, "wins": 0} for _ in duration_buckets]
    hour_stats = [{"net": 0.0, "trades": 0, "wins": 0} for _ in range(24)]
    symbol_pnl_map: dict[str, float] = {}
    symbol_stats_map: dict[str, dict[str, Any]] = {}
    week_map: dict[str, dict[str, Any]] = {}

    for trade in filtered_trades:
        pnl = float(trade.get("FifoPnlRealized") or 0)
        open_time = _normalize_utc_datetime(trade.get("OpenDateTime"))
        close_time = _normalize_utc_datetime(trade.get("DateTime"))
        if open_time is not None and close_time is not None and close_time >= open_time:
            duration = (close_time - open_time).total_seconds() / 60
            for index, (_, minimum, maximum) in enumerate(duration_buckets):
                if minimum <= duration < maximum:
                    duration_stats[index]["net"] += pnl
                    duration_stats[index]["trades"] += 1
                    duration_stats[index]["wins"] += 1 if pnl > 0 else 0
                    break

        if close_time is not None:
            hour = close_time.astimezone(_MARKET_TZ).hour
            hour_stats[hour]["net"] += pnl
            hour_stats[hour]["trades"] += 1
            hour_stats[hour]["wins"] += 1 if pnl > 0 else 0

        base_symbol = _extract_base_symbol(str(trade.get("Symbol") or "—"))
        symbol_pnl_map[base_symbol] = symbol_pnl_map.get(base_symbol, 0.0) + pnl
        symbol_stats = symbol_stats_map.setdefault(base_symbol, {"net": 0.0, "profit": 0.0, "loss": 0.0, "trades": 0})
        symbol_stats["net"] += pnl
        symbol_stats["trades"] += 1
        if pnl > 0:
            symbol_stats["profit"] += pnl
        elif pnl < 0:
            symbol_stats["loss"] += pnl

        trade_date = str(trade.get("TradeDate") or "")
        if trade_date:
            parsed_trade_date = datetime.strptime(trade_date, "%Y-%m-%d").date()
            week_start = parsed_trade_date - timedelta(days=parsed_trade_date.weekday())
            week_key = week_start.isoformat()
            week_stats = week_map.setdefault(
                week_key,
                {"net": 0.0, "trades": 0, "wins": 0, "losses": 0, "profitAmount": 0.0, "lossAmount": 0.0},
            )
            week_stats["net"] += pnl
            week_stats["trades"] += 1
            if pnl > 0:
                week_stats["wins"] += 1
                week_stats["profitAmount"] += pnl
            elif pnl < 0:
                week_stats["losses"] += 1
                week_stats["lossAmount"] += abs(pnl)

    symbol_entries = list(symbol_pnl_map.items())
    top_profit = [item for item in sorted(symbol_entries, key=lambda value: value[1], reverse=True) if item[1] > 0][:5]
    top_loss = [item for item in sorted(symbol_entries, key=lambda value: value[1]) if item[1] < 0][:5]
    symbol_labels = [item[0] for item in [*top_profit, *top_loss]]
    symbol_net = [item[1] for item in [*top_profit, *top_loss]]
    symbol_stats_entries = list(symbol_stats_map.items())
    top_profitable_symbols = [
        {"symbol": symbol, **values}
        for symbol, values in sorted(symbol_stats_entries, key=lambda item: item[1]["profit"], reverse=True)
        if values["profit"] > 0
    ][:5]
    most_loss_symbols = [
        {"symbol": symbol, **values}
        for symbol, values in sorted(symbol_stats_entries, key=lambda item: item[1]["loss"])
        if values["loss"] < 0
    ][:5]
    weekly_entries = sorted(week_map.items(), key=lambda item: item[0])

    charts = {
        "dailyNet": {"labels": daily_labels, "data": daily_net_values},
        "dailyCumulative": {"labels": daily_labels, "data": daily_cumulative},
        "drawdown": {"labels": daily_labels, "data": daily_drawdown},
        "durationPerformance": {
            "labels": [label for label, _, _ in duration_buckets],
            "net": [item["net"] for item in duration_stats],
            "winRate": [(item["wins"] / item["trades"]) if item["trades"] else 0 for item in duration_stats],
        },
        "timePerformance": {
            "labels": [f"{hour:02d}:00" for hour in range(24)],
            "net": [item["net"] for item in hour_stats],
            "winRate": [(item["wins"] / item["trades"]) if item["trades"] else 0 for item in hour_stats],
        },
        "symbolPerformance": {"labels": symbol_labels, "data": symbol_net},
        "topProfitableSymbols": top_profitable_symbols,
        "mostLossSymbols": most_loss_symbols,
        "weeklyStats": {
            "labels": [week[5:] for week, _ in weekly_entries],
            "net": [values["net"] for _, values in weekly_entries],
            "tradeCount": [values["trades"] for _, values in weekly_entries],
            "winRate": [(values["wins"] / values["trades"]) if values["trades"] else 0 for _, values in weekly_entries],
            "profitAmount": [values["profitAmount"] for _, values in weekly_entries],
            "lossAmount": [values["lossAmount"] for _, values in weekly_entries],
            "avgWinLossRatio": [
                ((values["profitAmount"] / values["wins"]) / (values["lossAmount"] / values["losses"]))
                if values["wins"] and values["losses"] and values["lossAmount"]
                else None
                for _, values in weekly_entries
            ],
        },
    }

    return {
        "trades": filtered_trades,
        "month_anchor": month_anchor.isoformat(),
        "strategy_options": strategy_options,
        "base_symbol_options": base_symbol_options,
        "trade_dates": trade_dates,
        "days": day_items,
        "month_summary": month_summary,
        "stats": stats,
        "charts": charts,
    }


@router.get("/orders", summary="List orders with optional filters")
async def list_orders(
    request: Request,
    command_id: str | None = Query(None, description="Filter by command id"),
    symbol: str | None = Query(None, description="Filter by symbol"),
    decision_trace_id: str | None = Query(None, description="Filter by decision trace id"),
    sim_run_id: str | None = Query(None, description="Filter by simulation run id"),
    exec_plan_id: str | None = Query(None, description="Filter by execution plan id"),
    package_id: int | None = Query(None, description="Filter by SPEC package id"),
    package_version_id: int | None = Query(None, description="Filter by SPEC package version id"),
    deployment_id: int | None = Query(None, description="Filter by SPEC deployment id"),
    position_group_id: int | None = Query(None, description="Filter by SPEC position group id"),
    status: List[OrderStatus] = Query(default_factory=list, description="Filter by status"),
    strategy: str | None = Query(None, description="Filter by strategy identifier"),
    metrics_owner_id: str | None = Query(
        None, description="Filter by metrics owner identifier"
    ),
    order_source: OrderSource | None = Query(
        None,
        description="Filter by order source",
        alias="source",
    ),
    rule_id: str | None = Query(
        None,
        description="Filter by originating risk rule identifier",
        alias="rule_id",
    ),
    account: str | None = Query(None, description="Filter by IB account"),
    start: datetime | None = Query(None, description="Filter orders created after this timestamp"),
    end: datetime | None = Query(None, description="Filter orders created before this timestamp"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=500, description="Number of orders per page"),
    include_deleted: bool = Query(False, description="Include soft-deleted orders"),
    include_child_orders: bool = Query(
        False,
        description="Include child fill records linked through parent_order_id",
    ),
) -> dict[str, Any]:
    repository = _get_repository(request)
    statuses = _combine_status_filters(request, list(status))
    query = OrderQuery(
        command_id=command_id,
        symbol=symbol,
        statuses=statuses or None,
        strategy=strategy,
        decision_trace_id=decision_trace_id,
        sim_run_id=sim_run_id,
        exec_plan_id=exec_plan_id,
        package_id=package_id,
        package_version_id=package_version_id,
        deployment_id=deployment_id,
        position_group_id=position_group_id,
        metrics_owner_id=metrics_owner_id,
        order_source=order_source,
        rule_id=rule_id,
        account=account,
        created_from=start,
        created_to=end,
        include_deleted=include_deleted,
        include_child_orders=include_child_orders,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    list_for_api = getattr(repository, "list_for_api", None)
    records = await list_for_api(query) if callable(list_for_api) else await repository.list(query)
    total = await repository.count(query)
    return {
        "items": [_record_list_payload(record) for record in records],
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": page * page_size < total,
    }


@router.get("/orders/pnl-calendar/overview", summary="Retrieve aggregated PnL calendar overview")
async def get_pnl_calendar_overview(
    request: Request,
    start: date | None = Query(None, description="Filter by business trade start date"),
    end: date | None = Query(None, description="Filter by business trade end date"),
    symbol: str | None = Query(None, description="Filter by base symbol or prefix"),
    strategy: str | None = Query(None, description="Filter by strategy label"),
    month_anchor: date | None = Query(None, description="Anchor month used by the calendar header"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    today_market = datetime.now(_MARKET_TZ).date()
    resolved_month_anchor = month_anchor or date(today_market.year, today_market.month, 1)
    resolved_month_anchor = date(resolved_month_anchor.year, resolved_month_anchor.month, 1)
    effective_start = start
    effective_end = end
    if effective_start is None and effective_end is None:
        effective_start, effective_end = _month_bounds(resolved_month_anchor)

    query_start = _to_day_start_utc(effective_start - timedelta(days=2)) if effective_start is not None else None
    query_end = _to_day_start_utc(effective_end + timedelta(days=3)) if effective_end is not None else None
    records = await repository.list_for_pnl_calendar(
        OrderQuery(
            created_from=query_start,
            created_to=query_end,
            include_deleted=False,
            include_child_orders=False,
        )
    )
    return _build_pnl_calendar_overview(
        records,
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=resolved_month_anchor,
    )


@router.post(
    "/orders",
    status_code=status.HTTP_201_CREATED,
    summary="Submit a new order",
)
@router.post(
    "/orders/submit",
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
)
async def submit_order(request: Request, payload: OrderSubmissionPayload) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.submit_order(payload.to_submission())
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        repository = None
        try:
            repository = _get_repository(request)
        except Exception:
            repository = None
        data = payload.model_dump()
        side = data.get("side")
        record = OrderRecord(
            symbol=payload.symbol,
            action=getattr(side, "value", str(side)) if side is not None else None,
            side=payload.side,
            quantity=payload.quantity,
            order_type=payload.order_type,
            limit_price=payload.limit_price,
            stop_price=payload.stop_price,
            status=OrderStatus.REJECTED,
            order_source=payload.order_source,
            strategy=payload.strategy,
            strategy_name=payload.strategy_name,
            rule_id=payload.rule_id,
            parent_order_id=payload.parent_order_id,
            exchange=payload.exchange,
            sec_type=payload.sec_type,
            notes=payload.notes,
            account=payload.account,
            raw_payload=payload.raw_payload,
            workflow_id=payload.workflow_id,
            spec_hash=payload.spec_hash,
            decision_trace_id=payload.decision_trace_id,
            sim_run_id=payload.sim_run_id,
            exec_plan_id=payload.exec_plan_id,
            rejection_reason=str(exc) or None,
        )
        try:
            if repository is not None:
                created = await repository.create(record)
                if created is not None:
                    if getattr(created, "rejection_reason", None) in (None, "") and getattr(record, "rejection_reason", None):
                        created.rejection_reason = record.rejection_reason
                    record = created
        except Exception:
            pass
        return {"order": _record_payload(record)}
    return {"order": _record_payload(record)}


@router.post(
    "/orders/intent",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderExecutionResponse,
    summary="Submit a standardized order intent",
)
async def submit_order_intent(
    request: Request,
    payload: RuntimeOrderIntent,
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.submit_order_intent(payload)
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {
        "order": _record_payload(record),
        "executionResult": _build_execution_result(
            record=record,
            intent_id=payload.intent_id,
        ),
    }


@router.post(
    "/orders/exit",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderExecutionResponse,
    summary="Submit a standardized exit signal",
)
async def submit_exit_signal(
    request: Request,
    payload: RuntimeExitSignal,
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.submit_exit_signal(payload)
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {
        "order": _record_payload(record),
        "executionResult": _build_execution_result(
            record=record,
            exit_id=payload.exit_id,
        ),
    }



@router.delete(
    "/orders/{order_id}",
    summary="Cancel a single order",
)
async def cancel_order(
    order_id: int,
    request: Request,
    reason: str | None = Query(None, description="Optional cancellation reason"),
    wait_for_identifier: bool = Query(
        False,
        description="Wait for broker identifier before attempting cancellation",
    ),
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.cancel_order(
            order_id,
            reason=reason,
            wait_for_identifier=wait_for_identifier,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"order": _record_payload(record)}


@router.post(
    "/orders/cancel",
    summary="Cancel an order using any identifier",
)
async def cancel_order_with_payload(
    request: Request, payload: CancelOrderPayload
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.cancel_order_by_identifier(
            id=payload.id,
            ib_order_id=payload.ib_order_id,
            client_order_id=payload.client_order_id,
            reason=payload.reason,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except OrderNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"order": _record_payload(record)}


@router.post("/orders/cancel_all", summary="Cancel all active orders")
async def cancel_all_orders(
    request: Request,
    payload: CancelAllPayload | None = None,
) -> dict[str, Any]:
    service = _get_service(request)
    result: BulkCancelResult = await service.cancel_all_orders(
        reason=payload.reason if payload else None
    )
    return {
        "cancelled": result.cancelled,
        "failed": [
            {"order_id": order_id, "reason": reason}
            for order_id, reason in result.failed
        ],
    }


@router.post("/orders/sync", summary="Synchronize order status with IB")
async def sync_orders(request: Request) -> dict[str, Any]:
    service = _get_service(request)
    request_id = getattr(request.state, "request_id", None)
    try:
        job_id, started = await service.start_manual_sync_with_broker(
            lookback=timedelta(minutes=30),
            match_window=timedelta(minutes=20),
            include_stale=True,
            trigger="api",
            request_id=request_id,
        )
    except Exception as exc:
        LOGGER.exception("orders.sync.enqueue_failed", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to schedule orders synchronisation",
        ) from exc

    sync_state = "running" if started else "already_running"
    return {
        "accepted": True,
        "job_id": job_id,
        "started": started,
        "status": sync_state,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
