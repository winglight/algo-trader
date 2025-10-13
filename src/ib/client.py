"""Client abstraction built on top of :mod:`ib_async`."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

from ib_async import IB, Order

from .config import IBGatewaySettings
from .exceptions import IBConnectionError, IBMarketDataError, IBOrderError
from .market_data import DOMLevel, DOMSnapshot, HistoricalBar, RealTimePrice
from .orders import FutureOrderRequest, OrderResult, StockOrderRequest

T = TypeVar("T")
CallRunner = Callable[[Callable[[IB], T], IB], Awaitable[T]]


@dataclass(slots=True)
class AccountSummaryItem:
    """Account summary entry returned by IB."""

    account: str
    tag: str
    value: str
    currency: str | None


@dataclass(slots=True)
class PositionItem:
    """Open position representation."""

    account: str
    contract_id: int | None
    symbol: str | None
    sec_type: str | None
    exchange: str | None
    currency: str | None
    position: float
    avg_cost: float


LOGGER = logging.getLogger(__name__)


class IBAsyncClient:
    """High level convenience wrapper around :class:`ib_async.IB`."""

    def __init__(
        self,
        settings: IBGatewaySettings,
        *,
        ib_factory: Callable[[], IB] | None = None,
        call_runner: CallRunner | None = None,
    ) -> None:
        self._settings = settings
        self._ib_factory = ib_factory or IB
        self._call_runner = call_runner
        self._ib: IB | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connect_lock = asyncio.Lock()
        self._connected = asyncio.Event()

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    async def connect(self) -> None:
        """Connect to the configured IB gateway."""

        async with self._connect_lock:
            if self._connected.is_set():
                return

            self._settings.validate()
            LOGGER.debug(
                "Attempting IB gateway connection: host=%s port=%s client_id=%s timeout=%s read_only=%s account=%s",
                self._settings.host,
                self._settings.port,
                self._settings.client_id,
                self._settings.connect_timeout,
                self._settings.read_only,
                self._settings.account,
            )
            ib = self._ib_factory()
            try:
                await ib.connectAsync(
                    self._settings.host,
                    self._settings.port,
                    clientId=self._settings.client_id,
                    timeout=self._settings.connect_timeout,
                    readonly=self._settings.read_only,
                )
            except Exception as exc:  # pragma: no cover - network failure
                LOGGER.exception(
                    "IB gateway connection failed: host=%s port=%s client_id=%s",
                    self._settings.host,
                    self._settings.port,
                    self._settings.client_id,
                )
                raise IBConnectionError("Unable to connect to IB gateway") from exc

            self._ib = ib
            self._loop = asyncio.get_running_loop()
            self._connected.set()
            LOGGER.debug(
                "Connected to IB gateway: host=%s port=%s client_id=%s",
                self._settings.host,
                self._settings.port,
                self._settings.client_id,
            )

    async def disconnect(self) -> None:
        """Disconnect from the gateway."""

        async with self._connect_lock:
            if not self._connected.is_set():
                return

            ib = self._ib
            self._ib = None
            self._connected.clear()

        if ib is not None:
            await asyncio.to_thread(ib.disconnect)
            LOGGER.debug(
                "Disconnected from IB gateway: host=%s port=%s client_id=%s",
                self._settings.host,
                self._settings.port,
                self._settings.client_id,
            )

    async def reconnect(self) -> None:
        LOGGER.debug(
            "Reconnecting to IB gateway: host=%s port=%s client_id=%s",
            self._settings.host,
            self._settings.port,
            self._settings.client_id,
        )
        await self.disconnect()
        await self.connect()

    async def ensure_connected(self) -> IB:
        if not self._connected.is_set():
            LOGGER.debug(
                "IB gateway client is not connected; establishing connection: host=%s port=%s client_id=%s",
                self._settings.host,
                self._settings.port,
                self._settings.client_id,
            )
            await self.connect()
        assert self._ib is not None
        return self._ib

    async def get_account_summary(self, account: str | None = None) -> list[AccountSummaryItem]:
        """Fetch account summary information."""

        async def fetch(ib: IB) -> list[AccountSummaryItem]:
            accounts = ib.managedAccounts()
            target = account or (accounts[0] if accounts else None)
            if not target:
                return []
            summary = await ib.accountSummaryAsync(target)
            items: list[AccountSummaryItem] = []
            for entry in summary:
                items.append(
                    AccountSummaryItem(
                        account=getattr(entry, "account", target),
                        tag=getattr(entry, "tag", ""),
                        value=str(getattr(entry, "value", "")),
                        currency=getattr(entry, "currency", None),
                    )
                )
            return items

        return await self._run_with_ib_async(fetch)

    async def get_positions(self) -> list[PositionItem]:
        """Retrieve open positions for the connected account."""

        async def fetch(ib: IB) -> list[PositionItem]:
            positions = await ib.reqPositionsAsync()
            result: list[PositionItem] = []
            for pos in positions:
                contract = getattr(pos, "contract", None)
                result.append(
                    PositionItem(
                        account=getattr(pos, "account", ""),
                        contract_id=_safe_get(contract, "conId"),
                        symbol=_safe_get(contract, "symbol"),
                        sec_type=_safe_get(contract, "secType"),
                        exchange=_safe_get(contract, "exchange"),
                        currency=_safe_get(contract, "currency"),
                        position=float(getattr(pos, "position", 0.0) or 0.0),
                        avg_cost=float(getattr(pos, "avgCost", 0.0) or 0.0),
                    )
                )
            return result

        return await self._run_with_ib_async(fetch)

    async def place_stock_order(self, request: StockOrderRequest) -> OrderResult:
        """Submit an order for a stock contract."""

        try:
            contract, order = request.build()
        except ValueError as exc:
            raise IBOrderError(str(exc)) from exc
        return await self._submit_order(contract, order)

    async def place_future_order(self, request: FutureOrderRequest) -> OrderResult:
        """Submit an order for a futures contract."""

        try:
            contract, order = request.build()
        except ValueError as exc:
            raise IBOrderError(str(exc)) from exc
        return await self._submit_order(contract, order)

    async def cancel_order(self, order_id: int | str) -> None:
        """Cancel an existing order using its IB identifier."""

        try:
            ib_order_id = int(str(order_id))
        except (TypeError, ValueError) as exc:
            raise IBOrderError("Invalid order identifier for cancellation") from exc

        async def cancel(ib: IB) -> None:
            try:
                cancel_by_id = getattr(ib, "cancelOrderById", None)
                if callable(cancel_by_id):
                    cancel_by_id(ib_order_id)
                    return
                order = Order()
                order.orderId = ib_order_id  # type: ignore[attr-defined]
                ib.cancelOrder(order)
            except Exception as exc:  # pragma: no cover - runtime failure
                raise IBOrderError("Failed to cancel order") from exc

        await self._run_with_ib(cancel)

    async def get_historical_data(
        self,
        contract: Any,
        *,
        end_datetime: str = "",
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> list[HistoricalBar]:
        """Request historical bar data."""

        async def fetch(ib: IB) -> list[HistoricalBar]:
            bars = await ib.reqHistoricalDataAsync(
                contract,
                endDateTime=end_datetime,
                durationStr=duration,
                barSizeSetting=bar_size,
                whatToShow=what_to_show,
                useRTH=use_rth,
            )
            result: list[HistoricalBar] = []
            for bar in bars:
                result.append(_build_historical_bar(bar))
            return result

        return await self._run_with_ib_async(fetch)

    async def stream_historical_bars(
        self,
        contract: Any,
        *,
        end_datetime: str = "",
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
        keep_up_to_date: bool = True,
        emit_history: bool = False,
    ) -> AsyncIterator[HistoricalBar]:
        """Yield historical bars followed by incremental updates."""

        queue: asyncio.Queue[HistoricalBar] = asyncio.Queue(
            self._settings.market_data_queue_size
        )
        await self.ensure_connected()
        loop = self._loop or asyncio.get_running_loop()

        try:
            bars = await self._run_with_ib(
                lambda client: client.reqHistoricalData(
                    contract,
                    endDateTime=end_datetime,
                    durationStr=duration,
                    barSizeSetting=bar_size,
                    whatToShow=what_to_show,
                    useRTH=use_rth,
                    keepUpToDate=keep_up_to_date,
                )
            )
        except Exception as exc:  # pragma: no cover - network failure
            raise IBMarketDataError("Failed to subscribe to historical bars") from exc

        if emit_history:
            for bar in list(bars):
                loop.call_soon_threadsafe(_queue_offer, queue, _build_historical_bar(bar))

        def handle(updated_bars: Any, has_new_bar: bool | None = None) -> None:
            try:
                if not updated_bars:
                    return
                latest = updated_bars[-1]
            except Exception:  # pragma: no cover - defensive
                latest = getattr(bars, "last", None) or getattr(updated_bars, "last", None)
            if latest is None:
                return
            loop.call_soon_threadsafe(
                _queue_offer,
                queue,
                _build_historical_bar(latest),
            )

        bars.updateEvent += handle  # type: ignore[attr-defined]

        try:
            while True:
                yield await queue.get()
        finally:
            bars.updateEvent -= handle  # type: ignore[attr-defined]
            await self._run_with_ib(lambda client: client.cancelHistoricalData(bars))

    async def stream_market_depth(
        self,
        contract: Any,
        *,
        depth: int | None = None,
    ) -> AsyncIterator[DOMSnapshot]:
        """Yield depth-of-market snapshots as they arrive."""

        queue: asyncio.Queue[DOMSnapshot] = asyncio.Queue(self._settings.market_data_queue_size)
        ib = await self.ensure_connected()
        loop = self._loop or asyncio.get_running_loop()
        depth_rows = depth or self._settings.market_data_depth_rows

        exchanges: tuple[dict[str, Any], ...] = ()
        try:
            raw_exchanges = await self._run_with_ib(lambda client: client.reqMktDepthExchanges())
        except Exception:  # pragma: no cover - best effort metadata fetch
            LOGGER.debug("Failed to fetch market depth exchanges metadata", exc_info=True)
        else:
            exchanges = _build_depth_exchanges(raw_exchanges, contract)

        try:
            ticker = await self._run_with_ib(lambda client: client.reqMktDepth(contract, numRows=depth_rows))
        except Exception as exc:  # pragma: no cover - network failure
            raise IBMarketDataError("Failed to subscribe to market depth") from exc

        def handle(_ticker: Any) -> None:
            snapshot = _build_dom_snapshot(ticker, exchanges)
            loop.call_soon_threadsafe(_queue_offer, queue, snapshot)

        ticker.updateEvent += handle  # type: ignore[attr-defined]

        try:
            while True:
                yield await queue.get()
        finally:
            ticker.updateEvent -= handle  # type: ignore[attr-defined]
            await self._run_with_ib(lambda client: client.cancelMktDepth(contract))

    async def stream_real_time_price(
        self,
        contract: Any,
        *,
        snapshot: bool = False,
    ) -> AsyncIterator[RealTimePrice]:
        """Yield real-time price ticks."""

        queue: asyncio.Queue[RealTimePrice] = asyncio.Queue(self._settings.market_data_queue_size)
        ib = await self.ensure_connected()
        loop = self._loop or asyncio.get_running_loop()

        try:
            ticker = await self._run_with_ib(
                lambda client: client.reqMktData(contract, "", snapshot, False)
            )
        except Exception as exc:  # pragma: no cover - network failure
            raise IBMarketDataError("Failed to subscribe to real-time prices") from exc

        reference_ticker = _resolve_reference_ticker(ib, contract, ticker)
        pending_event = getattr(ib, "pendingTickersEvent", None)

        def handle_pending(pending: Any) -> None:
            for candidate in _iter_tickers(pending):
                if _tickers_match(candidate, reference_ticker):
                    loop.call_soon_threadsafe(
                        _queue_offer,
                        queue,
                        _build_realtime_price(candidate),
                    )
                    break

        def handle_update(_ticker: Any) -> None:
            loop.call_soon_threadsafe(
                _queue_offer,
                queue,
                _build_realtime_price(_ticker),
            )

        use_pending = pending_event is not None
        if use_pending:
            pending_event += handle_pending  # type: ignore[attr-defined]
        else:  # pragma: no cover - fallback when pending event unavailable
            LOGGER.debug("pendingTickersEvent unavailable; falling back to per-ticker updates")
            ticker.updateEvent += handle_update  # type: ignore[attr-defined]

        try:
            while True:
                yield await queue.get()
        finally:
            if use_pending:
                pending_event -= handle_pending  # type: ignore[attr-defined]
            else:  # pragma: no cover - fallback when pending event unavailable
                ticker.updateEvent -= handle_update  # type: ignore[attr-defined]
            await self._run_with_ib(lambda client: client.cancelMktData(contract))

    async def qualify_contract(self, contract: Any) -> Any:
        """Populate missing identifiers by qualifying a contract with IB."""

        async def qualify(ib: IB) -> Any:
            qualified = await ib.qualifyContractsAsync(contract)
            if not qualified:
                raise IBMarketDataError("Contract qualification returned no results")
            return qualified[0]

        try:
            return await self._run_with_ib_async(qualify)
        except IBMarketDataError:
            raise
        except Exception as exc:  # pragma: no cover - network failure
            raise IBMarketDataError("Failed to qualify contract") from exc

    async def _submit_order(self, contract: Any, order: Any) -> OrderResult:
        try:
            return await self._run_with_ib(lambda ib: self._place_order(ib, contract, order))
        except ValueError as exc:
            raise IBOrderError(str(exc)) from exc
        except Exception as exc:  # pragma: no cover - runtime failure
            raise IBOrderError("Failed to submit order") from exc

    @staticmethod
    def _place_order(ib: IB, contract: Any, order: Any) -> OrderResult:
        trade = ib.placeOrder(contract, order)
        status = getattr(trade, "orderStatus", None)
        order_obj = getattr(trade, "order", order)
        return OrderResult(
            order_id=int(getattr(order_obj, "orderId", 0) or 0),
            status=getattr(status, "status", ""),
            filled=float(getattr(status, "filled", 0.0) or 0.0) if status else 0.0,
            remaining=float(getattr(status, "remaining", 0.0) or 0.0) if status else 0.0,
            avg_fill_price=_optional_float(getattr(status, "avgFillPrice", None)) if status else None,
            contract=_contract_to_dict(getattr(trade, "contract", contract)),
        )

    async def _run_with_ib(self, func: Callable[[IB], T]) -> T:
        ib = await self.ensure_connected()
        if self._call_runner is not None:
            return await self._call_runner(func, ib)
        # Run directly in the current async context instead of using thread pool
        # since ib_async methods need to run in an event loop
        return func(ib)

    async def _run_with_ib_async(self, func: Callable[[IB], Awaitable[T]]) -> T:
        ib = await self.ensure_connected()
        # For async functions, we can call them directly since we're already in an async context
        return await func(ib)


def _safe_get(obj: Any, attr: str) -> Any:
    return getattr(obj, attr, None) if obj is not None else None


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_ib_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)

    text = str(value)
    for fmt in ("%Y%m%d %H:%M:%S", "%Y%m%d", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return datetime.now(timezone.utc)


def _contract_to_dict(contract: Any) -> dict[str, Any]:
    if contract is None:
        return {}
    fields = [
        "conId",
        "symbol",
        "secType",
        "currency",
        "exchange",
        "primaryExchange",
        "localSymbol",
        "tradingClass",
        "lastTradeDateOrContractMonth",
    ]
    result: dict[str, Any] = {}
    for field in fields:
        value = getattr(contract, field, None)
        if value not in (None, ""):
            result[field] = value
    return result


def _queue_offer(queue: "asyncio.Queue[T]", item: T) -> None:
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:  # pragma: no cover - defensive
            pass


def _build_historical_bar(bar: Any) -> HistoricalBar:
    return HistoricalBar(
        time=_parse_ib_datetime(getattr(bar, "date", datetime.now(timezone.utc))),
        open=float(getattr(bar, "open", 0.0) or 0.0),
        high=float(getattr(bar, "high", 0.0) or 0.0),
        low=float(getattr(bar, "low", 0.0) or 0.0),
        close=float(getattr(bar, "close", 0.0) or 0.0),
        volume=float(getattr(bar, "volume", 0.0) or 0.0),
        wap=_optional_float(getattr(bar, "wap", None)),
        count=_optional_int(getattr(bar, "barCount", None)),
    )


def _build_dom_snapshot(
    ticker: Any, exchanges: tuple[dict[str, Any], ...] | None = None
) -> DOMSnapshot:
    bids = tuple(
        DOMLevel(
            price=float(getattr(level, "price", 0.0) or 0.0),
            size=float(getattr(level, "size", 0.0) or 0.0),
            market_maker=getattr(level, "marketMaker", None),
            position=int(getattr(level, "position", 0) or 0),
        )
        for level in getattr(ticker, "domBids", [])
    )
    asks = tuple(
        DOMLevel(
            price=float(getattr(level, "price", 0.0) or 0.0),
            size=float(getattr(level, "size", 0.0) or 0.0),
            market_maker=getattr(level, "marketMaker", None),
            position=int(getattr(level, "position", 0) or 0),
        )
        for level in getattr(ticker, "domAsks", [])
    )
    return DOMSnapshot(
        bids=bids,
        asks=asks,
        timestamp=datetime.now(timezone.utc),
        exchanges=tuple(exchanges or ()),
    )


def _resolve_reference_ticker(ib: Any, contract: Any, fallback: Any) -> Any:
    ticker_func = getattr(ib, "ticker", None)
    if callable(ticker_func):
        try:
            reference = ticker_func(contract)
        except Exception:  # pragma: no cover - defensive
            LOGGER.debug("Failed to resolve ticker() reference", exc_info=True)
        else:
            if reference is not None:
                return reference
    return fallback


def _iter_tickers(container: Any) -> tuple[Any, ...]:
    if container is None:
        return ()
    if isinstance(container, tuple):
        return container
    if isinstance(container, list):
        return tuple(container)
    if isinstance(container, set):
        return tuple(container)
    return (container,)


def _tickers_match(left: Any, right: Any) -> bool:
    if left is right:
        return True
    left_contract = getattr(left, "contract", None)
    right_contract = getattr(right, "contract", None)
    if left_contract is right_contract and left_contract is not None:
        return True
    left_id = _optional_int(getattr(left_contract, "conId", None))
    right_id = _optional_int(getattr(right_contract, "conId", None))
    if left_id is not None and right_id is not None and left_id == right_id:
        return True
    left_symbol = getattr(left_contract, "symbol", None)
    right_symbol = getattr(right_contract, "symbol", None)
    left_sec_type = getattr(left_contract, "secType", None)
    right_sec_type = getattr(right_contract, "secType", None)
    left_exchange = getattr(left_contract, "exchange", None)
    right_exchange = getattr(right_contract, "exchange", None)
    if left_symbol and right_symbol and left_symbol == right_symbol:
        if not left_sec_type or not right_sec_type or left_sec_type == right_sec_type:
            if not left_exchange or not right_exchange or left_exchange == right_exchange:
                return True
    return False


def _build_depth_exchanges(raw: Any, contract: Any) -> tuple[dict[str, Any], ...]:
    result: list[dict[str, Any]] = []
    iterable = raw if isinstance(raw, (list, tuple)) else list(raw or [])
    for entry in iterable:
        payload: dict[str, Any] = {}
        for attr in (
            "exchange",
            "secType",
            "listingExchange",
            "description",
            "dataType",
        ):
            value = getattr(entry, attr, None)
            if value not in (None, ""):
                payload[attr] = value
        agg_group = _optional_int(getattr(entry, "aggGroup", None))
        if agg_group is not None:
            payload["aggGroup"] = agg_group
        if not payload:
            continue
        result.append(payload)
    if not result:
        return tuple()
    contract_exchange = getattr(contract, "exchange", None)
    if contract_exchange:
        filtered = [item for item in result if item.get("exchange") in (contract_exchange, None)]
        if filtered:
            result = filtered
    return tuple(result)


def _build_realtime_price(ticker: Any) -> RealTimePrice:
    contract = getattr(ticker, "contract", None)
    symbol = getattr(contract, "symbol", None) if contract else None
    return RealTimePrice(
        symbol=symbol or "",
        bid=_optional_float(getattr(ticker, "bid", None)),
        ask=_optional_float(getattr(ticker, "ask", None)),
        last=_optional_float(getattr(ticker, "last", None)),
        last_size=_optional_float(getattr(ticker, "lastSize", None)),
        close=_optional_float(getattr(ticker, "close", None)),
        timestamp=datetime.now(timezone.utc),
        bid_size=_optional_float(getattr(ticker, "bidSize", None)),
        ask_size=_optional_float(getattr(ticker, "askSize", None)),
        open=_optional_float(getattr(ticker, "open", None)),
        high=_optional_float(getattr(ticker, "high", None)),
        low=_optional_float(getattr(ticker, "low", None)),
        volume=_optional_float(getattr(ticker, "volume", None)),
    )


__all__ = [
    "IBAsyncClient",
    "AccountSummaryItem",
    "PositionItem",
]
