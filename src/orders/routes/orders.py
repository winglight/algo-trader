"""Order management API routes for the Orders service."""


from typing import Any, List, Mapping

import asyncio
from datetime import date, datetime, timezone, timedelta
import logging
import re
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ati_shared_sdk.common.schemas import ExitSignal as RuntimeExitSignal
from ati_shared_sdk.common.schemas import OrderExecutionResult as RuntimeOrderExecutionResult
from ati_shared_sdk.common.schemas import OrderIntent as RuntimeOrderIntent
from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.broker_switch import BrokerSwitchGateError
from src.orders.models import OrderQuery, OrderSource, OrderStatus, OrderType, OrderRecord, PositionEffect
from src.orders.display_semantics import (
    resolve_executed_position_effect,
    resolve_exit_reason_semantic,
)
from ati_shared_sdk.common.strategy_performance import StrategyPerformanceQuery
from ati_shared_sdk.common.performance_attribution import allocate_order, entry_links, load_entries
from src.orders.strategy_performance import OrdersStrategyPerformanceRepository
from src.orders.repository import OrderRepository
from src.orders.service import (
    BrokerExitCleanupResult,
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
    sec_type: str | None = None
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
    position_effect: PositionEffect | None = None
    invoker: str | None = None
    invoker_type: str | None = None
    invoker_price: float | None = None
    metrics_owner_id: str | None = None
    outside_rth: bool | None = Field(default=None, alias="outsideRth")
    execution_policy_id: str | None = Field(default=None, alias="executionPolicyId")
    reduce_only: bool = Field(default=False, alias="reduceOnly")
    margin_mode: str | None = Field(default=None, alias="marginMode")
    leverage_decimal: str | None = Field(default=None, alias="leverageDecimal")
    quantity_decimal: str | None = Field(default=None, alias="quantityDecimal")
    limit_price_decimal: str | None = Field(default=None, alias="limitPriceDecimal")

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


class CancelMatchingExitOrdersPayload(BaseModel):
    symbol: str
    account: str | None = None
    side: OrderSide | None = None
    contract_id: int | None = None
    local_symbol: str | None = None
    reason: str | None = None


class OrderExecutionResponse(BaseModel):
    order: dict[str, Any]
    executionResult: dict[str, Any] | None = None


class CancelOrderPayload(BaseModel):
    id: int | None = None
    adapter_id: str | None = None
    adapter_order_id: str | None = None
    client_order_id: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_identifier(self) -> "CancelOrderPayload":
        adapter_pair = bool(self.adapter_id and self.adapter_order_id)
        if bool(self.adapter_id) != bool(self.adapter_order_id):
            raise ValueError("adapter_id and adapter_order_id must be provided together")
        if sum((self.id is not None, self.client_order_id is not None, adapter_pair)) != 1:
            raise ValueError("exactly one identifier must be provided")
        return self


class ModifyStopOrderPayload(BaseModel):
    id: int | None = None
    adapter_id: str | None = None
    adapter_order_id: str | None = None
    client_order_id: str | None = None
    stop_price: float
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_identifier(self) -> "ModifyStopOrderPayload":
        adapter_pair = bool(self.adapter_id and self.adapter_order_id)
        if bool(self.adapter_id) != bool(self.adapter_order_id):
            raise ValueError("adapter_id and adapter_order_id must be provided together")
        if sum((self.id is not None, self.client_order_id is not None, adapter_pair)) != 1:
            raise ValueError("exactly one identifier must be provided")
        return self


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


_ACCOUNT_PAYLOAD_KEYS = {"account", "account_id", "accountid", "acct_number", "acctnumber"}


def _strip_account_fields(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip_account_fields(item)
            for key, item in value.items()
            if str(key).replace("-", "_").lower() not in _ACCOUNT_PAYLOAD_KEYS
        }
    if isinstance(value, list):
        return [_strip_account_fields(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_account_fields(item) for item in value]
    return value


def _record_payload(record: OrderRecord) -> dict[str, Any]:
    payload = _strip_account_fields(record.as_dict())
    adapter_metadata = payload.get("adapter_metadata")
    if isinstance(adapter_metadata, Mapping):
        payload["adapter_metadata"] = {
            key: adapter_metadata[key]
            for key in ("schemaVersion", "diagnostics", "extensions")
            if key in adapter_metadata
        }
    else:
        payload["adapter_metadata"] = {}
    payload["pnl_estimated"] = False
    raw_payload = payload.get("raw_payload")
    metadata: Mapping[str, Any] | None = None
    if isinstance(raw_payload, Mapping):
        metadata_value = raw_payload.get("metadata")
        if isinstance(metadata_value, Mapping):
            metadata = metadata_value
    declared_effect = resolve_executed_position_effect(record)
    if declared_effect is not None:
        payload["position_effect"] = declared_effect.value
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
    position_opened_at = getattr(record, "position_opened_at", None)
    if isinstance(position_opened_at, datetime):
        payload["position_opened_at"] = _to_iso_string(position_opened_at)
    exit_reason_semantic = (
        resolve_exit_reason_semantic(record)
        if isinstance(record, OrderRecord)
        else None
    )
    if exit_reason_semantic is not None:
        payload["exit_reason_semantic"] = exit_reason_semantic
    return payload


def _record_list_payload(record: OrderRecord) -> dict[str, Any]:
    payload = _record_payload(record)
    list_payload = {
        key: payload.get(key)
        for key in (
            "id",
            "order_id",
            "client_order_id",
            "adapter_id",
            "adapter_order_id",
            "adapter_order_ref",
            "adapter_metadata",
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
            "pnl_estimated",
            "created_at",
            "executed_at",
            "order_source",
            "source",
            "strategy",
            "strategy_name",
            "rule_id",
            "position_effect",
            "execution_kind",
            "exit_reason_semantic",
        )
        if payload.get(key) is not None
    }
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
        "PositionEffect": (
            record.position_effect.value
            if isinstance(record.position_effect, PositionEffect)
            else record.position_effect
        ),
    }


def _build_pnl_calendar_trade_details(
    record: OrderRecord, entries: Mapping[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Show each consumed entry lot, keeping the broker's reported total PnL."""
    trade = _build_pnl_calendar_trade(record)
    row = record.as_dict()
    links = [link for link in entry_links(row) if (_coerce_float(link.get("quantity")) or 0) > 0]
    if not links:
        return [trade]
    total_quantity = sum(float(link["quantity"]) for link in links)
    gross_pnls: list[float] = []
    for link in links:
        # Scope the shared lot calculator to exactly one opening, even when the
        # same strategy opened more than once before this close.
        scoped_row = {**row, "entry_order_links": [{**link, "strategy_id": "calendar-lot"}]}
        allocated = allocate_order(scoped_row, {"calendar-lot"}, entries)
        if allocated is None:
            break
        gross_pnls.append(float(allocated["realized_pnl"]))
    exact = len(gross_pnls) == len(links)
    # Broker fees/rounding are distributed by quantity, while price gains and
    # losses remain specific to each opening. Missing historical prices use an
    # explicitly marked quantity allocation instead of inventing entry prices.
    adjustment = trade["FifoPnlRealized"] - sum(gross_pnls) if exact else trade["FifoPnlRealized"]
    details: list[dict[str, Any]] = []
    for index, link in enumerate(links):
        entry_id = str(link.get("order_id") or link.get("orderId") or "")
        entry = entries.get(entry_id, {})
        strategy = link.get("strategy_id") or link.get("strategyId") or entry.get("strategy")
        strategy_name = link.get("strategy_name") or link.get("strategyName") or entry.get("strategy_name") or strategy
        ratio = float(link["quantity"]) / total_quantity
        pnl = (gross_pnls[index] if exact else 0) + adjustment * ratio
        if index == len(links) - 1:
            pnl = trade["FifoPnlRealized"] - sum(item["FifoPnlRealized"] for item in details)
        amount = trade["TradeAmount"] * ratio if trade["TradeAmount"] is not None else None
        side = str(entry.get("side") or link.get("side") or "").upper()
        details.append({
            **trade,
            "EntryTransactionID": entry_id or str(index),
            "Quantity": float(link["quantity"]),
            "OpenDateTime": _to_iso_string(_normalize_utc_datetime(
                link.get("opened_at") or link.get("openedAt") or entry.get("executed_at")
            )) or trade["OpenDateTime"],
            "Strategy": str(strategy) if strategy else None,
            "StrategyName": str(strategy_name) if strategy_name else None,
            "AttributedStrategyIds": [str(strategy)] if strategy else [],
            "AttributedStrategyNames": [str(strategy_name)] if strategy_name else [],
            "PositionSide": "Long" if side in {"BUY", "BOT"} else "Short" if side in {"SELL", "SLD"} else trade["PositionSide"],
            "FifoPnlRealized": pnl,
            "TradeAmount": amount,
            "NetRoi": _resolve_net_roi(pnl, amount),
            "PnlAllocation": "entry_price" if exact else "quantity",
        })
    return details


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


def _pnl_number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _pnl_nullable_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed


def _pnl_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _pnl_base_symbol_sql() -> str:
    return (
        "CASE "
        "WHEN UPPER(symbol) REGEXP '^[A-Z]+[FGHJKMNQUVXZ][0-9]{1,4}$' "
        "THEN REGEXP_REPLACE(UPPER(symbol), '[FGHJKMNQUVXZ][0-9]{1,4}$', '') "
        "ELSE COALESCE(NULLIF(REGEXP_SUBSTR(UPPER(symbol), '^[A-Z]+'), ''), UPPER(symbol)) "
        "END"
    )


def _pnl_trade_date_sql(raw_date_expr: str) -> str:
    return (
        f"CASE "
        f"WHEN DAYOFWEEK({raw_date_expr}) = 1 THEN DATE_ADD({raw_date_expr}, INTERVAL 1 DAY) "
        f"WHEN DAYOFWEEK({raw_date_expr}) = 7 THEN DATE_SUB({raw_date_expr}, INTERVAL 1 DAY) "
        f"ELSE {raw_date_expr} "
        f"END"
    )


def _pnl_base_params(query_start: datetime, query_end: datetime) -> list[datetime]:
    return [query_start, query_end, query_start, query_end, query_start, query_end]


def _pnl_base_cte() -> str:
    trade_at = "COALESCE(executed_at, updated_at, created_at)"
    market_time = f"CONVERT_TZ({trade_at}, '+00:00', 'America/New_York')"
    raw_trade_date = f"DATE({market_time})"
    trade_date = _pnl_trade_date_sql(raw_trade_date)
    base_symbol = _pnl_base_symbol_sql()
    amount = (
        "ABS(COALESCE(filled_quantity, quantity, 0)) * "
        "ABS(COALESCE(NULLIF(avg_fill_price, 0), NULLIF(fill_price, 0), NULLIF(price, 0), "
        "NULLIF(limit_price, 0), NULLIF(stop_price, 0), 0))"
    )
    return (
        "WITH pnl_base AS ("
        "SELECT "
        "id, symbol, "
        f"{base_symbol} AS base_symbol, "
        "COALESCE(NULLIF(sec_type, ''), NULLIF(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.secType')), ''), NULL) AS instrument, "
        "CASE WHEN COALESCE(position_side, '') <> '' THEN position_side "
        "WHEN LOWER(COALESCE(side, action, '')) = 'sell' THEN 'Short' ELSE 'Long' END AS side, "
        "COALESCE(NULLIF(strategy_name, ''), NULLIF(strategy, '')) AS strategy_label, "
        f"{trade_at} AS trade_at, "
        f"{market_time} AS market_time, "
        f"{trade_date} AS trade_date, "
        "position_opened_at AS open_at, "
        "COALESCE(realized_pnl, pnl, 0) AS pnl_value, "
        f"{amount} AS trade_amount "
        "FROM orders "
        "WHERE is_deleted = 0 "
        "AND (parent_order_id IS NULL OR parent_order_id = '') "
        "AND ("
        "(executed_at IS NOT NULL AND executed_at >= ? AND executed_at <= ?) "
        "OR (executed_at IS NULL AND updated_at IS NOT NULL AND updated_at >= ? AND updated_at <= ?) "
        "OR (executed_at IS NULL AND updated_at IS NULL AND created_at >= ? AND created_at <= ?)"
        ") "
        "AND (realized_pnl IS NOT NULL OR pnl IS NOT NULL)"
        ")"
    )


def _pnl_filtered_sql(
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
) -> tuple[str, list[Any]]:
    conditions: list[str] = ["trade_date IS NOT NULL"]
    params: list[Any] = []
    if start is not None:
        conditions.append("trade_date >= ?")
        params.append(start.isoformat())
    if end is not None:
        conditions.append("trade_date <= ?")
        params.append(end.isoformat())
    normalized_symbol = (symbol_filter or "").strip().upper()
    if normalized_symbol:
        if normalized_symbol.endswith("*"):
            conditions.append("base_symbol LIKE ?")
            params.append(f"{normalized_symbol[:-1]}%")
        else:
            conditions.append("base_symbol = ?")
            params.append(normalized_symbol)
    if strategy_filter and strategy_filter != "all":
        conditions.append("strategy_label = ?")
        params.append(strategy_filter)
    return " AND ".join(conditions), params


def _pnl_query_bounds(start: date | None, end: date | None, month_anchor: date) -> tuple[date, date]:
    effective_start = start
    effective_end = end
    if effective_start is None and effective_end is None:
        effective_start, effective_end = _month_bounds(month_anchor)
    if effective_start is None:
        effective_start = effective_end or month_anchor
    if effective_end is None:
        effective_end = effective_start
    return effective_start, effective_end


async def _fetch_pnl_calendar_calendar(
    repository: OrderRepository,
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    effective_start, effective_end = _pnl_query_bounds(start, end, month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol_filter,
        strategy_filter=strategy_filter,
    )
    base_params = _pnl_base_params(query_start, query_end)
    day_rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        SELECT
            DATE_FORMAT(trade_date, '%Y-%m-%d') AS date,
            SUM(pnl_value) AS netPnl,
            COUNT(*) AS tradeCount,
            COUNT(DISTINCT base_symbol) AS symbolCount,
            SUM(CASE WHEN pnl_value > 0 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS winRate,
            SUM(pnl_value) / NULLIF(SUM(trade_amount), 0) AS roi
        FROM pnl_base
        WHERE {where_sql}
        GROUP BY trade_date
        ORDER BY trade_date ASC
        """,
        [*base_params, *filter_params],
    )
    group_rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        SELECT
            CONCAT(DATE_FORMAT(trade_date, '%Y-%m-%d'), '__', symbol) AS `key`,
            DATE_FORMAT(trade_date, '%Y-%m-%d') AS date,
            symbol,
            MAX(instrument) AS instrument,
            MAX(side) AS side,
            COUNT(*) AS tradeTimes,
            SUM(pnl_value) AS netPnl,
            SUM(CASE WHEN pnl_value > 0 THEN 1 ELSE 0 END) AS winCount,
            SUM(ABS(pnl_value)) AS absPnl,
            SUM(pnl_value) / NULLIF(SUM(trade_amount), 0) AS roi,
            MIN(open_at) AS openDateTime
        FROM pnl_base
        WHERE {where_sql}
        GROUP BY trade_date, symbol
        ORDER BY trade_date ASC, netPnl DESC
        """,
        [*base_params, *filter_params],
    )
    option_rows = await repository.fetch_all(
        _pnl_base_cte()
        + """
        SELECT DISTINCT strategy_label AS strategyLabel, NULL AS baseSymbol
        FROM pnl_base
        WHERE trade_date IS NOT NULL AND strategy_label IS NOT NULL AND strategy_label <> ''
        UNION ALL
        SELECT NULL AS strategyLabel, base_symbol AS baseSymbol
        FROM pnl_base
        WHERE trade_date IS NOT NULL AND base_symbol IS NOT NULL AND base_symbol <> ''
        GROUP BY base_symbol
        """,
        base_params,
    )
    month_start, month_end = _month_bounds(month_anchor)
    month_where = f"({where_sql}) AND trade_date >= ? AND trade_date <= ?"
    month_rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        SELECT
            COALESCE(SUM(pnl_value), 0) AS netPnl,
            COUNT(*) AS tradeCount,
            COUNT(DISTINCT base_symbol) AS symbolCount,
            SUM(CASE WHEN pnl_value > 0 THEN 1 ELSE 0 END) AS winCount,
            SUM(trade_amount) AS tradeAmount
        FROM pnl_base
        WHERE {month_where}
        """,
        [*base_params, *filter_params, month_start.isoformat(), month_end.isoformat()],
    )

    groups_by_day: dict[str, list[dict[str, Any]]] = {}
    for row in group_rows:
        date_key = str(row.get("date") or "")
        if not date_key:
            continue
        group = {
            "key": str(row.get("key") or ""),
            "date": date_key,
            "symbol": str(row.get("symbol") or ""),
            "instrument": row.get("instrument"),
            "side": "Short" if str(row.get("side") or "") == "Short" else "Long",
            "tradeTimes": _pnl_int(row.get("tradeTimes")),
            "netPnl": _pnl_number(row.get("netPnl")),
            "netRoi": _pnl_nullable_number(row.get("roi")),
            "winCount": _pnl_int(row.get("winCount")),
            "absPnl": _pnl_number(row.get("absPnl")),
            "roi": _pnl_nullable_number(row.get("roi")),
            "openDateTime": _to_iso_string(_normalize_utc_datetime(row.get("openDateTime"))),
            "trades": [],
        }
        groups_by_day.setdefault(date_key, []).append(group)

    days: list[dict[str, Any]] = []
    for row in day_rows:
        date_key = str(row.get("date") or "")
        if not date_key:
            continue
        days.append(
            {
                "date": date_key,
                "netPnl": _pnl_number(row.get("netPnl")),
                "tradeCount": _pnl_int(row.get("tradeCount")),
                "symbolCount": _pnl_int(row.get("symbolCount")),
                "winRate": _pnl_nullable_number(row.get("winRate")),
                "roi": _pnl_nullable_number(row.get("roi")),
                "trades": [],
                "groups": groups_by_day.get(date_key, []),
            }
        )

    month_row = month_rows[0] if month_rows else {}
    month_trade_count = _pnl_int(month_row.get("tradeCount"))
    month_net_pnl = _pnl_number(month_row.get("netPnl"))
    month_symbol_count = _pnl_int(month_row.get("symbolCount"))
    month_win_count = _pnl_int(month_row.get("winCount"))
    month_amount = _pnl_number(month_row.get("tradeAmount"))
    strategy_options = sorted({str(row.get("strategyLabel")) for row in option_rows if row.get("strategyLabel")})
    base_symbol_options = sorted({str(row.get("baseSymbol")) for row in option_rows if row.get("baseSymbol")})
    return {
        "month_anchor": month_anchor.isoformat(),
        "strategy_options": strategy_options,
        "base_symbol_options": base_symbol_options,
        "trade_dates": [str(day["date"]) for day in days],
        "days": days,
        "month_summary": {
            "netPnl": month_net_pnl,
            "tradeCount": month_trade_count,
            "symbolCount": month_symbol_count,
            "winRate": (month_win_count / month_trade_count) if month_trade_count else None,
            "roi": (month_net_pnl / month_amount) if month_amount else None,
        },
    }


async def _fetch_pnl_calendar_trades(
    repository: OrderRepository,
    *,
    trade_date: date,
    symbol: str,
    strategy_filter: str | None,
) -> dict[str, Any]:
    query_start = _to_day_start_utc(trade_date - timedelta(days=2))
    query_end = _to_day_start_utc(trade_date + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=trade_date,
        end=trade_date,
        symbol_filter=None,
        strategy_filter=None,
    )
    rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        SELECT id
        FROM pnl_base
        WHERE {where_sql} AND symbol = ?
        ORDER BY trade_at ASC, id ASC
        """,
        [*_pnl_base_params(query_start, query_end), *filter_params, symbol],
    )

    records: list[OrderRecord] = []
    for row in rows:
        raw_id = row.get("id") if isinstance(row, Mapping) else None
        try:
            order_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        record = await repository.get_by_id(order_id)
        if record is not None:
            records.append(record)

    entries = await load_entries(repository.fetch_all, [record.as_dict() for record in records])
    trades = [trade for record in records for trade in _build_pnl_calendar_trade_details(record, entries)]
    if strategy_filter and strategy_filter != "all":
        trades = [trade for trade in trades if strategy_filter in _resolve_trade_strategy_labels(trade)]
    return {
        "date": trade_date.isoformat(),
        "symbol": symbol,
        "trades": trades,
    }


async def _fetch_pnl_calendar_performance(
    repository: OrderRepository,
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    effective_start, effective_end = _pnl_query_bounds(start, end, month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol_filter,
        strategy_filter=strategy_filter,
    )
    summary_sql = (
        _pnl_base_cte()
        + f"""
        SELECT
            COALESCE(SUM(pnl_value), 0) AS netPnl,
            COUNT(*) AS totalTrades,
            SUM(CASE WHEN pnl_value > 0 THEN 1 ELSE 0 END) AS winCount,
            SUM(CASE WHEN pnl_value < 0 THEN 1 ELSE 0 END) AS lossCount,
            SUM(CASE WHEN pnl_value = 0 THEN 1 ELSE 0 END) AS flatCount,
            SUM(CASE WHEN pnl_value > 0 THEN pnl_value ELSE 0 END) AS totalWin,
            SUM(CASE WHEN pnl_value < 0 THEN pnl_value ELSE 0 END) AS totalLoss,
            AVG(CASE WHEN open_at IS NOT NULL AND trade_at >= open_at THEN TIMESTAMPDIFF(MINUTE, open_at, trade_at) END) AS avgDurationMinutes
        FROM pnl_base
        WHERE {where_sql}
        """
    )
    daily_sql = (
        _pnl_base_cte()
        + f"""
        , daily AS (
            SELECT trade_date, SUM(pnl_value) AS day_net
            FROM pnl_base
            WHERE {where_sql}
            GROUP BY trade_date
        ),
        cumulative AS (
            SELECT
                trade_date,
                day_net,
                SUM(day_net) OVER (ORDER BY trade_date) AS cumulative
            FROM daily
        ),
        drawdown AS (
            SELECT
                trade_date,
                day_net,
                cumulative - GREATEST(0, MAX(cumulative) OVER (ORDER BY trade_date ROWS UNBOUNDED PRECEDING)) AS drawdown
            FROM cumulative
        )
        SELECT
            COUNT(*) AS dayCount,
            SUM(CASE WHEN day_net > 0 THEN 1 ELSE 0 END) AS dayWinCount,
            SUM(CASE WHEN day_net < 0 THEN 1 ELSE 0 END) AS dayLossCount,
            SUM(CASE WHEN day_net = 0 THEN 1 ELSE 0 END) AS dayFlatCount,
            MIN(drawdown) AS maxDrawdown
        FROM drawdown
        """
    )
    summary_rows, daily_rows = await asyncio.gather(
        repository.fetch_all(summary_sql, [*_pnl_base_params(query_start, query_end), *filter_params]),
        repository.fetch_all(daily_sql, [*_pnl_base_params(query_start, query_end), *filter_params]),
    )
    row = summary_rows[0] if summary_rows else {}
    daily_row = daily_rows[0] if daily_rows else {}
    total_trades = _pnl_int(row.get("totalTrades"))
    win_count = _pnl_int(row.get("winCount"))
    loss_count = _pnl_int(row.get("lossCount"))
    total_win = _pnl_number(row.get("totalWin"))
    total_loss = _pnl_number(row.get("totalLoss"))
    net_pnl = _pnl_number(row.get("netPnl"))
    day_count = _pnl_int(daily_row.get("dayCount"))
    avg_win = (total_win / win_count) if win_count else None
    avg_loss = (abs(total_loss) / loss_count) if loss_count else None
    return {
        "netPnl": net_pnl,
        "totalTrades": total_trades,
        "winRate": (win_count / total_trades) if total_trades else None,
        "avgTradePnl": (net_pnl / total_trades) if total_trades else None,
        "profitFactor": (total_win / abs(total_loss)) if total_loss else None,
        "avgWinLossRatio": (avg_win / avg_loss) if avg_win is not None and avg_loss else None,
        "maxDrawdown": _pnl_nullable_number(daily_row.get("maxDrawdown")),
        "avgDurationMinutes": _pnl_nullable_number(row.get("avgDurationMinutes")),
        "avgDailyPnl": (net_pnl / day_count) if day_count else None,
        "profitDayRate": (_pnl_int(daily_row.get("dayWinCount")) / day_count) if day_count else None,
        "winCount": win_count,
        "lossCount": loss_count,
        "flatCount": _pnl_int(row.get("flatCount")),
        "dayWinCount": _pnl_int(daily_row.get("dayWinCount")),
        "dayLossCount": _pnl_int(daily_row.get("dayLossCount")),
        "dayFlatCount": _pnl_int(daily_row.get("dayFlatCount")),
    }


async def _fetch_pnl_calendar_daily_chart(
    repository: OrderRepository,
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    effective_start, effective_end = _pnl_query_bounds(start, end, month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol_filter,
        strategy_filter=strategy_filter,
    )
    rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        , daily AS (
            SELECT trade_date, SUM(pnl_value) AS day_net
            FROM pnl_base
            WHERE {where_sql}
            GROUP BY trade_date
        ),
        cumulative AS (
            SELECT
                trade_date,
                day_net,
                SUM(day_net) OVER (ORDER BY trade_date) AS cumulative_pnl
            FROM daily
        )
        SELECT
            DATE_FORMAT(trade_date, '%m-%d') AS label,
            day_net,
            cumulative_pnl,
            cumulative_pnl - GREATEST(0, MAX(cumulative_pnl) OVER (ORDER BY trade_date ROWS UNBOUNDED PRECEDING)) AS drawdown
        FROM cumulative
        ORDER BY trade_date ASC
        """,
        [*_pnl_base_params(query_start, query_end), *filter_params],
    )
    labels = [str(row.get("label") or "") for row in rows]
    return {
        "dailyNet": {"labels": labels, "data": [_pnl_number(row.get("day_net")) for row in rows]},
        "dailyCumulative": {"labels": labels, "data": [_pnl_number(row.get("cumulative_pnl")) for row in rows]},
        "drawdown": {"labels": labels, "data": [_pnl_number(row.get("drawdown")) for row in rows]},
    }


async def _fetch_pnl_calendar_duration_chart(
    repository: OrderRepository,
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    effective_start, effective_end = _pnl_query_bounds(start, end, month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol_filter,
        strategy_filter=strategy_filter,
    )
    rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        , bucketed AS (
            SELECT
                CASE
                    WHEN open_at IS NULL OR trade_at < open_at THEN NULL
                    WHEN TIMESTAMPDIFF(MINUTE, open_at, trade_at) < 15 THEN '0-15m'
                    WHEN TIMESTAMPDIFF(MINUTE, open_at, trade_at) < 30 THEN '15-30m'
                    WHEN TIMESTAMPDIFF(MINUTE, open_at, trade_at) < 60 THEN '30-60m'
                    WHEN TIMESTAMPDIFF(MINUTE, open_at, trade_at) < 120 THEN '1-2h'
                    WHEN TIMESTAMPDIFF(MINUTE, open_at, trade_at) < 240 THEN '2-4h'
                    ELSE '4h+'
                END AS bucket,
                pnl_value
            FROM pnl_base
            WHERE {where_sql}
        )
        SELECT bucket, SUM(pnl_value) AS net, COUNT(*) AS trades,
               SUM(CASE WHEN pnl_value > 0 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS winRate
        FROM bucketed
        WHERE bucket IS NOT NULL
        GROUP BY bucket
        """,
        [*_pnl_base_params(query_start, query_end), *filter_params],
    )
    row_map = {str(row.get("bucket") or ""): row for row in rows}
    labels = ["0-15m", "15-30m", "30-60m", "1-2h", "2-4h", "4h+"]
    return {
        "labels": labels,
        "net": [_pnl_number(row_map.get(label, {}).get("net")) for label in labels],
        "winRate": [_pnl_number(row_map.get(label, {}).get("winRate")) for label in labels],
    }


async def _fetch_pnl_calendar_time_chart(
    repository: OrderRepository,
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    effective_start, effective_end = _pnl_query_bounds(start, end, month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol_filter,
        strategy_filter=strategy_filter,
    )
    rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        SELECT HOUR(market_time) AS hour, SUM(pnl_value) AS net, COUNT(*) AS trades,
               SUM(CASE WHEN pnl_value > 0 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS winRate
        FROM pnl_base
        WHERE {where_sql}
        GROUP BY HOUR(market_time)
        ORDER BY hour ASC
        """,
        [*_pnl_base_params(query_start, query_end), *filter_params],
    )
    row_map = {_pnl_int(row.get("hour")): row for row in rows}
    labels = [f"{hour:02d}:00" for hour in range(24)]
    return {
        "labels": labels,
        "net": [_pnl_number(row_map.get(hour, {}).get("net")) for hour in range(24)],
        "winRate": [_pnl_number(row_map.get(hour, {}).get("winRate")) for hour in range(24)],
    }


async def _fetch_pnl_calendar_symbols_chart(
    repository: OrderRepository,
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    effective_start, effective_end = _pnl_query_bounds(start, end, month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol_filter,
        strategy_filter=strategy_filter,
    )
    chart_rows, top_profit_rows, top_loss_rows = await asyncio.gather(
        repository.fetch_all(
            _pnl_base_cte()
            + f"""
            , symbol_stats AS (
                SELECT
                    base_symbol AS symbol,
                    SUM(pnl_value) AS net,
                    SUM(CASE WHEN pnl_value > 0 THEN pnl_value ELSE 0 END) AS profit,
                    SUM(CASE WHEN pnl_value < 0 THEN pnl_value ELSE 0 END) AS loss,
                    COUNT(*) AS trades
                FROM pnl_base
                WHERE {where_sql}
                GROUP BY base_symbol
            ),
            ranked AS (
                SELECT symbol, net, profit, loss, trades, ROW_NUMBER() OVER (ORDER BY net DESC) AS rank_order
                FROM symbol_stats
                WHERE net > 0
                UNION ALL
                SELECT symbol, net, profit, loss, trades, 1000 + ROW_NUMBER() OVER (ORDER BY net ASC) AS rank_order
                FROM symbol_stats
                WHERE net < 0
            )
            SELECT symbol, net, profit, loss, trades
            FROM ranked
            WHERE rank_order <= 5 OR rank_order BETWEEN 1001 AND 1005
            ORDER BY rank_order ASC
            """,
            [*_pnl_base_params(query_start, query_end), *filter_params],
        ),
        repository.fetch_all(
            _pnl_base_cte()
            + f"""
            SELECT
                base_symbol AS symbol,
                SUM(pnl_value) AS net,
                SUM(CASE WHEN pnl_value > 0 THEN pnl_value ELSE 0 END) AS profit,
                SUM(CASE WHEN pnl_value < 0 THEN pnl_value ELSE 0 END) AS loss,
                COUNT(*) AS trades
            FROM pnl_base
            WHERE {where_sql}
            GROUP BY base_symbol
            HAVING profit > 0
            ORDER BY profit DESC
            LIMIT 5
            """,
            [*_pnl_base_params(query_start, query_end), *filter_params],
        ),
        repository.fetch_all(
            _pnl_base_cte()
            + f"""
            SELECT
                base_symbol AS symbol,
                SUM(pnl_value) AS net,
                SUM(CASE WHEN pnl_value > 0 THEN pnl_value ELSE 0 END) AS profit,
                SUM(CASE WHEN pnl_value < 0 THEN pnl_value ELSE 0 END) AS loss,
                COUNT(*) AS trades
            FROM pnl_base
            WHERE {where_sql}
            GROUP BY base_symbol
            HAVING loss < 0
            ORDER BY loss ASC
            LIMIT 5
            """,
            [*_pnl_base_params(query_start, query_end), *filter_params],
        ),
    )

    def symbol_stat(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "symbol": str(row.get("symbol") or ""),
            "net": _pnl_number(row.get("net")),
            "profit": _pnl_number(row.get("profit")),
            "loss": _pnl_number(row.get("loss")),
            "trades": _pnl_int(row.get("trades")),
        }

    performance_rows = [symbol_stat(row) for row in chart_rows if row.get("symbol")]
    return {
        "symbolPerformance": {
            "labels": [row["symbol"] for row in performance_rows],
            "data": [row["net"] for row in performance_rows],
        },
        "topProfitableSymbols": [symbol_stat(row) for row in top_profit_rows if row.get("symbol")],
        "mostLossSymbols": [symbol_stat(row) for row in top_loss_rows if row.get("symbol")],
    }


async def _fetch_pnl_calendar_weekly_chart(
    repository: OrderRepository,
    *,
    start: date | None,
    end: date | None,
    symbol_filter: str | None,
    strategy_filter: str | None,
    month_anchor: date,
) -> dict[str, Any]:
    effective_start, effective_end = _pnl_query_bounds(start, end, month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    where_sql, filter_params = _pnl_filtered_sql(
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol_filter,
        strategy_filter=strategy_filter,
    )
    rows = await repository.fetch_all(
        _pnl_base_cte()
        + f"""
        SELECT
            DATE_SUB(trade_date, INTERVAL WEEKDAY(trade_date) DAY) AS weekStart,
            SUM(pnl_value) AS net,
            COUNT(*) AS tradeCount,
            SUM(CASE WHEN pnl_value > 0 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS winRate,
            SUM(CASE WHEN pnl_value > 0 THEN pnl_value ELSE 0 END) AS profitAmount,
            SUM(CASE WHEN pnl_value < 0 THEN ABS(pnl_value) ELSE 0 END) AS lossAmount,
            AVG(CASE WHEN pnl_value > 0 THEN pnl_value END)
                / NULLIF(ABS(AVG(CASE WHEN pnl_value < 0 THEN pnl_value END)), 0) AS avgWinLossRatio
        FROM pnl_base
        WHERE {where_sql}
        GROUP BY weekStart
        ORDER BY weekStart ASC
        """,
        [*_pnl_base_params(query_start, query_end), *filter_params],
    )
    return {
        "labels": [str(row.get("weekStart") or "")[5:10] for row in rows],
        "net": [_pnl_number(row.get("net")) for row in rows],
        "tradeCount": [_pnl_int(row.get("tradeCount")) for row in rows],
        "winRate": [_pnl_number(row.get("winRate")) for row in rows],
        "profitAmount": [_pnl_number(row.get("profitAmount")) for row in rows],
        "lossAmount": [_pnl_number(row.get("lossAmount")) for row in rows],
        "avgWinLossRatio": [_pnl_nullable_number(row.get("avgWinLossRatio")) for row in rows],
    }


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


def _strip_pnl_calendar_overview_trades(overview: dict[str, Any]) -> dict[str, Any]:
    overview["trades"] = []
    for day in overview.get("days") or []:
        if not isinstance(day, dict):
            continue
        day["trades"] = []
        for group in day.get("groups") or []:
            if isinstance(group, dict):
                group["trades"] = []
    return overview


@router.get("/orders", summary="List orders with optional filters")
async def list_orders(
    request: Request,
    command_id: str | None = Query(None, description="Filter by command id"),
    symbol: str | None = Query(None, description="Filter by symbol"),
    adapter_id: str | None = Query(None, description="Filter by broker adapter"),
    account: str | None = Query(None, description="Filter by exact financial account"),
    decision_trace_id: str | None = Query(None, description="Filter by decision trace id"),
    sim_run_id: str | None = Query(None, description="Filter by simulation run id"),
    exec_plan_id: str | None = Query(None, description="Filter by execution plan id"),
    package_id: int | None = Query(None, description="Filter by SPEC package id"),
    package_version_id: int | None = Query(None, description="Filter by SPEC package version id"),
    deployment_id: int | None = Query(None, description="Filter by SPEC deployment id"),
    position_group_id: int | None = Query(None, description="Filter by SPEC position group id"),
    order_spec_id: str | None = Query(None, description="Filter by order spec id"),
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
    position_effect: List[PositionEffect] = Query(
        default_factory=list,
        description="Filter by machine-readable position effect",
    ),
    rule_id: str | None = Query(
        None,
        description="Filter by originating risk rule identifier",
        alias="rule_id",
    ),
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
        adapter_id=adapter_id,
        account=account,
        statuses=statuses or None,
        strategy=strategy,
        decision_trace_id=decision_trace_id,
        sim_run_id=sim_run_id,
        exec_plan_id=exec_plan_id,
        package_id=package_id,
        package_version_id=package_version_id,
        deployment_id=deployment_id,
        position_group_id=position_group_id,
        order_spec_id=order_spec_id,
        metrics_owner_id=metrics_owner_id,
        order_source=order_source,
        position_effects=position_effect or None,
        rule_id=rule_id,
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


@router.get(
    "/orders/spec-daily-metrics",
    summary="Retrieve current New York trading-day totals for SPEC deployments",
)
async def get_spec_daily_metrics(
    request: Request,
    deployment_ids: List[int] = Query(default_factory=list, description="SPEC deployment ids"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    now = datetime.now(timezone.utc).astimezone(_MARKET_TZ)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    metrics = await repository.list_spec_deployment_daily_metrics(
        deployment_ids,
        start_at=day_start.astimezone(timezone.utc),
        end_at=(day_start + timedelta(days=1)).astimezone(timezone.utc),
    )
    return {
        "items": [
            {
                "deploymentId": item["deployment_id"],
                "dailyPnl": item["daily_pnl"],
                "dailyTrades": item["daily_trades"],
            }
            for item in metrics
        ],
        "tradingDate": day_start.date().isoformat(),
    }


@router.post("/orders/strategy-performance/query", summary="Query strategy performance owned by Orders")
async def query_strategy_performance(query: StrategyPerformanceQuery, request: Request):
    repository = OrdersStrategyPerformanceRepository(repository=_get_repository(request))
    if query.operation == "fills":
        return await repository.fetch_fills(query.strategy_id, start=query.start)
    if query.operation == "orders_page":
        return await repository.fetch_orders_page(
            query.strategy_id, start=query.start, end=query.end,
            page=query.page, page_size=query.page_size, filled_only=query.filled_only,
        )
    if query.operation == "latest_fill":
        timestamp = await repository.latest_fill_timestamp(query.strategy_id, start=query.start)
    else:
        timestamp = await repository.latest_order_activity(query.strategy_id, start=query.start, end=query.end)
    return {"timestamp": timestamp}


@router.get("/orders/{order_id:int}", summary="Retrieve a single order")
async def get_order(order_id: int, request: Request) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await repository.get_by_id(order_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"order {order_id} not found")
    return {"order": _record_payload(record)}


def _resolve_pnl_month_anchor(month_anchor: date | None) -> date:
    today_market = datetime.now(_MARKET_TZ).date()
    resolved_month_anchor = month_anchor or date(today_market.year, today_market.month, 1)
    return date(resolved_month_anchor.year, resolved_month_anchor.month, 1)


@router.get("/orders/pnl-calendar/calendar", summary="Retrieve PnL calendar day aggregates")
async def get_pnl_calendar_calendar(
    request: Request,
    start: date | None = Query(None, description="Filter by business trade start date"),
    end: date | None = Query(None, description="Filter by business trade end date"),
    symbol: str | None = Query(None, description="Filter by base symbol or prefix"),
    strategy: str | None = Query(None, description="Filter by strategy label"),
    month_anchor: date | None = Query(None, description="Anchor month used by the calendar header"),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_calendar(
        _get_repository(request),
        start=start,
        end=end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=_resolve_pnl_month_anchor(month_anchor),
    )


@router.get("/orders/pnl-calendar/performance", summary="Retrieve PnL performance statistics")
async def get_pnl_calendar_performance(
    request: Request,
    start: date | None = Query(None, description="Filter by business trade start date"),
    end: date | None = Query(None, description="Filter by business trade end date"),
    symbol: str | None = Query(None, description="Filter by base symbol or prefix"),
    strategy: str | None = Query(None, description="Filter by strategy label"),
    month_anchor: date | None = Query(None, description="Anchor month used by the calendar header"),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_performance(
        _get_repository(request),
        start=start,
        end=end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=_resolve_pnl_month_anchor(month_anchor),
    )


@router.get("/orders/pnl-calendar/trades", summary="Retrieve PnL calendar trade details")
async def get_pnl_calendar_trades(
    request: Request,
    trade_date: date = Query(..., alias="date", description="Business trade date"),
    symbol: str = Query(..., min_length=1, description="Exact contract symbol in the selected group"),
    strategy: str | None = Query(None, description="Filter by strategy label"),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_trades(
        _get_repository(request),
        trade_date=trade_date,
        symbol=symbol,
        strategy_filter=strategy,
    )


@router.get("/orders/pnl-calendar/charts/daily", summary="Retrieve PnL daily chart series")
async def get_pnl_calendar_daily_chart(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_daily_chart(
        _get_repository(request),
        start=start,
        end=end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=_resolve_pnl_month_anchor(month_anchor),
    )


@router.get("/orders/pnl-calendar/charts/duration", summary="Retrieve PnL duration chart series")
async def get_pnl_calendar_duration_chart(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_duration_chart(
        _get_repository(request),
        start=start,
        end=end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=_resolve_pnl_month_anchor(month_anchor),
    )


@router.get("/orders/pnl-calendar/charts/time", summary="Retrieve PnL time-of-day chart series")
async def get_pnl_calendar_time_chart(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_time_chart(
        _get_repository(request),
        start=start,
        end=end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=_resolve_pnl_month_anchor(month_anchor),
    )


@router.get("/orders/pnl-calendar/charts/symbols", summary="Retrieve PnL symbol chart series")
async def get_pnl_calendar_symbols_chart(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_symbols_chart(
        _get_repository(request),
        start=start,
        end=end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=_resolve_pnl_month_anchor(month_anchor),
    )


@router.get("/orders/pnl-calendar/charts/weekly", summary="Retrieve PnL weekly chart series")
async def get_pnl_calendar_weekly_chart(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
) -> dict[str, Any]:
    return await _fetch_pnl_calendar_weekly_chart(
        _get_repository(request),
        start=start,
        end=end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=_resolve_pnl_month_anchor(month_anchor),
    )


@router.get("/orders/pnl-calendar/overview", summary="Retrieve lightweight PnL calendar overview")
async def get_pnl_calendar_overview(
    request: Request,
    start: date | None = Query(None, description="Filter by business trade start date"),
    end: date | None = Query(None, description="Filter by business trade end date"),
    symbol: str | None = Query(None, description="Filter by base symbol or prefix"),
    strategy: str | None = Query(None, description="Filter by strategy label"),
    month_anchor: date | None = Query(None, description="Anchor month used by the calendar header"),
) -> dict[str, Any]:
    repository = _get_repository(request)
    resolved_month_anchor = _resolve_pnl_month_anchor(month_anchor)
    effective_start, effective_end = _pnl_query_bounds(start, end, resolved_month_anchor)
    query_start = _to_day_start_utc(effective_start - timedelta(days=2))
    query_end = _to_day_start_utc(effective_end + timedelta(days=3))
    records = await repository.list_for_pnl_calendar(
        OrderQuery(
            created_from=query_start,
            created_to=query_end,
            include_child_orders=False,
        )
    )
    overview = _build_pnl_calendar_overview(
        records,
        start=effective_start,
        end=effective_end,
        symbol_filter=symbol,
        strategy_filter=strategy,
        month_anchor=resolved_month_anchor,
    )
    return _strip_pnl_calendar_overview_trades(overview)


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
    except BrokerSwitchGateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.to_payload()) from exc
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="order submission failed",
        ) from exc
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
    except BrokerSwitchGateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.to_payload()) from exc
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
    except BrokerSwitchGateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.to_payload()) from exc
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
            adapter_id=payload.adapter_id,
            adapter_order_id=payload.adapter_order_id,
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


@router.post(
    "/orders/modify_stop",
    summary="Modify an active stop order price",
)
async def modify_stop_order(
    request: Request,
    payload: ModifyStopOrderPayload,
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.modify_stop_order(
            id=payload.id,
            adapter_id=payload.adapter_id,
            adapter_order_id=payload.adapter_order_id,
            client_order_id=payload.client_order_id,
            stop_price=payload.stop_price,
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


@router.post(
    "/orders/cancel_matching_exit_orders",
    summary="Cancel broker-side exit orders matching a close request",
)
async def cancel_matching_exit_orders(
    request: Request,
    payload: CancelMatchingExitOrdersPayload,
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        result: BrokerExitCleanupResult = await service.cancel_matching_broker_exit_orders(
            symbol=payload.symbol,
            account=payload.account,
            side=payload.side,
            contract_id=payload.contract_id,
            local_symbol=payload.local_symbol,
            reason=payload.reason,
        )
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {
        "cancelled": result.cancelled,
        "failed": [
            {"adapter_order_id": adapter_order_id, "reason": reason}
            for adapter_order_id, reason in result.failed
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
