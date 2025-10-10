"""Order helpers for building contracts and results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Tuple

from ib_async import Future, LimitOrder, MarketOrder, Order, Stock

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
    tif: str = "DAY"
    account: str | None = None

    def build(self) -> Tuple[Stock, Order]:
        """Create the :class:`Stock` contract and :class:`Order`."""

        contract = Stock(self.symbol, self.exchange, self.currency)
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
    exchange: str = "GLOBEX"
    currency: str = "USD"
    multiplier: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    tif: str = "DAY"
    account: str | None = None

    def build(self) -> Tuple[Future, Order]:
        """Create the :class:`Future` contract and :class:`Order`."""

        contract = Future(
            symbol=self.symbol,
            lastTradeDateOrContractMonth=self.last_trade_date,
            exchange=self.exchange,
            localSymbol=self.local_symbol or "",
            multiplier=self.multiplier or "",
            currency=self.currency,
            tradingClass=self.trading_class or "",
        )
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
