"""Order helpers for building contracts and results."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal, Tuple

from ib_async import Future, LimitOrder, MarketOrder, Order, Stock

_INDEX_FUTURE_SYMBOLS: frozenset[str] = frozenset(
    {
        "ES",
        "MES",
        "NQ",
        "MNQ",
        "YM",
        "MYM",
        "RTY",
        "M2K",
    }
)


def _normalise_future_exchange(symbol: str, exchange: str) -> str:
    """Standardise the exchange for well-known equity index futures."""

    normalised = exchange.upper()
    upper_symbol = symbol.upper()
    if (
        any(upper_symbol == root or upper_symbol.startswith(root) for root in _INDEX_FUTURE_SYMBOLS)
        and normalised in {"", "GLOBEX", "SMART"}
    ):
        return "CME"
    return normalised

OrderSide = Literal["BUY", "SELL"]
OrderType = Literal["MKT", "LMT"]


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

    def build(self) -> Tuple[Stock, Order]:
        """Create the :class:`Stock` contract and :class:`Order`."""

        exchange = (self.exchange or "SMART").strip().upper() or "SMART"
        currency = (self.currency or "USD").strip().upper() or "USD"
        kwargs: dict[str, str] = {}
        if self.primary_exchange:
            kwargs["primaryExchange"] = self.primary_exchange.strip().upper()
        if self.local_symbol:
            kwargs["localSymbol"] = self.local_symbol.upper()
        if self.trading_class:
            kwargs["tradingClass"] = self.trading_class.upper()

        contract = Stock(self.symbol.upper(), exchange=exchange, currency=currency, **kwargs)
        order = _build_order(
            side=self.side,
            quantity=self.quantity,
            order_type=self.order_type,
            limit_price=self.limit_price,
            tif=self.tif,
            account=self.account,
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

    def build(self) -> Tuple[Future, Order]:
        """Create the :class:`Future` contract and :class:`Order`."""

        symbol = self.symbol.upper()
        exchange = _normalise_future_exchange(symbol, self.exchange)
        currency = self.currency.upper()
        explicit_last_trade_date = str(self.last_trade_date or "").strip()
        inferred_last_trade_date = ""
        if not explicit_last_trade_date:
            inferred_last_trade_date = _nearest_future_expiry(symbol)

        kwargs: dict[str, str] = {
            "lastTradeDateOrContractMonth": (explicit_last_trade_date or inferred_last_trade_date),
            "exchange": exchange,
            "currency": currency,
        }
        if self.local_symbol:
            kwargs["localSymbol"] = self.local_symbol.upper()
        if self.multiplier:
            kwargs["multiplier"] = str(self.multiplier)
        if self.trading_class:
            kwargs["tradingClass"] = self.trading_class.upper()
        if self.primary_exchange:
            kwargs["primaryExchange"] = self.primary_exchange.upper()

        contract = Future(symbol=symbol, **kwargs)
        order = _build_order(
            side=self.side,
            quantity=self.quantity,
            order_type=self.order_type,
            limit_price=self.limit_price,
            tif=self.tif,
            account=self.account,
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


def _build_order(
    *,
    side: OrderSide,
    quantity: float,
    order_type: OrderType,
    limit_price: float | None,
    tif: str,
    account: str | None,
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
    return order


_QUARTERLY_CONTRACT_MONTHS: tuple[int, ...] = (3, 6, 9, 12)


def _third_friday(year: int, month: int) -> date:
    """Return the third Friday for the given month."""

    first_day = date(year, month, 1)
    # weekday(): Monday == 0, Friday == 4
    days_until_friday = (4 - first_day.weekday()) % 7
    first_friday = first_day + timedelta(days=days_until_friday)
    return first_friday + timedelta(days=14)


def _nearest_future_expiry(symbol: str, today: date | None = None) -> str:
    """Infer the nearest expiry for well-known futures contracts."""

    if today is None:
        today = date.today()

    upper_symbol = symbol.upper()
    if upper_symbol in _INDEX_FUTURE_SYMBOLS:
        year = today.year
        while True:
            for month in _QUARTERLY_CONTRACT_MONTHS:
                expiry = _third_friday(year, month)
                if expiry >= today:
                    return expiry.strftime("%Y%m%d")
            year += 1

    return ""
