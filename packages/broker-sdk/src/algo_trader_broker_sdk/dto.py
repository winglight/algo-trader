"""Vendor-neutral broker DTOs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Mapping

from .errors import BrokerContractError
from .metadata import (
    JSONValue,
    empty_adapter_metadata,
    validate_adapter_metadata,
    validate_adapter_parameters,
)

OrderSide = Literal["BUY", "SELL"]
OrderType = Literal["MKT", "LMT", "STP", "STP LMT"]
PositionEffect = Literal["OPEN", "CLOSE"]


@dataclass(slots=True)
class AccountSummaryItem:
    account: str
    tag: str
    value: str
    currency: str | None


@dataclass(slots=True)
class PositionItem:
    account: str
    contract_id: int | None
    symbol: str | None
    sec_type: str | None
    exchange: str | None
    currency: str | None
    position: float
    avg_cost: float
    local_symbol: str | None = None
    primary_exchange: str | None = None
    trading_class: str | None = None


@dataclass(slots=True)
class StockOrderRequest:
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    stop_price: float | None = None
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    contract_id: int | None = None
    tif: str = "DAY"
    account: str | None = None
    client_order_id: str | None = None
    outside_rth: bool | None = None
    position_effect: PositionEffect | None = None
    adapter_order_id: str | None = None
    adapter_parameters: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.adapter_parameters = validate_adapter_parameters(self.adapter_parameters)


@dataclass(slots=True)
class FutureOrderRequest:
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    stop_price: float | None = None
    last_trade_date: str = ""
    exchange: str = "CME"
    currency: str = "USD"
    multiplier: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    contract_id: int | None = None
    tif: str = "DAY"
    account: str | None = None
    client_order_id: str | None = None
    position_effect: PositionEffect | None = None
    adapter_order_id: str | None = None
    adapter_parameters: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.adapter_parameters = validate_adapter_parameters(self.adapter_parameters)


@dataclass(slots=True)
class OptionOrderRequest:
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    stop_price: float | None = None
    last_trade_date: str = ""
    strike: float | None = None
    right: str | None = None
    exchange: str = "SMART"
    currency: str = "USD"
    multiplier: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    tif: str = "DAY"
    account: str | None = None
    client_order_id: str | None = None
    outside_rth: bool | None = None
    position_effect: PositionEffect | None = None
    adapter_order_id: str | None = None
    adapter_parameters: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.adapter_parameters = validate_adapter_parameters(self.adapter_parameters)


@dataclass(slots=True)
class OrderResult:
    adapter_id: str
    adapter_order_id: str
    status: str
    filled: float
    remaining: float
    avg_fill_price: float | None
    contract: Mapping[str, JSONValue]
    adapter_order_ref: str | None = None
    adapter_metadata: Mapping[str, JSONValue] = field(default_factory=empty_adapter_metadata)

    def __post_init__(self) -> None:
        self.adapter_id = str(self.adapter_id or "").strip()
        self.adapter_order_id = str(self.adapter_order_id or "").strip()
        if not self.adapter_id or not self.adapter_order_id:
            raise BrokerContractError("order result requires adapter_id and adapter_order_id")
        if self.adapter_order_ref is not None:
            self.adapter_order_ref = str(self.adapter_order_ref).strip() or None
        self.adapter_metadata = validate_adapter_metadata(self.adapter_metadata)


@dataclass(slots=True)
class TradeUpdate:
    adapter_id: str
    adapter_order_id: str | None
    adapter_order_ref: str | None = None
    adapter_execution_id: str | None = None
    adapter_metadata: Mapping[str, JSONValue] | None = None
    status: str | None = None
    filled: float | None = None
    remaining: float | None = None
    avg_fill_price: float | None = None
    last_fill_price: float | None = None
    last_fill_quantity: float | None = None
    commission: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    rejection_reason: str | None = None
    event_time: datetime | None = None
    message: Mapping[str, Any] | None = None
    client_order_id: str | None = None
    metrics_only: bool = False
    suppress_retry: bool = False

    def __post_init__(self) -> None:
        self.adapter_id = str(self.adapter_id or "").strip()
        if not self.adapter_id:
            raise BrokerContractError("trade update requires adapter_id")
        for name in ("adapter_order_id", "adapter_order_ref", "adapter_execution_id"):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, str(value).strip() or None)
        if self.adapter_metadata is not None:
            self.adapter_metadata = validate_adapter_metadata(self.adapter_metadata)


@dataclass(slots=True)
class DOMLevel:
    price: float
    size: float
    market_maker: str | None
    position: int


@dataclass(slots=True)
class DOMSnapshot:
    bids: tuple[DOMLevel, ...]
    asks: tuple[DOMLevel, ...]
    timestamp: datetime
    exchanges: tuple[Mapping[str, Any], ...] = ()


@dataclass(slots=True)
class HistoricalBar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    wap: float | None
    count: int | None
    is_closed: bool | None = field(default=None, metadata={"omit_if_none": True})


@dataclass(slots=True)
class RealTimePrice:
    symbol: str
    bid: float | None
    ask: float | None
    last: float | None
    last_size: float | None
    close: float | None
    timestamp: datetime
    bid_size: float | None = None
    ask_size: float | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None


@dataclass(slots=True)
class TickByTickBidAsk:
    time: datetime
    bid_price: float
    ask_price: float
    bid_size: float
    ask_size: float
    bid_past_low: bool | None = None
    ask_past_high: bool | None = None


@dataclass(slots=True)
class TickByTickLast:
    time: datetime
    price: float
    size: float
    exchange: str | None = None
    special_conditions: str | None = None
    past_limit: bool | None = None
    unreported: bool | None = None


@dataclass(slots=True)
class TickByTickMidPoint:
    time: datetime
    mid_price: float


@dataclass(slots=True)
class HistoricalTickBidAsk:
    time: datetime
    bid_price: float
    ask_price: float
    bid_size: float
    ask_size: float
    bid_past_low: bool | None = None
    ask_past_high: bool | None = None


@dataclass(slots=True)
class HistoricalTickLast:
    time: datetime
    price: float
    size: float
    exchange: str | None = None
    special_conditions: str | None = None
    past_limit: bool | None = None
    unreported: bool | None = None


@dataclass(slots=True)
class BrokerStreamEnvelope:
    stream_id: str
    stream_type: str
    sequence: int
    adapter_id: str
    event_time: datetime
    payload: dict[str, Any]


@dataclass(slots=True)
class ScreenerDiscoveryRequest:
    """Adapter-neutral physical discovery subscription request."""

    source_key: str
    instrument: str
    location_code: str
    max_rows: int = 50
    parameters: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.source_key = str(self.source_key or "").strip()
        self.instrument = str(self.instrument or "").strip()
        self.location_code = str(self.location_code or "").strip()
        if not self.source_key or not self.instrument or not self.location_code:
            raise BrokerContractError(
                "screener discovery requires source_key, instrument, and location_code"
            )
        if isinstance(self.max_rows, bool) or not 1 <= int(self.max_rows) <= 500:
            raise BrokerContractError("screener discovery max_rows must be between 1 and 500")
        self.max_rows = int(self.max_rows)
        self.parameters = validate_adapter_parameters(self.parameters)


@dataclass(slots=True)
class ScreenerSymbolRow:
    rank: int
    symbol: str
    contract_id: int | None = None
    sec_type: str | None = None
    exchange: str | None = None
    primary_exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    native_fields: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.symbol = str(self.symbol or "").strip()
        if not self.symbol:
            raise BrokerContractError("screener symbol row requires symbol")
        self.rank = int(self.rank)
        self.native_fields = dict(self.native_fields or {})


@dataclass(slots=True)
class ScreenerSnapshot:
    """A complete replace snapshot emitted by a discovery subscription."""

    source_key: str
    rows: tuple[ScreenerSymbolRow, ...]
    received_at: datetime
    replace: bool = True
    native_request_id: int | None = None

    def __post_init__(self) -> None:
        self.source_key = str(self.source_key or "").strip()
        if not self.source_key:
            raise BrokerContractError("screener snapshot requires source_key")
        self.rows = tuple(self.rows)
        if not isinstance(self.received_at, datetime):
            raise BrokerContractError("screener snapshot requires received_at datetime")
        if not self.replace:
            raise BrokerContractError("screener discovery snapshots must use replace semantics")


@dataclass(slots=True)
class ScreenerPhysicalTask:
    """Adapter-neutral task emitted by a Screener compiler."""

    task_type: str
    logical_stage_key: str
    adapter_binding_id: str
    input: Mapping[str, JSONValue]
    schedule: Mapping[str, JSONValue]
    budget: Mapping[str, JSONValue] = field(default_factory=dict)
    semantic_profile: Mapping[str, JSONValue] = field(default_factory=dict)
    output_contract: str = "screener.symbol_snapshot.v1"

    def __post_init__(self) -> None:
        allowed_tasks = {
            "DISCOVERY_SUBSCRIPTION",
            "DISCOVERY_REST_REFRESH",
            "MARKET_STREAM",
            "SNAPSHOT_BATCH",
            "HISTORY_QUERY",
            "NEWS_STREAM",
            "CONTRACT_DETAILS_QUERY",
        }
        allowed_schedules = {
            "SUBSCRIPTION",
            "INTERVAL",
            "ON_SYMBOL_ENTER",
            "ON_FIELD_UPDATE",
        }
        self.task_type = str(self.task_type or "").strip().upper()
        self.logical_stage_key = str(self.logical_stage_key or "").strip()
        self.adapter_binding_id = str(self.adapter_binding_id or "").strip()
        self.output_contract = str(self.output_contract or "").strip()
        if self.task_type not in allowed_tasks:
            raise BrokerContractError(
                f"unsupported Screener physical task type: {self.task_type}"
            )
        if not self.logical_stage_key or not self.adapter_binding_id or not self.output_contract:
            raise BrokerContractError(
                "Screener physical task requires stage, adapter binding, and output contract"
            )
        self.input = validate_adapter_parameters(self.input)
        self.schedule = validate_adapter_parameters(self.schedule)
        self.budget = validate_adapter_parameters(self.budget)
        self.semantic_profile = validate_adapter_parameters(self.semantic_profile)
        schedule_mode = str(self.schedule.get("mode") or "").strip().upper()
        if schedule_mode not in allowed_schedules:
            raise BrokerContractError(
                f"unsupported Screener physical task schedule mode: {schedule_mode}"
            )


@dataclass(slots=True)
class BrokerNewsProvider:
    code: str
    name: str

    def __post_init__(self) -> None:
        self.code = str(self.code or "").strip()
        self.name = str(self.name or "").strip()
        if not self.code:
            raise BrokerContractError("news provider requires code")


@dataclass(slots=True)
class BrokerHistoricalNewsRequest:
    contract_id: int
    provider_codes: tuple[str, ...]
    start_at: datetime
    end_at: datetime
    limit: int = 100

    def __post_init__(self) -> None:
        self.contract_id = int(self.contract_id)
        self.provider_codes = tuple(
            code for code in (str(item or "").strip() for item in self.provider_codes) if code
        )
        if self.contract_id <= 0 or not self.provider_codes:
            raise BrokerContractError("historical news requires contract_id and provider_codes")
        if not isinstance(self.start_at, datetime) or not isinstance(self.end_at, datetime):
            raise BrokerContractError("historical news requires datetime bounds")
        if self.start_at >= self.end_at:
            raise BrokerContractError("historical news start_at must precede end_at")
        if isinstance(self.limit, bool) or not 1 <= int(self.limit) <= 1000:
            raise BrokerContractError("historical news limit must be between 1 and 1000")
        self.limit = int(self.limit)


@dataclass(slots=True)
class BrokerHistoricalNewsItem:
    article_id: str
    provider_code: str
    published_at: datetime
    headline: str | None = None

    def __post_init__(self) -> None:
        self.article_id = str(self.article_id or "").strip()
        self.provider_code = str(self.provider_code or "").strip()
        if not self.article_id or not self.provider_code:
            raise BrokerContractError("historical news item requires article and provider identity")


@dataclass(slots=True)
class BrokerFundamentalReport:
    report_type: str
    content: str
    received_at: datetime

    def __post_init__(self) -> None:
        self.report_type = str(self.report_type or "").strip()
        if not self.report_type:
            raise BrokerContractError("fundamental report requires report_type")
