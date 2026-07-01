"""Broker runner DTOs.

The field names intentionally match the current IB wrapper dataclasses where
services already depend on them.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Mapping

from src.common.trade_update import TradeUpdate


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


OrderSide = Literal["BUY", "SELL"]
OrderType = Literal["MKT", "LMT", "STP", "STP LMT"]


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
    open_close: str | None = None
    order_id: int | None = None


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
    open_close: str | None = None
    order_id: int | None = None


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
    open_close: str | None = None
    order_id: int | None = None


@dataclass(slots=True)
class OrderResult:
    order_id: int
    status: str
    filled: float
    remaining: float
    avg_fill_price: float | None
    contract: dict[str, object]
    perm_id: str | None = None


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


def dataclass_to_payload(value: Any) -> Any:
    if is_dataclass(value):
        return {key: dataclass_to_payload(item) for key, item in asdict(value).items()}
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return value.isoformat()
    if isinstance(value, tuple):
        return [dataclass_to_payload(item) for item in value]
    if isinstance(value, set):
        return [dataclass_to_payload(item) for item in sorted(value, key=str)]
    if isinstance(value, list):
        return [dataclass_to_payload(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): dataclass_to_payload(item) for key, item in value.items()}
    return value


def parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def dataclass_from_payload(cls: type[Any], payload: Mapping[str, Any]) -> Any:
    values: dict[str, Any] = {}
    names = {field.name for field in fields(cls)}
    for key in names:
        if key not in payload:
            continue
        value = payload[key]
        if key in {"time", "timestamp", "event_time"}:
            value = parse_datetime(value)
        values[key] = value
    return cls(**values)


def trade_update_to_payload(update: TradeUpdate) -> dict[str, Any]:
    return dataclass_to_payload(update)


def trade_update_from_payload(payload: Mapping[str, Any]) -> TradeUpdate:
    data = dict(payload)
    event_time = parse_datetime(data.get("event_time"))
    if event_time is not None:
        data["event_time"] = event_time
    return TradeUpdate(**{key: data.get(key) for key in TradeUpdate.__dataclass_fields__})
