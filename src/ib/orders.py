"""Order helpers for building contracts and results."""


import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, Tuple
from zoneinfo import ZoneInfo

from ib_async import Future, LimitOrder, MarketOrder, Order, Stock

from .contract_builder import (
    ContractParams,
    FUTURE_SYMBOL_CODE_PATTERN,
    IBContractFactory,
    INDEX_FUTURE_SYMBOLS,
    infer_future_expiry,
    normalize_contract_local_symbol,
)

_INDEX_FUTURE_SYMBOLS: frozenset[str] = frozenset(INDEX_FUTURE_SYMBOLS)


OrderSide = Literal["BUY", "SELL"]
OrderType = Literal["MKT", "LMT"]


_CONTRACT_FACTORY = IBContractFactory()


@dataclass(slots=True)
class StockOrderRequest:
    """Parameters required to submit a stock order."""

    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    tif: str = "DAY"
    account: str | None = None
    client_order_id: str | None = None
    outside_rth: bool | None = None

    def build(self) -> Tuple[Stock, Order]:
        """Create the :class:`Stock` contract and :class:`Order`."""

        exchange = (self.exchange or "SMART").strip() or "SMART"
        currency = (self.currency or "USD").strip() or "USD"
        params = ContractParams(
            symbol=self.symbol,
            sec_type="STK",
            exchange=exchange,
            currency=currency,
            primary_exchange=self.primary_exchange,
            local_symbol=self.local_symbol,
            trading_class=self.trading_class,
        )
        result = _CONTRACT_FACTORY.build(params)
        contract = result.contract
        order = _build_order(
            side=self.side,
            quantity=self.quantity,
            order_type=self.order_type,
            limit_price=self.limit_price,
            tif=self.tif,
            account=self.account,
            client_order_id=self.client_order_id,
            outside_rth=self.outside_rth,
        )
        return contract, order


@dataclass(slots=True)
class FutureOrderRequest:
    """Parameters required to submit a futures order."""

    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    last_trade_date: str = ""
    exchange: str = "CME"
    currency: str = "USD"
    multiplier: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    tif: str = "DAY"
    account: str | None = None
    client_order_id: str | None = None

    def build(self) -> Tuple[Future, Order]:
        """Create the :class:`Future` contract and :class:`Order`."""

        symbol = self.symbol
        exchange = (self.exchange or "CME").strip() or "CME"
        currency = (self.currency or "USD").strip() or "USD"
        explicit_last_trade_date = str(self.last_trade_date or "").strip()
        symbol, explicit_local_symbol = _normalize_future_symbol_inputs(
            symbol=symbol,
            local_symbol=self.local_symbol,
        )
        inferred_last_trade_date = ""
        if not explicit_last_trade_date:
            inferred_last_trade_date = infer_future_expiry(
                symbol,
                {},
                local_symbol=explicit_local_symbol,
            ) or _nearest_future_expiry(symbol.upper())

        params = ContractParams(
            symbol=symbol,
            sec_type="FUT",
            exchange=exchange,
            currency=currency,
            primary_exchange=self.primary_exchange,
            local_symbol=explicit_local_symbol,
            trading_class=self.trading_class,
            multiplier=self.multiplier,
            last_trade_date_or_contract_month=(explicit_last_trade_date or inferred_last_trade_date),
        )
        result = _CONTRACT_FACTORY.build(params)
        contract = result.contract
        order = _build_order(
            side=self.side,
            quantity=self.quantity,
            order_type=self.order_type,
            limit_price=self.limit_price,
            tif=self.tif,
            account=self.account,
            client_order_id=self.client_order_id,
        )
        return contract, order


@dataclass(slots=True)
class OrderResult:
    """Lightweight representation of an order response."""

    order_id: int
    status: str
    filled: float
    remaining: float
    avg_fill_price: float | None
    contract: dict[str, object]
    perm_id: str | None = None


def _build_order(
    *,
    side: OrderSide,
    quantity: float,
    order_type: OrderType,
    limit_price: float | None,
    tif: str,
    account: str | None,
    client_order_id: str | None = None,
    outside_rth: bool | None = None,
) -> Order:
    action = side.upper()
    if order_type == "MKT":
        order = MarketOrder(action, quantity)
    elif order_type == "LMT":
        if limit_price is None:
            raise ValueError("Limit price must be provided for limit orders")
        order = LimitOrder(action, quantity, limit_price)
    else:  # pragma: no cover - defensive guard
        raise ValueError(f"Unsupported order type: {order_type}")

    order.tif = tif
    if account:
        order.account = account
    if client_order_id:
        order.orderRef = client_order_id
    if outside_rth is not None:
        order.outsideRth = bool(outside_rth)
    return order


_QUARTERLY_CONTRACT_MONTHS: tuple[int, ...] = (3, 6, 9, 12)
_NEW_YORK_TZ = ZoneInfo("America/New_York")


def _third_friday(year: int, month: int) -> date:
    """Return the third Friday for the given month."""

    first_day = date(year, month, 1)
    # weekday(): Monday == 0, Friday == 4
    days_until_friday = (4 - first_day.weekday()) % 7
    first_friday = first_day + timedelta(days=days_until_friday)
    return first_friday + timedelta(days=14)


def _current_new_york_date() -> date:
    return datetime.now(_NEW_YORK_TZ).date()


def _quarterly_rollover_date(expiry: date) -> date:
    return expiry - timedelta(days=4)


def _nearest_future_expiry(symbol: str, today: date | None = None) -> str:
    """Infer the nearest expiry for well-known futures contracts."""

    if today is None:
        today = _current_new_york_date()

    upper_symbol = symbol.upper()
    if upper_symbol in _INDEX_FUTURE_SYMBOLS:
        year = today.year
        while True:
            for month in _QUARTERLY_CONTRACT_MONTHS:
                expiry = _third_friday(year, month)
                if today >= _quarterly_rollover_date(expiry):
                    continue
                return expiry.strftime("%Y%m%d")
            year += 1

    return ""


def _normalize_future_symbol_inputs(
    *,
    symbol: str,
    local_symbol: str | None,
) -> tuple[str, str | None]:
    symbol_token = (symbol or "").strip().upper()
    local_symbol_token = normalize_contract_local_symbol(local_symbol)
    if FUTURE_SYMBOL_CODE_PATTERN.match(symbol_token):
        if local_symbol_token is None:
            local_symbol_token = symbol_token
        match = re.match(r"^([A-Z]{1,3})[FGHJKMNQUVXZ]\d{1,4}$", symbol_token)
        if match:
            symbol_token = match.group(1)
    return symbol_token or symbol, local_symbol_token
