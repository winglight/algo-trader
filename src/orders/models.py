import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, ClassVar, Mapping, MutableMapping, Sequence, Optional

from ati_shared_sdk.database import BaseModel
from ati_shared_sdk.common.orders import OrderSide, OrderType, OrderStatus, OrderSource, PositionEffect, TradeLogType
from ati_shared_sdk.common.schemas import canonical_decimal_string
from algo_trader_broker_sdk.metadata import empty_adapter_metadata


def is_option_journal_order(order) -> bool:
    """Independent option-group legs must not enter legacy float/write flows."""
    if getattr(order, "order_source", None) == OrderSource.OPTIONS:
        return True
    metadata = getattr(order, "adapter_metadata", None)
    extensions = metadata.get("extensions", {}) if isinstance(metadata, Mapping) else {}
    option = extensions.get("options_v9", {}) if isinstance(extensions, Mapping) else {}
    return isinstance(option, Mapping) and option.get("journal_version") == 1












def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    # Support both ``YYYY-MM-DD HH:MM:SS`` and ISO-8601 strings.
    text = text.replace(" ", "T", 1)
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        # SQLite may omit the ``T`` separator when seconds are integers.
        try:
            return datetime.strptime(text.replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None


def _parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromisoformat(text.replace(" ", "T", 1)).date()
        except ValueError:
            try:
                return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").date()
            except ValueError:
                return None


def _dump_json(value: Mapping[str, Any] | Sequence[Any] | None) -> str | None:
    if value is None:
        return None
    try:
        return json.dumps(value, default=str)
    except Exception:
        return None


def _format_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    naive = value.replace(tzinfo=None)
    return naive.strftime("%Y-%m-%d %H:%M:%S")


def _format_date(value: date | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _load_json(value: Any) -> Any:
    if value in (None, "", b""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None


@dataclass(slots=True)
class OrderRecord(BaseModel):
    """Representation of a persisted order row."""

    command_id: str | None = None
    client_order_id: str | None = None
    spec_exit_key: str | None = None
    spec_exit_dispatch_state: str | None = None
    adapter_id: str = ""
    adapter_order_id: str | None = None
    adapter_order_ref: str | None = None
    adapter_metadata: Mapping[str, Any] = field(default_factory=empty_adapter_metadata)
    instrument_id: str | None = None
    asset_class: str | None = None
    venue: str | None = None
    execution_target_id: str | None = None
    execution_policy_id: str | None = None
    reduce_only: bool = False
    margin_mode: str | None = None
    leverage_decimal: str | None = None
    broker_order_id: str | None = None
    broker_permanent_id: str | None = None
    broker_native_status: str | None = None
    quantity_decimal: str | None = None
    price_decimal: str | None = None
    symbol: str = ""
    action: str | None = None
    side: OrderSide | None = None
    quantity: float | None = None
    order_type: OrderType | None = None
    price: float | None = None
    limit_price: float | None = None
    stop_price: float | None = None
    status: OrderStatus = OrderStatus.SUBMITTED
    executed_at: datetime | None = None
    order_timestamp: datetime | None = None
    fill_price: float | None = None
    filled_quantity: float | None = None
    remaining_quantity: float | None = None
    avg_fill_price: float | None = None
    order_source: OrderSource | None = None
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None
    position_effect: PositionEffect | None = None
    parent_order_id: str | None = None
    exchange: str | None = None
    sec_type: str | None = None
    last_trade_date: str | None = None
    strike: float | None = None
    right: str | None = None
    underlying_symbol: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    contract_fingerprint: str | None = None
    position_side: str | None = None
    position_opened_at: datetime | None = None
    entry_order_links: Sequence[Mapping[str, Any]] | None = None
    entry_strategy_ids: Sequence[str] | None = None
    entry_strategy_names: Sequence[str] | None = None
    notes: str | None = None
    commission: float | None = None
    pnl: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    rejection_reason: str | None = None
    invoker: str | None = None
    invoker_type: str | None = None
    invoker_status: str | None = None
    invoker_price: float | None = None
    account: str | None = None
    source: str | None = None
    raw_payload: Mapping[str, Any] | None = None
    workflow_id: str | None = None
    spec_hash: str | None = None
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    package_id: int | None = None
    package_version_id: int | None = None
    deployment_id: int | None = None
    position_group_id: int | None = None
    order_spec_id: str | None = None
    signal_node_id: str | None = None
    ee_rule_id: str | None = None
    intent_type: str | None = None
    intent_id: str | None = None
    correlation_id: str | None = None
    pricing_policy: str | None = None
    pricing_trace_json: Mapping[str, Any] | None = None
    metrics_owner_id: str | None = None
    is_deleted: bool = False

    _COLUMN_MAP: ClassVar[dict[str, str]] = {
        "command_id": "command_id",
        "client_order_id": "client_order_id",
        "spec_exit_key": "spec_exit_key",
        "spec_exit_dispatch_state": "spec_exit_dispatch_state",
        "adapter_id": "adapter_id",
        "adapter_order_id": "adapter_order_id",
        "adapter_order_ref": "adapter_order_ref",
        "adapter_metadata": "adapter_metadata",
        "instrument_id": "instrument_id",
        "asset_class": "asset_class",
        "venue": "venue",
        "execution_target_id": "execution_target_id",
        "execution_policy_id": "execution_policy_id",
        "reduce_only": "reduce_only",
        "margin_mode": "margin_mode",
        "leverage_decimal": "leverage_decimal",
        "broker_order_id": "broker_order_id",
        "broker_permanent_id": "broker_permanent_id",
        "broker_native_status": "broker_native_status",
        "quantity_decimal": "quantity_decimal",
        "price_decimal": "price_decimal",
        "symbol": "symbol",
        "action": "action",
        "side": "side",
        "quantity": "quantity",
        "order_type": "order_type",
        "price": "price",
        "limit_price": "limit_price",
        "stop_price": "stop_price",
        "status": "status",
        "executed_at": "executed_at",
        "order_timestamp": "order_timestamp",
        "fill_price": "fill_price",
        "filled_quantity": "filled_quantity",
        "remaining_quantity": "remaining_quantity",
        "avg_fill_price": "avg_fill_price",
        "order_source": "order_source",
        "strategy": "strategy",
        "strategy_name": "strategy_name",
        "rule_id": "rule_id",
        "position_effect": "position_effect",
        "parent_order_id": "parent_order_id",
        "exchange": "exchange",
        "sec_type": "sec_type",
        "last_trade_date": "last_trade_date",
        "strike": "strike",
        "right": "option_right",
        "underlying_symbol": "underlying_symbol",
        "primary_exchange": "primary_exchange",
        "local_symbol": "local_symbol",
        "trading_class": "trading_class",
        "contract_fingerprint": "contract_fingerprint",
        "position_side": "position_side",
        "position_opened_at": "position_opened_at",
        "entry_order_links": "entry_order_links",
        "entry_strategy_ids": "entry_strategy_ids",
        "entry_strategy_names": "entry_strategy_names",
        "notes": "notes",
        "commission": "commission",
        "pnl": "pnl",
        "realized_pnl": "realized_pnl",
        "unrealized_pnl": "unrealized_pnl",
        "rejection_reason": "rejection_reason",
        "invoker": "invoker",
        "invoker_type": "invoker_type",
        "invoker_status": "invoker_status",
        "invoker_price": "invoker_price",
        "account": "account",
        "source": "source",
        "raw_payload": "raw_payload",
        "workflow_id": "workflow_id",
        "spec_hash": "spec_hash",
        "decision_trace_id": "decision_trace_id",
        "sim_run_id": "sim_run_id",
        "exec_plan_id": "exec_plan_id",
        "package_id": "package_id",
        "package_version_id": "package_version_id",
        "deployment_id": "deployment_id",
        "position_group_id": "position_group_id",
        "order_spec_id": "order_spec_id",
        "signal_node_id": "signal_node_id",
        "ee_rule_id": "ee_rule_id",
        "intent_type": "intent_type",
        "intent_id": "intent_id",
        "correlation_id": "correlation_id",
        "pricing_policy": "pricing_policy",
        "pricing_trace_json": "pricing_trace_json",
        "metrics_owner_id": "metrics_owner_id",
        "is_deleted": "is_deleted",
    }
    _JSON_FIELDS: ClassVar[set[str]] = {
        "raw_payload",
        "adapter_metadata",
        "entry_order_links",
        "entry_strategy_ids",
        "entry_strategy_names",
        "pricing_trace_json",
    }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]):
        row_map = dict(row)
        if "option_right" not in row_map and "right" in row_map:
            row_map["option_right"] = row_map.get("right")
        data: MutableMapping[str, Any] = {}
        for field_name, column in cls._COLUMN_MAP.items():
            value = row_map.get(column)
            if field_name in {
                "executed_at",
                "order_timestamp",
                "created_at",
                "updated_at",
                "position_opened_at",
            }:
                data[field_name] = _parse_datetime(value)
            elif field_name == "side" and value is not None:
                try:
                    data[field_name] = OrderSide(value)
                except ValueError:
                    data[field_name] = None
            elif field_name == "order_type" and value is not None:
                try:
                    data[field_name] = OrderType(value)
                except ValueError:
                    data[field_name] = None
            elif field_name == "status" and value is not None:
                try:
                    data[field_name] = OrderStatus(value)
                except ValueError:
                    data[field_name] = OrderStatus.UNKNOWN
            elif field_name == "order_source" and value is not None:
                try:
                    data[field_name] = OrderSource(value)
                except ValueError:
                    data[field_name] = None
            elif field_name == "position_effect" and value is not None:
                try:
                    data[field_name] = PositionEffect(str(value).strip().upper())
                except ValueError:
                    data[field_name] = None
            elif field_name in cls._JSON_FIELDS:
                data[field_name] = _load_json(value)
            elif field_name == "is_deleted":
                data[field_name] = bool(value)
            elif field_name == "reduce_only":
                data[field_name] = bool(value)
            elif field_name in {"quantity_decimal", "price_decimal"} and value is not None:
                data[field_name] = canonical_decimal_string(value)
            else:
                data[field_name] = value

        base_fields = {"id", "created_at", "updated_at"}
        for field_name in base_fields:
            if field_name in row_map:
                if field_name in {"created_at", "updated_at"}:
                    data[field_name] = _parse_datetime(row_map[field_name])
                else:
                    data[field_name] = row_map[field_name]

        return cls(**data)

    def as_dict(self) -> dict[str, Any]:  # type: ignore[override]
        payload = BaseModel.as_dict(self)
        for field_name, column in self._COLUMN_MAP.items():
            value = getattr(self, field_name)
            if isinstance(value, Enum):
                payload[column] = value.value
            elif isinstance(value, datetime):
                payload[column] = _format_datetime(value)
            elif field_name in self._JSON_FIELDS:
                if value is None:
                    payload[column] = None
                else:
                    try:
                        payload[column] = json.loads(json.dumps(value, default=str))
                    except Exception:
                        payload[column] = None
            elif field_name in {"is_deleted", "reduce_only"}:
                payload[column] = int(bool(value))
            else:
                payload[column] = value
        return payload

    def to_insert_columns(self) -> tuple[list[str], list[Any]]:
        columns: list[str] = []
        values: list[Any] = []
        for field_name, column in self._COLUMN_MAP.items():
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, Enum):
                value = value.value
            elif isinstance(value, datetime):
                value = _format_datetime(value)
            elif field_name in self._JSON_FIELDS:
                value = _dump_json(value)
            elif field_name in {"is_deleted", "reduce_only"}:
                value = int(bool(value))
            columns.append(column)
            values.append(value)
        return columns, values

    def identifier_candidates(self) -> tuple[str, ...]:
        values: list[str] = []
        for key in ("adapter_order_id", "client_order_id", "parent_order_id"):
            val = getattr(self, key, None)
            if val is None:
                continue
            text = str(val).strip()
            if not text:
                continue
            values.append(text)
        return tuple(values)


@dataclass(slots=True)
class FundingLedgerRecord(BaseModel):
    funding_entry_id: str = ""
    broker_ledger_id: str = ""
    account_id: str = ""
    execution_target_id: str = ""
    instrument_id: str = ""
    position_group_id: str | None = None
    signed_contracts_decimal: str | None = None
    mark_notional_decimal: str | None = None
    funding_rate_decimal: str | None = None
    amount_decimal: str = "0"
    currency: str = "USDT"
    source: str = "BROKER_ACTUAL"
    event_time: datetime | None = None
    available_at: datetime | None = None
    reconciled_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "FundingLedgerRecord":
        values = dict(row)
        for name in ("event_time", "available_at", "reconciled_at", "created_at", "updated_at"):
            values[name] = _parse_datetime(values.get(name))
        for name in (
            "signed_contracts_decimal",
            "mark_notional_decimal",
            "funding_rate_decimal",
            "amount_decimal",
        ):
            if values.get(name) is not None:
                values[name] = canonical_decimal_string(values[name])
        return cls(**values)


@dataclass(slots=True)
class OrderFillRecord(BaseModel):
    """Representation of a persisted execution fill row."""

    order_id: int | None = None
    adapter_id: str = ""
    adapter_execution_id: str = ""
    adapter_metadata: Mapping[str, Any] = field(default_factory=empty_adapter_metadata)
    fill_time: datetime | None = None
    quantity: float | None = None
    price: float | None = None
    commission: float | None = None
    realized_pnl: float | None = None
    currency: str | None = None
    commission_currency: str | None = None
    pnl_currency: str | None = None
    price_multiplier: float | None = None
    quantity_decimal: str | None = None
    price_decimal: str | None = None
    commission_decimal: str | None = None
    price_multiplier_decimal: str | None = None
    source_hash: str | None = None
    created_at: datetime | None = None

    _COLUMN_MAP: ClassVar[dict[str, str]] = {
        "order_id": "order_id",
        "adapter_id": "adapter_id",
        "adapter_execution_id": "adapter_execution_id",
        "adapter_metadata": "adapter_metadata",
        "fill_time": "fill_time",
        "quantity": "quantity",
        "price": "price",
        "commission": "commission",
        "realized_pnl": "realized_pnl",
        "currency": "currency",
        "commission_currency": "commission_currency",
        "pnl_currency": "pnl_currency",
        "price_multiplier": "price_multiplier",
        "quantity_decimal": "quantity_decimal",
        "price_decimal": "price_decimal",
        "commission_decimal": "commission_decimal",
        "price_multiplier_decimal": "price_multiplier_decimal",
        "source_hash": "source_hash",
        "created_at": "created_at",
    }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]):
        row_map = dict(row)
        data: MutableMapping[str, Any] = {}
        for field_name, column in cls._COLUMN_MAP.items():
            value = row_map.get(column)
            if field_name in {"fill_time", "created_at"}:
                data[field_name] = _parse_datetime(value)
            elif field_name == "adapter_metadata":
                data[field_name] = _load_json(value) or empty_adapter_metadata()
            elif field_name.endswith("_decimal") and value is not None:
                from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value
                # Existing float columns must never be used to backfill these.
                data[field_name] = decimal_string(value if isinstance(value, Decimal) else decimal_value(value))
            else:
                data[field_name] = value
        if "id" in row_map:
            data["id"] = row_map["id"]
        return cls(**data)

    def as_dict(self) -> dict[str, Any]:  # type: ignore[override]
        payload = BaseModel.as_dict(self)
        for field_name, column in self._COLUMN_MAP.items():
            value = getattr(self, field_name)
            if isinstance(value, datetime):
                payload[column] = _format_datetime(value)
            elif field_name == "adapter_metadata":
                payload[column] = json.loads(json.dumps(value))
            elif field_name.endswith("_decimal") and value is None:
                payload.pop(column, None)
            else:
                payload[column] = value
        return payload

    def to_insert_columns(self) -> tuple[list[str], list[Any]]:
        columns: list[str] = []
        values: list[Any] = []
        for field_name, column in self._COLUMN_MAP.items():
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, datetime):
                value = _format_datetime(value)
            elif field_name == "adapter_metadata":
                value = _dump_json(value)
            columns.append(column)
            values.append(value)
        return columns, values


@dataclass(slots=True)
class OrderQuery:
    """Filter options when retrieving historical orders."""

    command_id: str | None = None
    symbol: str | None = None
    adapter_id: str | None = None
    statuses: Sequence[OrderStatus] | None = None
    strategy: str | None = None
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    package_id: int | None = None
    package_version_id: int | None = None
    deployment_id: int | None = None
    position_group_id: int | None = None
    order_spec_id: str | None = None
    metrics_owner_id: str | None = None
    attributed_strategy_id: str | None = None
    order_source: OrderSource | None = None
    position_effects: Sequence[PositionEffect] | None = None
    include_copilot_owned: bool = False
    rule_id: str | None = None
    account: str | None = None
    created_from: datetime | None = None
    created_to: datetime | None = None
    include_deleted: bool = False
    include_child_orders: bool = False
    active_only: bool = False
    limit: int = 100
    offset: int = 0
    # Internal only: set after Broker Runner binding verification, never from
    # a caller-provided HTTP flag. Legacy account filters keep their semantics.
    exact_account_scope: bool = False
    # Presentation boundary only; native account and execution reads keep all products.
    exclude_options: bool = False

    def normalized_limit(self) -> int:
        return max(1, min(self.limit, 500))



@dataclass(slots=True)
class TradeLogRecord(BaseModel):
    """Representation of a trade log row."""

    user_id: int | None = None
    account_id: int | None = None
    date: Optional[date] = None
    type: TradeLogType | None = None
    trades_count: int | None = None
    overall_feeling: str | None = None
    fact_record: str | None = None
    learning_points: str | None = None
    improvement_direction: str | None = None
    self_affirmation: str | None = None
    associated_trades: Mapping[str, Any] | Sequence[Any] | None = None
    weekly_total_trades: int | None = None
    weekly_pnl_result: float | None = None
    weekly_max_win: float | None = None
    weekly_max_loss: float | None = None
    weekly_win_rate: float | None = None
    follows_daily_limit: bool | None = None
    success_planned_trades: Sequence[str] | str | None = None
    mistake_violated_plans: Sequence[str] | str | None = None
    mistake_emotional_factors: Sequence[str] | str | None = None
    next_good_habit: str | None = None
    next_mistake_to_avoid: str | None = None
    next_specific_actions: str | None = None
    weekly_affirmation: str | None = None
    system_strategy_improvement: str | None = None
    llm_log_id: str | None = None

    _COLUMN_MAP: ClassVar[dict[str, str]] = {
        "user_id": "user_id",
        "account_id": "account_id",
        "date": "date",
        "type": "type",
        "trades_count": "trades_count",
        "overall_feeling": "overall_feeling",
        "fact_record": "fact_record",
        "learning_points": "learning_points",
        "improvement_direction": "improvement_direction",
        "self_affirmation": "self_affirmation",
        "associated_trades": "associated_trades",
        "weekly_total_trades": "weekly_total_trades",
        "weekly_pnl_result": "weekly_pnl_result",
        "weekly_max_win": "weekly_max_win",
        "weekly_max_loss": "weekly_max_loss",
        "weekly_win_rate": "weekly_win_rate",
        "follows_daily_limit": "follows_daily_limit",
        "success_planned_trades": "success_planned_trades",
        "mistake_violated_plans": "mistake_violated_plans",
        "mistake_emotional_factors": "mistake_emotional_factors",
        "next_good_habit": "next_good_habit",
        "next_mistake_to_avoid": "next_mistake_to_avoid",
        "next_specific_actions": "next_specific_actions",
        "weekly_affirmation": "weekly_affirmation",
        "system_strategy_improvement": "system_strategy_improvement",
        "llm_log_id": "llm_log_id",
    }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]):
        row_map = dict(row)
        data: MutableMapping[str, Any] = {}
        for field_name, column in cls._COLUMN_MAP.items():
            value = row_map.get(column)
            if field_name == "date":
                data[field_name] = _parse_date(value)
            elif field_name == "type" and value is not None:
                try:
                    data[field_name] = TradeLogType(value)
                except ValueError:
                    data[field_name] = None
            elif field_name == "associated_trades":
                data[field_name] = _load_json(value)
            elif field_name in {
                "success_planned_trades",
                "mistake_violated_plans",
                "mistake_emotional_factors",
            }:
                parsed = _load_json(value)
                if parsed is None and isinstance(value, str):
                    parsed = value
                data[field_name] = parsed
            elif field_name == "follows_daily_limit":
                data[field_name] = None if value is None else bool(value)
            else:
                data[field_name] = value

        base_fields = {"id", "created_at", "updated_at"}
        for field_name in base_fields:
            if field_name in row_map:
                if field_name in {"created_at", "updated_at"}:
                    data[field_name] = _parse_datetime(row_map[field_name])
                else:
                    data[field_name] = row_map[field_name]

        return cls(**data)

    def as_dict(self) -> dict[str, Any]:  # type: ignore[override]
        payload = BaseModel.as_dict(self)
        for field_name, column in self._COLUMN_MAP.items():
            value = getattr(self, field_name)
            if isinstance(value, Enum):
                payload[column] = value.value
            elif isinstance(value, date) and not isinstance(value, datetime):
                payload[column] = _format_date(value)
            elif field_name == "associated_trades":
                if value is None:
                    payload[column] = None
                else:
                    try:
                        payload[column] = json.loads(json.dumps(value, default=str))
                    except Exception:
                        payload[column] = None
            elif field_name in {
                "success_planned_trades",
                "mistake_violated_plans",
                "mistake_emotional_factors",
            }:
                if value is None:
                    payload[column] = None
                elif isinstance(value, str):
                    payload[column] = value
                else:
                    try:
                        payload[column] = json.loads(json.dumps(value, default=str))
                    except Exception:
                        payload[column] = None
            elif field_name == "follows_daily_limit":
                payload[column] = None if value is None else bool(value)
            else:
                payload[column] = value
        return payload

    def to_insert_columns(self) -> tuple[list[str], list[Any]]:
        columns: list[str] = []
        values: list[Any] = []
        for field_name, column in self._COLUMN_MAP.items():
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, Enum):
                value = value.value
            elif isinstance(value, date) and not isinstance(value, datetime):
                value = _format_date(value)
            elif (
                field_name == "associated_trades"
                and isinstance(value, (Mapping, Sequence))
                and not isinstance(value, str)
            ):
                value = _dump_json(value)
            elif field_name in {
                "success_planned_trades",
                "mistake_violated_plans",
                "mistake_emotional_factors",
            }:
                if isinstance(value, str):
                    value = json.dumps(value)
                elif isinstance(value, (Mapping, Sequence)) and not isinstance(value, str):
                    value = _dump_json(value)
            elif field_name == "follows_daily_limit":
                value = int(bool(value))
            columns.append(column)
            values.append(value)
        return columns, values


__all__ = [
    "OrderSide",
    "OrderType",
    "OrderStatus",
    "OrderSource",
    "OrderRecord",
    "OrderFillRecord",
    "FundingLedgerRecord",
    "OrderQuery",
    "TradeLogRecord",
    "TradeLogType",
]
