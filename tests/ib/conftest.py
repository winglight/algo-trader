import sys
import types

try:  # pragma: no cover - prefer real library when available
    import ib_async  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - fallback for test environment
    stub = types.ModuleType("ib_async")

    class IB:  # type: ignore[no-redef]
        def __init__(self):
            raise ModuleNotFoundError(
                "ib_async package is required at runtime. Install it to use the IB integration."
            )

    class Order:  # minimal stand-in for typing
        def __init__(self, action: str, quantity: float) -> None:
            self.action = action
            self.totalQuantity = quantity
            self.tif = "DAY"
            self.account: str | None = None
            self.orderId: int = 0

    class MarketOrder(Order):
        pass

    class LimitOrder(Order):
        def __init__(self, action: str, quantity: float, lmtPrice: float) -> None:
            super().__init__(action, quantity)
            self.lmtPrice = lmtPrice

    class Stock:
        def __init__(self, symbol: str, exchange: str, currency: str) -> None:
            self.symbol = symbol
            self.exchange = exchange
            self.currency = currency
            self.secType = "STK"
            self.conId = 0

    class Future:
        def __init__(
            self,
            symbol: str = "",
            lastTradeDateOrContractMonth: str = "",
            exchange: str = "",
            localSymbol: str = "",
            multiplier: str = "",
            currency: str = "",
            **kwargs,
        ) -> None:
            self.symbol = symbol
            self.lastTradeDateOrContractMonth = lastTradeDateOrContractMonth
            self.exchange = exchange
            self.currency = currency
            self.localSymbol = localSymbol
            self.multiplier = multiplier
            self.tradingClass = kwargs.get("tradingClass", "")
            self.secType = "FUT"
            self.conId = 0

    stub.IB = IB
    stub.Order = Order
    stub.MarketOrder = MarketOrder
    stub.LimitOrder = LimitOrder
    stub.Stock = Stock
    stub.Future = Future

    sys.modules["ib_async"] = stub
