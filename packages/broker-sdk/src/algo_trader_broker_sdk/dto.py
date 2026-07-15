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
