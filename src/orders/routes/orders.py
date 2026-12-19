"""Order management API routes for the Orders service."""


from typing import Annotated, Any, List, Literal, Mapping

from datetime import date, datetime, timezone, timedelta
import asyncio
import logging
import json
import re
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, model_validator

from ati_shared_sdk.common.schemas import ExitSignal as RuntimeExitSignal
from ati_shared_sdk.common.schemas import OrderExecutionResult as RuntimeOrderExecutionResult
from ati_shared_sdk.common.schemas import OrderIntent as RuntimeOrderIntent
from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.options.classification import requires_contract_accounting
from ati_shared_sdk.common.broker_switch import BrokerSwitchGateError
from ati_shared_sdk.common.broker.errors import BrokerError
from src.orders.models import OrderQuery, OrderSource, OrderStatus, OrderType, OrderRecord, PositionEffect
from src.orders.display_semantics import (
    resolve_executed_position_effect,
    resolve_exit_reason_semantic,
    resolve_order_display_notes,
)
from ati_shared_sdk.common.strategy_performance import StrategyPerformanceQuery
from src.orders.strategy_performance import OrdersStrategyPerformanceRepository
from src.orders.repository import OrderRepository
from src.orders.account_identity import (
    ACCOUNT_IDENTITY_READ_TIMEOUT_SECONDS, account_from_summary,
)
from src.orders.order_performance import enrich_order_payloads
from src.orders.order_amounts import apply_order_amounts
from src.orders.order_list_contract import OrderListSortDirection, OrderListSortField
from src.orders.order_list_query import order_history_values, order_list_subtotal, sort_order_list
from src.orders.service import (
    BrokerExitCleanupResult,
    BrokerPreflightUnavailable,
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
_ACCOUNT_HISTORY_SCOPE_TIMEOUT_SECONDS = ACCOUNT_IDENTITY_READ_TIMEOUT_SECONDS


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
    include_early: StrictBool | None = Field(default=None, alias="includeEarly")
    conditions_include_early: StrictBool | None = Field(default=None, alias="conditionsIncludeEarly")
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
        early_flags = {
            native: value for native, value in (
                ("includeEarly", data.pop("include_early")),
                ("conditionsIncludeEarly", data.pop("conditions_include_early")),
            ) if value is not None
        }
        if early_flags:
            raw = dict(data.get("raw_payload") or {})
            metadata = raw.get("metadata")
            if metadata is not None and not isinstance(metadata, dict):
                raise OrderExecutionError("raw_payload.metadata must be an object when supplying EARLY flags")
            raw["metadata"] = {**(metadata or {}), **early_flags}
            data["raw_payload"] = raw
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
    remaining_quantity: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    position_scope: dict[str, Any] | None = None
    manual_price: bool = False

    @model_validator(mode="after")
    def _validate_identifier(self) -> "ModifyStopOrderPayload":
        adapter_pair = bool(self.adapter_id and self.adapter_order_id)
        if bool(self.adapter_id) != bool(self.adapter_order_id):
            raise ValueError("adapter_id and adapter_order_id must be provided together")
        if sum((self.id is not None, self.client_order_id is not None, adapter_pair)) != 1:
            raise ValueError("exactly one identifier must be provided")
        return self


class ModifyCopilotEntryLimitPayload(BaseModel):
    limit_price: float = Field(gt=0, allow_inf_nan=False)


@router.patch("/orders/{order_id:int}/copilot-entry-limit", summary="Modify a working Copilot entry limit")
async def modify_copilot_entry_limit(
    order_id: int, request: Request, payload: ModifyCopilotEntryLimitPayload,
) -> dict[str, Any]:
    try:
        record = await _get_service(request).modify_copilot_entry_limit(order_id, payload.limit_price)
    except OrderNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return {"order": _record_payload(record)}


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
    if record.notes:
        payload["notes"] = resolve_order_display_notes(record.notes)
    adapter_metadata = payload.get("adapter_metadata")
    if isinstance(adapter_metadata, Mapping):
        public_metadata = {
            key: adapter_metadata[key]
            for key in ("schemaVersion", "diagnostics", "extensions")
            if key in adapter_metadata
        }
        native = adapter_metadata.get("native")
        if isinstance(native, Mapping):
            early_flags = {
                key: native[key] for key in ("includeEarly", "conditionsIncludeEarly")
                if type(native.get(key)) is bool
            }
            if early_flags:
                public_metadata["native"] = early_flags
        payload["adapter_metadata"] = public_metadata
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
            "spec_exit_key",
            "spec_exit_dispatch_state",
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
            "parent_order_id",
            "strategy",
            "strategy_name",
            "deployment_id",
            "rule_id",
            "position_effect",
            "entry_order_links",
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


def _normalize_status_filter(value: Any) -> Any:
    """Accept known status spellings only at the read-only query boundary."""
    if isinstance(value, str):
        key = value.casefold()
        for member in OrderStatus:
            if key in (member.value.casefold(), member.name.casefold()):
                return member
    return value


OrderStatusFilter = Annotated[OrderStatus, BeforeValidator(_normalize_status_filter)]


def _combine_status_filters(request: Request, initial: List[OrderStatus]) -> List[OrderStatus]:
    filters = list(dict.fromkeys(initial))
    for key in ("status", "statuses"):
        for value in request.query_params.getlist(key):
            try:
                status_enum = OrderStatus(_normalize_status_filter(value))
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
    return value.astimezone(_MARKET_TZ).date().isoformat()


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


async def _canonical_calendar(
    repository, *, start, end, month_anchor, symbol_filter=None,
    strategy_filter=None, allow_incomplete=False, matched_reporting=False,
):
    from src.orders.performance_calendar import calendar_snapshot
    result = await calendar_snapshot(
        repository, start=start, end=end, month_anchor=month_anchor,
        symbol_filter=symbol_filter, strategy_filter=strategy_filter,
        matched_reporting=matched_reporting,
    )
    # Legacy narrow endpoints strip the envelope. Keep them fail-closed rather
    # than turning an unavailable outcome into an apparently valid empty series.
    # The overview's paired frontend understands the explicit quality envelope.
    if not allow_incomplete and result["quality"]["status"] != "COMPLETE":
        raise HTTPException(409, detail={
            "code": "PERFORMANCE_INCOMPLETE",
            "quality": result["quality"],
            "ledgerRevision": result["ledgerRevision"],
            "calculationVersion": result["calculationVersion"],
        })
    return result


async def _fetch_pnl_calendar_calendar(repository, **kwargs):
    result = await _canonical_calendar(repository, **kwargs)
    return {key: result[key] for key in ("month_anchor", "strategy_options", "base_symbol_options", "trade_dates", "days", "month_summary", "ledgerRevision", "calculationVersion")}


async def _fetch_pnl_calendar_performance(repository, **kwargs):
    result = await _canonical_calendar(repository, **kwargs)
    return result["stats"]


async def _fetch_pnl_calendar_daily_chart(repository, **kwargs):
    result = await _canonical_calendar(repository, **kwargs)
    return {key: result["charts"][key] for key in ("dailyNet", "dailyCumulative", "drawdown")}


async def _fetch_pnl_calendar_duration_chart(repository, **kwargs):
    result = await _canonical_calendar(repository, **kwargs)
    return result["charts"]["durationPerformance"]


async def _fetch_pnl_calendar_time_chart(repository, **kwargs):
    result = await _canonical_calendar(repository, **kwargs)
    return result["charts"]["timePerformance"]


async def _fetch_pnl_calendar_symbols_chart(repository, **kwargs):
    result = await _canonical_calendar(repository, **kwargs)
    return {key: result["charts"][key] for key in ("symbolPerformance", "topProfitableSymbols", "mostLossSymbols")}


async def _fetch_pnl_calendar_weekly_chart(repository, **kwargs):
    result = await _canonical_calendar(repository, **kwargs)
    return result["charts"]["weeklyStats"]


async def _fetch_pnl_calendar_trades(repository, *, trade_date, symbol, strategy_filter=None):
    result = await _canonical_calendar(repository, start=trade_date, end=trade_date,
                                       month_anchor=trade_date.replace(day=1), symbol_filter=symbol, strategy_filter=strategy_filter,
                                       matched_reporting=True, allow_incomplete=True)
    if result["quality"]["status"] == "INCOMPLETE":
        raise HTTPException(409, detail={
            "code": "PERFORMANCE_INCOMPLETE", "quality": result["quality"],
            "ledgerRevision": result["ledgerRevision"],
            "calculationVersion": result["calculationVersion"],
        })
    return {"date": trade_date.isoformat(), "symbol": symbol,
            "trades": [t for t in result["trades"] if t["Symbol"] == symbol],
            "quality": result["quality"],
            **({"reportingScope": result["reportingScope"]} if "reportingScope" in result else {}),
            "ledgerRevision": result["ledgerRevision"], "calculationVersion": result["calculationVersion"]}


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


async def _spec_exit_admission_capability(repository: OrderRepository) -> dict[str, Any]:
    try:
        await repository.validate_spec_exit_admission_schema()
    except Exception:
        return {"supported": False, "version": "v1", "reason": "schema_or_unique_index_unavailable"}
    return {"supported": True, "version": "v1"}


def _log_account_history_scope_failure(request: Request, *, stage: str, error: BaseException | None = None) -> None:
    """Log classifications only: broker exceptions and identities are private."""
    reason = (
        "FACTORY_UNAVAILABLE" if error is None
        else "PROVIDER_TIMEOUT" if isinstance(error, TimeoutError)
        else "PROVIDER_CONNECTION_ERROR" if isinstance(error, ConnectionError)
        else "PROVIDER_ERROR"
    )
    request_id = getattr(request.state, "request_id", None)
    safe_request_id = (
        request_id if isinstance(request_id, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id) else None
    )
    LOGGER.warning(
        "Account history scope unavailable",
        extra={
            "event": "orders.account_history_scope.unavailable",
            "source_component": "broker_runner",
            "failure_stage": stage,
            "failure_reason": reason,
            "is_timeout": isinstance(error, TimeoutError),
            "upstream_request_id": safe_request_id,
        },
    )


async def _account_history_scope(
    request: Request,
    *,
    adapter_id: str | None,
    broker_account_id: str | None,
    account_fingerprint: str | None,
) -> tuple[str, dict[str, str]]:
    """Resolve an exact account only from the Broker Runner's binding.

    The actual account stays inside this service. The public request and receipt
    carry its SHA256 fingerprint, never the account or the broker's HMAC key.
    """
    adapter = str(adapter_id or "").strip().lower()
    logical_id = str(broker_account_id or "").strip()
    fingerprint = str(account_fingerprint or "")
    if not adapter or not logical_id or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise HTTPException(422, detail="adapter_id and a complete account history scope are required")

    factory = getattr(request.app.state, "ib_client_factory", None)
    if not callable(factory):
        _log_account_history_scope_failure(request, stage="factory_create")
        raise HTTPException(503, detail="account history scope unavailable")

    failure_stage = "factory_create"

    async def read_summary():
        nonlocal failure_stage
        client = factory()
        read_failed = False
        try:
            failure_stage = "summary_read"
            # Read only: do not start/connect a broker or subscribe to updates.
            return await client.get_account_summary(None)
        except BaseException:
            read_failed = True
            raise
        finally:
            if not read_failed:
                failure_stage = "client_close"
            try:
                await client.close()
            except Exception as exc:
                if not read_failed:
                    raise
                # Cleanup must not replace a read error or cancellation. Never
                # log exception text, dynamic type names, traceback or identities.
                _log_account_history_scope_failure(request, stage="client_close", error=exc)

    try:
        rows = await asyncio.wait_for(read_summary(), timeout=_ACCOUNT_HISTORY_SCOPE_TIMEOUT_SECONDS)
    except Exception as exc:
        _log_account_history_scope_failure(request, stage=failure_stage, error=exc)
        # The public contract remains unchanged; diagnostics contain no values.
        raise HTTPException(503, detail="account history scope unavailable") from None

    try:
        account = account_from_summary(
            rows, adapter_id=adapter, broker_account_id=logical_id,
            account_fingerprint=fingerprint,
        )
    except (TypeError, ValueError):
        raise HTTPException(409, detail="account history scope does not match the selected account") from None
    return account, {
        "schemaVersion": "account-order-history.v1",
        "adapter_id": adapter,
        "broker_account_id": logical_id,
        "account_fingerprint": fingerprint,
    }


@router.get("/orders/broker-switch/preflight", summary="Count open orders and option groups for a broker switch")
async def broker_switch_preflight(request: Request) -> dict[str, int]:
    return {"total": await _get_repository(request).count_broker_switch_blockers()}


@router.get("/orders", summary="List orders with optional filters")
async def list_orders(
    request: Request,
    scope: Literal["all", "active", "pnl"] = Query("all", description="Apply the order panel scope before pagination"),
    exclude_options: bool = Query(False, description="Exclude option records before pagination and counting for Trading System views"),
    include_spec_exit_capability: bool = Query(False, description="Include durable spec exit admission capability"),
    view: Literal["full", "workspace"] = Query("full", description="Filter workspace statuses after the authoritative read projection"),
    sort_by: OrderListSortField | None = Query(None, description="Sort the projected order list before pagination"),
    sort_direction: OrderListSortDirection = Query("desc"),
    command_id: str | None = Query(None, description="Filter by command id"),
    symbol: str | None = Query(None, description="Filter by symbol"),
    adapter_id: str | None = Query(None, description="Filter by broker adapter"),
    account: str | None = Query(None, description="Filter by exact financial account"),
    broker_account_id: str | None = Query(None, description="Selected logical account id; requires account_fingerprint and adapter_id"),
    account_fingerprint: str | None = Query(None, description="SHA256 of the selected actual account; requires broker_account_id and adapter_id"),
    decision_trace_id: str | None = Query(None, description="Filter by decision trace id"),
    sim_run_id: str | None = Query(None, description="Filter by simulation run id"),
    exec_plan_id: str | None = Query(None, description="Filter by execution plan id"),
    package_id: int | None = Query(None, description="Filter by SPEC package id"),
    package_version_id: int | None = Query(None, description="Filter by SPEC package version id"),
    deployment_id: int | None = Query(None, description="Filter by SPEC deployment id"),
    position_group_id: int | None = Query(None, description="Filter by SPEC position group id"),
    order_spec_id: str | None = Query(None, description="Filter by order spec id"),
    status: List[OrderStatusFilter] = Query(
        default_factory=list,
        description="Filter by status (canonical values or case-insensitive enum names)",
    ),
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
        description="Include synthetic per-fill copies; independent protective orders are always listed",
    ),
) -> dict[str, Any]:
    repository = _get_repository(request)
    statuses = _combine_status_filters(request, list(status))
    account_scope = None
    if broker_account_id is not None or account_fingerprint is not None:
        account, account_scope = await _account_history_scope(
            request, adapter_id=adapter_id, broker_account_id=broker_account_id,
            account_fingerprint=account_fingerprint,
        )
        adapter_id = account_scope["adapter_id"]
        try:
            await repository.validate_account_history_scope_schema()
        except Exception:
            raise HTTPException(503, detail="exact account history filtering unavailable") from None
    query = OrderQuery(
        command_id=command_id,
        symbol=symbol,
        adapter_id=adapter_id,
        account=account,
        exact_account_scope=account_scope is not None,
        statuses=None if view == "workspace" else statuses or None,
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
        include_copilot_owned=view == "workspace" or sort_by is not None,
        position_effects=position_effect or None,
        rule_id=rule_id,
        created_from=start,
        created_to=end,
        include_deleted=include_deleted,
        include_child_orders=include_child_orders,
        active_only=scope == "active",
        exclude_options=exclude_options,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    list_for_api = getattr(repository, "list_for_api", None)
    subtotal = None
    native_amounts = exclude_options and (view == "workspace" or sort_by is not None)
    if native_amounts and sort_by is not None:
        query.statuses = statuses or None
        list_for_history = getattr(repository, "list_for_history", None)
        records = await list_for_history(query) if callable(list_for_history) else await list_for_api(query, paginate=False)
        if statuses:
            records = [record for record in records if record.status in statuses]
        amounts = [order_history_values(record, sort_by) for record in records]
        await apply_order_amounts(repository, records, amounts)
        if scope == "pnl":
            amounts = [row for row in amounts if row.get("pnl") is not None]
        total = len(amounts)
        subtotal = order_list_subtotal(amounts)
        ordered = sort_order_list(amounts, sort_by, sort_direction)[query.offset:query.offset + page_size]
        by_id = {record.id: record for record in records}
        payloads = [
            {
                **_record_list_payload(by_id[row["id"]]),
                **{field: row[field] for field in ("pnl", "realized_pnl", "pnl_source", "pnl_estimated")},
            }
            for row in ordered
        ]
    elif sort_by is not None or scope == "pnl" or (view == "workspace" and statuses):
        records = await list_for_api(query, paginate=False)
        payloads = [_record_list_payload(record) for record in records]
        if native_amounts:
            if statuses and view == "workspace":
                allowed = {item.value for item in statuses}
                matched = [(record, payload) for record, payload in zip(records, payloads, strict=True)
                           if payload.get("status") in allowed]
                records = [record for record, _ in matched]
                payloads = [payload for _, payload in matched]
            await apply_order_amounts(repository, records, payloads)
        else:
            await enrich_order_payloads(repository, records, payloads)
            if view == "workspace" and statuses:
                allowed = {item.value for item in statuses}
                payloads = [payload for payload in payloads if payload.get("status") in allowed]
        if scope == "pnl":
            payloads = [payload for payload in payloads if payload.get("pnl") is not None]
        total = len(payloads)
        if sort_by is not None:
            subtotal = order_list_subtotal(payloads)
            payloads = sort_order_list(payloads, sort_by, sort_direction)
        payloads = payloads[query.offset:query.offset + page_size]
    else:
        records = await list_for_api(query) if callable(list_for_api) else await repository.list(query)
        total = await repository.count(query)
        payloads = [_record_list_payload(record) for record in records]
        if native_amounts:
            await apply_order_amounts(repository, records, payloads)
        else:
            await enrich_order_payloads(repository, records, payloads)
    response = {
        "items": payloads,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": page * page_size < total,
    }
    if account_scope is not None:
        response["account_scope"] = account_scope
    if subtotal is not None:
        response["subtotal"] = subtotal
    if include_spec_exit_capability:
        response["specExitAdmission"] = await _spec_exit_admission_capability(repository)
    return response


@router.get(
    "/orders/spec-daily-metrics",
    summary="Retrieve current New York trading-day totals for SPEC deployments",
)
async def get_spec_daily_metrics(
    request: Request,
    deployment_ids: List[int] = Query(default_factory=list, description="SPEC deployment ids"),
) -> dict[str, Any]:
    from src.orders.performance_service import PerformanceScopeError

    repository = _get_repository(request)
    now = datetime.now(timezone.utc).astimezone(_MARKET_TZ)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        metrics = await repository.list_spec_deployment_daily_metrics(
            deployment_ids,
            start_at=day_start.astimezone(timezone.utc),
            end_at=(day_start + timedelta(days=1)).astimezone(timezone.utc),
        )
    except PerformanceScopeError as exc:
        code = str(exc)
        raise HTTPException(
            503 if code == "ACCOUNT_SCOPE_UNAVAILABLE" else 409, detail=exc.detail,
        ) from None
    return {
        "items": [
            {
                "deploymentId": item["deployment_id"],
                "dailyPnl": item["daily_pnl"],
                "dailyTrades": item["daily_trades"],
                "ledgerRevision": item.get("ledger_revision"),
                "calculationVersion": item.get("calculation_version"),
                "quality": item.get("quality"),
            }
            for item in metrics
        ],
        "tradingDate": day_start.date().isoformat(),
    }


@router.post("/orders/strategy-performance/query", summary="Query strategy performance owned by Orders")
async def query_strategy_performance(query: StrategyPerformanceQuery, request: Request):
    repository = OrdersStrategyPerformanceRepository(repository=_get_repository(request))
    if query.operation == "fills":
        try:
            return await repository.fetch_fills(query.strategy_id, start=query.start)
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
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
async def get_order(
    order_id: int, request: Request, pnl_view: Literal["order", "performance"] = "performance",
) -> dict[str, Any]:
    repository = _get_repository(request)
    record = await repository.get_by_id(order_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"order {order_id} not found")
    scope_header = request.headers.get("X-Spec-Exit-Scope")
    scoped = scope_header is not None
    if scoped:
        # The expected account is deliberately kept out of URLs and audit query
        # metadata. This header verifies identity; it is not an auth credential.
        required = {"expected_account", "expected_workflow_id", "expected_spec_hash"}
        optional = {"expected_contract_id", "expected_local_symbol", "expected_adapter_id", "expected_opened_at"}
        optional |= {"expected_deployment_id", "expected_metrics_owner_id"}
        try:
            scope = json.loads(scope_header)
            if not isinstance(scope, dict) or set(scope) - required - optional or not required <= set(scope):
                raise ValueError
            if ('expected_deployment_id' in scope) == ('expected_metrics_owner_id' in scope):
                raise ValueError
            if 'expected_metrics_owner_id' in scope:
                owner = scope['expected_metrics_owner_id']
                from src.native_strategy_owners import standalone_spec_owner
                if not standalone_spec_owner(owner):
                    raise ValueError
            if any(not isinstance(scope[key], str) or not scope[key].strip()
                   for key in required - {"expected_deployment_id"}):
                raise ValueError
            for key in ("expected_deployment_id", "expected_contract_id"):
                if key in scope and (type(scope[key]) is not int or scope[key] <= 0):
                    raise ValueError
            for key in ("expected_local_symbol", "expected_adapter_id"):
                if key in scope and (not isinstance(scope[key], str) or not scope[key].strip()):
                    raise ValueError
            if "expected_contract_id" not in scope and "expected_local_symbol" not in scope:
                raise ValueError
            if "expected_opened_at" in scope and (
                not isinstance(scope["expected_opened_at"], str)
                or _normalize_utc_datetime(scope["expected_opened_at"]) is None
            ):
                raise ValueError
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="invalid spec exit scope") from None
        # This is a proof about the persisted order, not admission to submit a
        # new order. A disconnected/switched broker must not erase historical
        # attribution. Submission/cancellation retain their own live gates.
        if not OrderExecutionService.spec_exit_record_matches_scope(record, scope):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"order {order_id} not found")
    response = {"order": _record_payload(record)}
    if pnl_view == "order":
        await apply_order_amounts(repository, [record], [response["order"]])
    else:
        await enrich_order_payloads(repository, [record], [response["order"]])
    from ati_shared_sdk.common.copilot_assessments import AssessmentRepository
    try:
        response['order']['copilot_assessments']=await AssessmentRepository(repository.session_factory).order_results(record.id,record.command_id)
    except Exception:
        response['order']['copilot_assessments_status']='UNAVAILABLE'
    from src.orders.execution_diagnostics import read_order_execution_diagnostics
    try:
        response["order"]["execution_diagnostics"] = await read_order_execution_diagnostics(repository, record)
    except Exception:
        # Diagnostics cannot hide an otherwise readable retained order. Never
        # expose database exceptions, connection strings or raw fill metadata.
        response["order"]["execution_diagnostics"] = {
            "schemaVersion": "order-execution-diagnostics.v1",
            "status": "UNAVAILABLE", "orderId": order_id, "notPnlOrRepair": True,
        }

    if scoped:
        response["scopeVerified"] = "spec-exit.v1"
        # Only the verified internal consumer receives the original entry
        # references. General order projections continue to redact raw payloads.
        metadata = (record.raw_payload or {}).get("metadata") or {}
        if isinstance(metadata.get("entrySignal"), Mapping):
            response["order"]["entrySignal"] = metadata["entrySignal"]
    return response


@router.get("/orders/performance/v2/ledger")
async def get_performance_ledger(
    request: Request, matched_reporting: bool = False, include_account_scope: bool = False,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    from src.orders.performance_service import PerformanceService, PerformanceScopeError

    if as_of is not None and (as_of.utcoffset() is None or as_of > datetime.now(timezone.utc)):
        raise HTTPException(422, detail="Ledger cutoff must be a timezone-aware past time")
    scopes = []
    try:
        ledger = await PerformanceService(_get_repository(request)).current_account_ledger(
            matched_reporting=matched_reporting, as_of=as_of,
            presentation_scope=scopes if include_account_scope else None,
        )
    except PerformanceScopeError as exc:
        code = str(exc)
        raise HTTPException(
            503 if code == "ACCOUNT_SCOPE_UNAVAILABLE" else 409, detail=exc.detail if "reason" in exc.detail else code,
        ) from None
    result = ledger.to_read_model()
    if include_account_scope:
        from hashlib import sha256
        scope = getattr(ledger, "account_scope", {})
        account = scope.get("accountId")
        result["accountScope"] = dict(adapterId=scope.get("adapterId"),
                                      fingerprint=sha256(account.encode()).hexdigest() if account else None)
        if scopes:
            result["accountScope"]["environment"] = scopes[0].broker_environment
    return result


@router.get("/orders/strategy-positions", summary="Read surviving strategy lots from native executions")
async def get_strategy_positions(request: Request, symbol: str) -> dict[str, Any]:
    from src.orders.performance_service import PerformanceService, PerformanceScopeError
    from src.performance_cache import MISSING_FLAT_BOUNDARY
    from hashlib import sha256
    repository = _get_repository(request)
    performance = PerformanceService(repository)
    scopes = []
    try:
        if "/" in symbol:
            from src.orders.crypto_strategy import owned_crypto_positions

            crypto = await owned_crypto_positions(_get_service(request), symbol)
            if crypto is not None:
                return crypto
        ledger = await performance.current_account_ledger(presentation_scope=scopes)
        try:
            async with asyncio.timeout(ACCOUNT_IDENTITY_READ_TIMEOUT_SECONDS):
                client = await _get_service(request)._ensure_ib_client()
                try:
                    positions = await client.get_positions()
                except (httpx.ConnectError, httpx.RemoteProtocolError):
                    # A reconnect can invalidate an idle HTTP connection. Retry
                    # the read once within the original deadline.
                    positions = await client.get_positions()
        except (TimeoutError, httpx.TransportError, BrokerError) as exc:
            reason = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else "unavailable"
            LOGGER.warning("Strategy positions broker read failed: %s (%s)", reason, type(exc).__name__)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail={
                "code": "STRATEGY_POSITIONS_BROKER_UNAVAILABLE", "reason": reason,
            }) from None
        owned = []
        for position in positions:
            # Options have their own execution journal and ownership projection.
            # Sharing a ticker does not put their contracts in the stock ledger.
            if requires_contract_accounting(getattr(position, "sec_type", None)):
                continue
            if (str(getattr(position, "symbol", "")).upper() != symbol.upper()
                    or position.account != ledger.account_scope["accountId"]):
                continue
            instrument = (f"conid:{position.contract_id}" if getattr(position, "contract_id", None)
                          else getattr(position, "local_symbol", None))
            if not instrument:
                raise ValueError("strategy_position_contract_identity_required")
            try:
                lots = ledger.active_strategy_positions(account=position.account, instrument=instrument,
                                                        quantity=position.position)
            except ValueError as exc:
                cache = getattr(repository, "daily_metrics_cache", None)
                if str(exc) == MISSING_FLAT_BOUNDARY and cache is not None:
                    cache.recover_missing_ownership(ledger, symbol=symbol, instrument=instrument,
                                                    quantity=position.position)
                raise
            owned.extend(lots)
    except PerformanceScopeError as exc:
        raise HTTPException(503, detail=exc.detail) from None
    except (OrderExecutionError, ValueError) as exc:
        raise HTTPException(503, detail=str(exc)) from None
    payload = {"schemaVersion": "strategy-positions.v1", "ledgerRevision": ledger.revision,
               "positions": owned}
    if owned and scopes:
        observed = scopes[0]
        # The existing double-checked replay scope is part of this same
        # observation; never relabel an old lot with a later account selection.
        # The native position loop above already requires this exact account.
        current = observed
        if ledger.account_scope == {"adapterId": current.adapter_id, "accountId": current.account}:
            from src.orders.manual_protection_projection import read_stop_projection
            payload["positions"] = await read_stop_projection(
                request.app.state, performance, client, owned, current, symbol=symbol,
            )
            payload["presentationScope"] = {
                "schemaVersion": "strategy-position-presentation-scope.v1",
                "brokerAccountId": observed.broker_account_id, "brokerProfileId": observed.profile_id,
                "brokerEnvironment": observed.broker_environment,
                "accountFingerprint": sha256(observed.account.encode()).hexdigest(),
            }
    return payload


@router.get("/orders/managed-stop/observation")
async def get_managed_stop_observation(
    request: Request, symbol: str, account: str, adapter_id: str,
    position_id: str, owner_id: str, contract_id: int,
) -> dict[str, Any]:
    from src.orders.managed_stop import observe
    try:
        return await observe(
            _get_service(request), symbol=symbol, account=account, adapter_id=adapter_id,
            position_id=position_id, owner_id=owner_id, contract_id=contract_id,
        )
    except Exception as exc:
        raise HTTPException(503, detail="broker_stop_observation_unavailable") from exc


@router.get("/orders/performance/v2/snapshot")
async def get_performance_snapshot(
    request: Request, grain: str = Query("month", pattern="^(day|week|month|year)$"),
    anchor_date: date | None = Query(None, alias="anchorDate"),
    owner: List[str] = Query(default_factory=list), package_id: int | None = Query(None),
    version_id: int | None = Query(None),
) -> dict[str, Any]:
    from ati_shared_sdk.common.accounting.performance import period_bounds
    from src.orders.performance_service import PerformanceService, PerformanceScopeError, public_snapshot
    start, end = period_bounds(grain, anchor_date or datetime.now(_MARKET_TZ).date())
    try:
        result = await PerformanceService(_get_repository(request)).query(
            start=start, end=end, owners=set(owner) if owner else None,
            package_id=package_id, version_id=version_id,
        )
    except PerformanceScopeError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    result["scope"].update(grain=grain, anchorDate=(anchor_date or datetime.now(_MARKET_TZ).date()).isoformat())
    return public_snapshot(result)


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
    return _strip_pnl_calendar_overview_trades(await _canonical_calendar(
        _get_repository(request), start=start, end=end, symbol_filter=symbol,
        strategy_filter=strategy, month_anchor=_resolve_pnl_month_anchor(month_anchor),
        allow_incomplete=True, matched_reporting=True,
    ))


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
    except BrokerPreflightUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail={
            "code": exc.code, "message": str(exc),
        }) from exc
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
    except BrokerPreflightUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail={
            "code": exc.code, "message": str(exc),
        }) from exc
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
            **({"remaining_quantity": payload.remaining_quantity} if payload.remaining_quantity is not None else {}),
            **({"position_scope": payload.position_scope} if payload.position_scope is not None else {}),
            **({"manual_price": True} if payload.manual_price else {}),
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
