"""Deterministic simulated broker adapter."""

from __future__ import annotations

import asyncio
import math
import random
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.broker.adapter import (
    BrokerAdapterManifest,
    BrokerCapabilities,
    BrokerConnectionState,
)
from ati_shared_sdk.common.broker.dto import (
    AccountSummaryItem,
    DOMSnapshot,
    FutureOrderRequest,
    HistoricalBar,
    HistoricalTickBidAsk,
    HistoricalTickLast,
    OptionOrderRequest,
    OrderResult,
    PositionItem,
    RealTimePrice,
    StockOrderRequest,
    TickByTickBidAsk,
    TickByTickLast,
    TickByTickMidPoint,
)
from ati_shared_sdk.common.broker.errors import (
    BrokerCapabilityError,
    BrokerOrderError,
    dom_not_supported,
    options_trading_not_supported,
)
from ati_shared_sdk.common.trade_update import TradeUpdate

NY = ZoneInfo("America/New_York")


@dataclass(frozen=True, slots=True)
class SimInstrument:
    symbol: str
    asset_class: str
    sec_type: str
    exchange: str
    currency: str
    tick_size: float
    point_value: float
    base_price: float
    daily_volatility: float
    gap_probability: float
    gap_sigma_multiplier: float
    base_volume: int


@dataclass(slots=True)
class SimOrder:
    order_id: int
    client_order_id: str | None
    symbol: str
    sec_type: str
    side: str
    quantity: float
    order_type: str
    limit_price: float | None
    stop_price: float | None
    status: str
    filled: float = 0.0
    remaining: float = 0.0
    avg_fill_price: float | None = None
    realized_pnl: float | None = None
    account: str | None = None
    contract: dict[str, Any] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(slots=True)
class SimPosition:
    symbol: str
    sec_type: str
    exchange: str
    currency: str
    quantity: float
    avg_cost: float
    contract_id: int | None = None
    local_symbol: str | None = None
    trading_class: str | None = None


class _AsyncIteratorWithReqId:
    def __init__(self, iterator: AsyncIterator[Any], req_id: int | None = None) -> None:
        self._iterator = iterator
        self.req_id = req_id

    def __aiter__(self) -> "_AsyncIteratorWithReqId":
        return self

    async def __anext__(self) -> Any:
        return await self._iterator.__anext__()

    async def aclose(self) -> None:
        close = getattr(self._iterator, "aclose", None)
        if callable(close):
            await close()


class SimBrokerAdapter:
    adapter_id = "sim"

    def __init__(self, settings: Mapping[str, Any] | None = None) -> None:
        settings = settings or {}
        self._account = str(settings.get("account") or "SIM-001")
        self._currency = str(settings.get("currency") or "USD")
        self._initial_cash = float(settings.get("initial_cash") or 1_000_000.0)
        self._cash = self._initial_cash
        self._commission_per_order = float(settings.get("commission_per_order") or 1.0)
        self._slippage_bps = float(settings.get("slippage_bps") or 1.0)
        self._seed = int(settings.get("seed") or 20260701)
        self._rng = random.Random(self._seed)
        self._connected = False
        self._connected_since: datetime | None = None
        self._next_order_id = 100000
        self._next_req_id = 500000
        self._orders: dict[int, SimOrder] = {}
        self._positions: dict[str, SimPosition] = {}
        self._executions: list[TradeUpdate] = []
        self._trade_update_handler: Callable[[TradeUpdate], Awaitable[None]] | None = None
        self._position_update_handler: Callable[[list[PositionItem]], Awaitable[None]] | None = None
        self._account_update_handler: Callable[[list[AccountSummaryItem]], Awaitable[None]] | None = None
        self._connection_listeners: list[
            Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
        ] = []
        self._resub_tasks: list[Callable[[], Awaitable[None]]] = []
        self._lock = asyncio.Lock()
        self._instruments = _build_instruments()
        self._bars: dict[str, list[HistoricalBar]] = {}
        self._generated_sessions: dict[str, set[Any]] = {}
        self._ensure_market_generated()

    async def start(self) -> None:
        await self.connect()

    async def close(self) -> None:
        await self.disconnect(reason="shutdown")

    async def connect(self) -> None:
        self._connected = True
        self._connected_since = datetime.now(timezone.utc)
        self._notify_connection("connected")

    async def disconnect(self, reason: str | None = None) -> None:
        self._connected = False
        self._notify_connection("disconnected", reconnect_reason=reason)

    async def reconnect(self, *, reason: str | None = None) -> None:
        await self.disconnect(reason=reason)
        await self.connect()
        for task_factory in list(self._resub_tasks):
            with suppress(Exception):
                await task_factory()

    async def ensure_connected(self) -> None:
        if not self._connected:
            await self.connect()

    def manifest(self) -> BrokerAdapterManifest:
        return BrokerAdapterManifest(
            adapter_id=self.adapter_id,
            display_name="Simulated Broker Adapter",
            adapter_version="0.1.0",
            protocol_version="1.0",
            environment="SIMULATED",
            entrypoint="src.broker_adapters.sim:create_adapter",
            capabilities=self.capabilities(),
        )

    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            default_time_in_force="DAY",
            adapter_name=self.adapter_id,
            environment="SIMULATED",
            asset_classes={"STK", "FUT"},
            order_types={"MKT", "LMT", "STP", "STP LMT"},
            time_in_force={"DAY", "GTC"},
            market_data_streams={"historical_bars", "realtime_price", "tick_by_tick"},
            account_features={"summary", "positions", "pnl", "position_updates"},
            supports_fractional=False,
            supports_shorting=True,
            supports_replace=False,
            supports_partial_fills=False,
            supports_screener=False,
            supports_options=False,
            supports_futures=True,
            default_asset_class="FUT",
            symbol_examples={
                "FUT": ["MNQ", "MES", "M2K"],
                "STK": ["AAPL", "TSLA", "NVDA"],
            },
            native={"symbols": sorted(self._instruments)},
        )

    def connection_state_snapshot(self) -> BrokerConnectionState:
        return BrokerConnectionState(
            connected=self._connected,
            adapter=self.adapter_id,
            state="connected" if self._connected else "disconnected",
            connected_since=self._connected_since,
        )

    def set_trade_update_handler(
        self, handler: Callable[[TradeUpdate], Awaitable[None]] | None
    ) -> None:
        self._trade_update_handler = handler

    def set_position_update_handler(
        self, handler: Callable[[list[PositionItem]], Awaitable[None]] | None
    ) -> None:
        self._position_update_handler = handler

    def set_account_update_handler(
        self, handler: Callable[[list[AccountSummaryItem]], Awaitable[None]] | None
    ) -> None:
        self._account_update_handler = handler

    def add_connection_listener(
        self, listener: Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
    ) -> None:
        self._connection_listeners.append(listener)

    def remove_connection_listener(
        self, listener: Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
    ) -> None:
        with suppress(ValueError):
            self._connection_listeners.remove(listener)

    def add_resub_task(self, coro_factory: Callable[[], Awaitable[None]]) -> None:
        self._resub_tasks.append(coro_factory)

    async def get_account_summary(self, account: str | None = None) -> list[AccountSummaryItem]:
        await self.ensure_connected()
        account_id = account or self._account
        positions_value = sum(self._mark_position_value(position) for position in self._positions.values())
        net_liq = self._cash + positions_value
        return [
            AccountSummaryItem(account_id, "Currency", self._currency, self._currency),
            AccountSummaryItem(account_id, "TotalCashValue", f"{self._cash:.2f}", self._currency),
            AccountSummaryItem(account_id, "NetLiquidation", f"{net_liq:.2f}", self._currency),
            AccountSummaryItem(account_id, "GrossPositionValue", f"{positions_value:.2f}", self._currency),
            AccountSummaryItem(account_id, "AvailableFunds", f"{self._cash:.2f}", self._currency),
        ]

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None] | None:
        return {"RealizedPnL": 0.0, "UnrealizedPnL": self._unrealized_pnl()}

    async def get_positions(self) -> list[PositionItem]:
        await self.ensure_connected()
        return [self._position_item(position) for position in self._positions.values()]

    async def place_stock_order(self, request: StockOrderRequest) -> OrderResult:
        return await self._place_order(
            symbol=request.symbol,
            sec_type="STK",
            side=request.side,
            quantity=request.quantity,
            order_type=request.order_type,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            exchange=request.exchange,
            currency=request.currency,
            client_order_id=request.client_order_id,
            account=request.account,
            order_id=(int(request.adapter_order_id) if request.adapter_order_id else None),
        )

    async def place_future_order(self, request: FutureOrderRequest) -> OrderResult:
        return await self._place_order(
            symbol=request.symbol,
            sec_type="FUT",
            side=request.side,
            quantity=request.quantity,
            order_type=request.order_type,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            exchange=request.exchange,
            currency=request.currency,
            client_order_id=request.client_order_id,
            account=request.account,
            order_id=(int(request.adapter_order_id) if request.adapter_order_id else None),
            local_symbol=request.local_symbol,
            trading_class=request.trading_class,
            contract_id=request.contract_id,
        )

    async def place_option_order(self, request: OptionOrderRequest) -> OrderResult:
        raise options_trading_not_supported()

    async def cancel_order(self, order_id: int | str) -> None:
        async with self._lock:
            try:
                numeric_id = int(str(order_id))
            except Exception as exc:
                raise BrokerOrderError("Invalid order identifier") from exc
            order = self._orders.get(numeric_id)
            if order is None:
                raise BrokerOrderError("Order not found", code="order_not_found")
            if order.status not in {"Submitted", "PendingSubmit"}:
                raise BrokerOrderError("Order is not cancellable", code="order_not_cancellable")
            order.status = "Cancelled"
            order.updated_at = datetime.now(timezone.utc)
            order.remaining = max(0.0, order.quantity - order.filled)
            await self._emit_trade_update(self._order_update(order, "orderStatusEvent"))

    async def request_open_orders(self) -> list[TradeUpdate]:
        return [
            self._order_update(order, "poll.open_orders")
            for order in self._orders.values()
            if order.status in {"PendingSubmit", "Submitted"}
        ]

    async def request_executions(self, since: datetime | str | None = None) -> list[TradeUpdate]:
        return list(self._executions)

    async def request_completed_orders(self) -> list[TradeUpdate]:
        return [
            self._order_update(order, "poll.completed_orders")
            for order in self._orders.values()
            if order.status in {"Filled", "Cancelled", "Rejected"}
        ]

    async def qualify_contract(self, contract: Mapping[str, Any]) -> dict[str, Any]:
        instrument = self._resolve_instrument(contract)
        return self._contract_payload(instrument, contract)

    async def request_contract_details(self, contract: Mapping[str, Any]) -> list[dict[str, Any]]:
        qualified = await self.qualify_contract(contract)
        return [{"contract": qualified, "marketName": qualified.get("symbol"), "minTick": qualified.get("minTick")}]

    async def request_option_parameters(
        self, *, symbol: str, con_id: int, sec_type: str = "STK", exchange: str = ""
    ) -> list[dict[str, Any]]:
        raise options_trading_not_supported()

    async def request_scanner_parameters(self) -> str:
        raise BrokerCapabilityError("Scanner is not supported by the sim adapter", code="scanner_not_supported")

    async def request_scanner_data(
        self,
        payload: Mapping[str, Any],
        *,
        tag_filters: Iterable[Mapping[str, Any]] | None = None,
        stream_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        raise BrokerCapabilityError("Scanner is not supported by the sim adapter", code="scanner_not_supported")

    async def request_market_snapshot(
        self,
        contract: Mapping[str, Any],
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]:
        instrument = self._resolve_instrument(contract)
        price = self._latest_price(instrument)
        return {
            "contract": self._contract_payload(instrument, contract),
            "symbol": instrument.symbol,
            "bid": price.bid,
            "ask": price.ask,
            "last": price.last,
            "close": price.close,
            "timestamp": price.timestamp.isoformat(),
            "source": "sim",
        }

    async def request_option_snapshot(
        self, contract: Mapping[str, Any], *, snapshot_timeout: float | None = None
    ) -> dict[str, Any]:
        raise options_trading_not_supported()

    async def request_option_greeks(
        self, contract: Mapping[str, Any], *, snapshot_timeout: float | None = None
    ) -> dict[str, Any]:
        raise options_trading_not_supported()

    async def get_historical_data(
        self,
        contract: Mapping[str, Any],
        *,
        end_datetime: datetime | str | None = None,
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> list[HistoricalBar]:
        instrument = self._resolve_instrument(contract)
        timeframe = _bar_size_to_timeframe(bar_size)
        bars = self._aggregate_bars(instrument.symbol, timeframe)
        end_at = _parse_request_datetime(end_datetime)
        if end_at is None:
            return list(bars[-_duration_limit(duration, timeframe):])
        self._ensure_market_generated_until(end_at.astimezone(NY).date() + timedelta(days=1))
        bars = self._aggregate_bars(instrument.symbol, timeframe)
        start_at = end_at - _duration_delta(duration, timeframe)
        return [bar for bar in bars if start_at <= bar.time <= end_at]

    async def get_historical_ticks(
        self,
        contract: Mapping[str, Any],
        *,
        start_datetime: datetime | str | None = None,
        end_datetime: datetime | str | None = None,
        number_of_ticks: int = 1000,
        what_to_show: str = "MIDPOINT",
        use_rth: bool = False,
        ignore_size: bool = False,
    ) -> list[HistoricalTickBidAsk | HistoricalTickLast]:
        instrument = self._resolve_instrument(contract)
        bars = self._bars[instrument.symbol]
        ticks: list[HistoricalTickBidAsk | HistoricalTickLast] = []
        for bar in bars[-max(1, min(number_of_ticks, 1000)):]:
            spread = self._spread(instrument, bar.close)
            if str(what_to_show).upper() in {"BID_ASK", "BIDASK"}:
                ticks.append(
                    HistoricalTickBidAsk(
                        time=bar.time,
                        bid_price=_round_tick(bar.close - spread / 2, instrument.tick_size),
                        ask_price=_round_tick(bar.close + spread / 2, instrument.tick_size),
                        bid_size=max(1.0, bar.volume * 0.001),
                        ask_size=max(1.0, bar.volume * 0.001),
                    )
                )
            else:
                ticks.append(
                    HistoricalTickLast(time=bar.time, price=bar.close, size=max(1.0, bar.volume * 0.001))
                )
        return ticks

    async def stream_historical_bars(
        self,
        contract: Mapping[str, Any],
        *,
        end_datetime: datetime | str | None = None,
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
        keep_up_to_date: bool = True,
        emit_history: bool = False,
    ) -> AsyncIterator[HistoricalBar]:
        instrument = self._resolve_instrument(contract)
        req_id = self._next_request_id()
        timeframe = _bar_size_to_timeframe(bar_size)
        bars = self._aggregate_bars(instrument.symbol, timeframe)

        async def iterator() -> AsyncIterator[HistoricalBar]:
            if emit_history:
                for bar in bars[-_duration_limit(duration, timeframe):]:
                    yield bar
            elif bars:
                yield bars[-1]
            index = len(bars) - 1
            while keep_up_to_date:
                await asyncio.sleep(1.0)
                index = (index + 1) % len(bars)
                yield bars[index]

        return _AsyncIteratorWithReqId(iterator(), req_id)

    async def stream_real_time_price(
        self, contract: Mapping[str, Any], *, snapshot: bool = False
    ) -> AsyncIterator[RealTimePrice]:
        instrument = self._resolve_instrument(contract)
        req_id = self._next_request_id()

        async def iterator() -> AsyncIterator[RealTimePrice]:
            while True:
                yield self._latest_price(instrument)
                if snapshot:
                    return
                await asyncio.sleep(1.0)

        return _AsyncIteratorWithReqId(iterator(), req_id)

    async def stream_tick_by_tick_data(
        self,
        contract: Mapping[str, Any],
        *,
        tick_type: str = "BidAsk",
        number_of_ticks: int = 0,
        ignore_size: bool = False,
    ) -> AsyncIterator[TickByTickBidAsk | TickByTickLast | TickByTickMidPoint]:
        instrument = self._resolve_instrument(contract)
        req_id = self._next_request_id()

        async def iterator() -> AsyncIterator[TickByTickBidAsk | TickByTickLast | TickByTickMidPoint]:
            while True:
                price = self._latest_price(instrument)
                mid = price.last or price.close or instrument.base_price
                if tick_type.lower() == "midpoint":
                    yield TickByTickMidPoint(time=price.timestamp, mid_price=mid)
                elif tick_type.lower() == "last":
                    yield TickByTickLast(time=price.timestamp, price=mid, size=price.last_size or 1.0)
                else:
                    yield TickByTickBidAsk(
                        time=price.timestamp,
                        bid_price=price.bid or mid,
                        ask_price=price.ask or mid,
                        bid_size=price.bid_size or 1.0,
                        ask_size=price.ask_size or 1.0,
                    )
                await asyncio.sleep(1.0)

        return _AsyncIteratorWithReqId(iterator(), req_id)

    async def stream_market_depth(
        self, contract: Mapping[str, Any], *, depth: int | None = None
    ) -> AsyncIterator[DOMSnapshot]:
        raise dom_not_supported()

    async def _place_order(
        self,
        *,
        symbol: str,
        sec_type: str,
        side: str,
        quantity: float,
        order_type: str,
        limit_price: float | None,
        stop_price: float | None,
        exchange: str,
        currency: str,
        client_order_id: str | None,
        account: str | None,
        order_id: int | None,
        local_symbol: str | None = None,
        trading_class: str | None = None,
        contract_id: int | None = None,
    ) -> OrderResult:
        await self.ensure_connected()
        instrument = self._resolve_symbol(symbol)
        if instrument.sec_type != sec_type:
            raise BrokerOrderError(f"Instrument {symbol} is not {sec_type}", code="instrument_type_mismatch")
        quantity = float(quantity)
        if quantity <= 0:
            raise BrokerOrderError("Order quantity must be positive", code="invalid_quantity")
        now = datetime.now(timezone.utc)
        async with self._lock:
            numeric_id = int(order_id) if order_id else self._next_order_id
            self._next_order_id = max(self._next_order_id + 1, numeric_id + 1)
            contract = self._contract_payload(
                instrument,
                {
                    "exchange": exchange,
                    "currency": currency,
                    "localSymbol": local_symbol,
                    "tradingClass": trading_class,
                    "conId": contract_id,
                },
            )
            order = SimOrder(
                order_id=numeric_id,
                client_order_id=client_order_id,
                symbol=instrument.symbol,
                sec_type=instrument.sec_type,
                side=side.upper(),
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                status="Submitted",
                filled=0.0,
                remaining=quantity,
                account=account or self._account,
                contract=contract,
                created_at=now,
                updated_at=now,
            )
            self._orders[numeric_id] = order
            await self._emit_trade_update(self._order_update(order, "trade.placeOrder"))
            if self._is_fillable(order, instrument):
                await self._fill_order(order, instrument)
            else:
                await self._emit_trade_update(self._order_update(order, "orderStatusEvent"))
            return OrderResult(
                adapter_id=self.adapter_id,
                adapter_order_id=str(order.order_id),
                status=order.status,
                filled=order.filled,
                remaining=order.remaining,
                avg_fill_price=order.avg_fill_price,
                contract=dict(order.contract or {}),
                adapter_order_ref=str(order.order_id),
                adapter_metadata={"schemaVersion": 1, "native": {}},
            )

    async def _fill_order(self, order: SimOrder, instrument: SimInstrument) -> None:
        price = self._fill_price(order, instrument)
        order.filled = order.quantity
        order.remaining = 0.0
        order.avg_fill_price = price
        order.status = "Filled"
        order.updated_at = datetime.now(timezone.utc)
        multiplier = instrument.point_value
        signed_qty = order.quantity if order.side == "BUY" else -order.quantity
        notional = signed_qty * price * multiplier
        self._cash -= notional
        self._cash -= self._commission_per_order
        order.realized_pnl = self._apply_position(order, instrument, price, signed_qty)
        status_update = self._order_update(order, "orderStatusEvent")
        await self._emit_trade_update(status_update)
        execution = self._order_update(order, "execDetailsEvent")
        execution.last_fill_price = price
        execution.last_fill_quantity = order.quantity
        self._executions.append(execution)
        await self._emit_trade_update(execution)
        commission = self._order_update(order, "commissionReportEvent")
        commission.commission = self._commission_per_order
        commission.realized_pnl = order.realized_pnl
        commission.unrealized_pnl = None
        await self._emit_trade_update(commission)
        await self._emit_position_update()

    def _apply_position(
        self, order: SimOrder, instrument: SimInstrument, price: float, signed_qty: float
    ) -> float | None:
        existing = self._positions.get(instrument.symbol)
        if existing is None:
            self._positions[instrument.symbol] = SimPosition(
                symbol=instrument.symbol,
                sec_type=instrument.sec_type,
                exchange=instrument.exchange,
                currency=instrument.currency,
                quantity=signed_qty,
                avg_cost=price,
                contract_id=int(order.contract.get("conId")) if order.contract and order.contract.get("conId") else None,
                local_symbol=order.contract.get("localSymbol") if order.contract else None,
                trading_class=order.contract.get("tradingClass") if order.contract else None,
            )
            return None
        realized_pnl: float | None = None
        if existing.quantity and (existing.quantity > 0) != (signed_qty > 0):
            closed_qty = min(abs(existing.quantity), abs(signed_qty))
            direction = 1.0 if existing.quantity > 0 else -1.0
            realized_pnl = (price - existing.avg_cost) * closed_qty * instrument.point_value * direction
        new_qty = existing.quantity + signed_qty
        if abs(new_qty) <= 1e-9:
            self._positions.pop(instrument.symbol, None)
            return realized_pnl
        if existing.quantity == 0 or (existing.quantity > 0) == (signed_qty > 0):
            existing.avg_cost = (
                abs(existing.quantity) * existing.avg_cost + abs(signed_qty) * price
            ) / abs(new_qty)
        elif (existing.quantity > 0) != (new_qty > 0):
            existing.avg_cost = price
        existing.quantity = new_qty
        return realized_pnl

    def _is_fillable(self, order: SimOrder, instrument: SimInstrument) -> bool:
        last = self._latest_price(instrument).last or instrument.base_price
        if order.order_type == "MKT":
            return True
        if order.order_type == "LMT":
            if order.limit_price is None:
                return False
            return last <= order.limit_price if order.side == "BUY" else last >= order.limit_price
        if order.order_type == "STP":
            if order.stop_price is None:
                return False
            return last >= order.stop_price if order.side == "BUY" else last <= order.stop_price
        if order.order_type == "STP LMT":
            if order.stop_price is None or order.limit_price is None:
                return False
            triggered = last >= order.stop_price if order.side == "BUY" else last <= order.stop_price
            limited = last <= order.limit_price if order.side == "BUY" else last >= order.limit_price
            return triggered and limited
        return False

    def _fill_price(self, order: SimOrder, instrument: SimInstrument) -> float:
        last = self._latest_price(instrument).last or instrument.base_price
        slippage = last * (self._slippage_bps / 10000.0)
        price = last + slippage if order.side == "BUY" else last - slippage
        return _round_tick(price, instrument.tick_size)

    def _order_update(self, order: SimOrder, source: str) -> TradeUpdate:
        status_payload = {
            "orderId": order.order_id,
            "status": order.status,
            "filled": order.filled,
            "remaining": order.remaining,
            "avgFillPrice": order.avg_fill_price,
            "lastFillPrice": order.avg_fill_price,
        }
        order_payload = {
            "orderId": order.order_id,
            "action": order.side,
            "totalQuantity": order.quantity,
            "orderType": order.order_type,
            "lmtPrice": order.limit_price,
            "auxPrice": order.stop_price,
            "account": order.account,
            "orderRef": order.client_order_id,
            "clientOrderId": order.client_order_id,
        }
        return TradeUpdate(
            adapter_id=self.adapter_id,
            adapter_order_id=order.order_id,
            adapter_order_ref=str(order.order_id),
            adapter_execution_id=(
                f"sim-{order.order_id}" if source in {"execDetailsEvent", "commissionReportEvent"} else None
            ),
            adapter_metadata={"schemaVersion": 1, "native": {}},
            status=order.status,
            filled=order.filled,
            remaining=order.remaining,
            avg_fill_price=order.avg_fill_price,
            last_fill_price=order.avg_fill_price,
            last_fill_quantity=order.filled if order.status == "Filled" else None,
            commission=self._commission_per_order if source == "commissionReportEvent" else None,
            realized_pnl=order.realized_pnl if source == "commissionReportEvent" else None,
            unrealized_pnl=None,
            event_time=order.updated_at or datetime.now(timezone.utc),
            message={
                "source": source,
                "order": order_payload,
                "status": status_payload,
                "contract": dict(order.contract or {}),
                "commissionReport": self._commission_report_payload(order, source),
            },
            client_order_id=order.client_order_id,
        )

    def _commission_report_payload(self, order: SimOrder, source: str) -> dict[str, Any]:
        if source != "commissionReportEvent":
            return {}
        payload: dict[str, Any] = {
            "commission": self._commission_per_order,
            "currency": self._currency,
        }
        if order.realized_pnl is not None:
            payload["realizedPNL"] = order.realized_pnl
        return payload

    async def _emit_trade_update(self, update: TradeUpdate) -> None:
        handler = self._trade_update_handler
        if handler is not None:
            await handler(update)

    async def _emit_position_update(self) -> None:
        handler = self._position_update_handler
        if handler is not None:
            await handler(await self.get_positions())

    def _notify_connection(self, state: str, **payload: Any) -> None:
        snapshot = {
            "state": state,
            "connected": self._connected,
            "connected_since": self._connected_since,
            **payload,
        }
        for listener in list(self._connection_listeners):
            result = listener(state, snapshot)
            if asyncio.iscoroutine(result):
                asyncio.create_task(result)

    def _ensure_market_generated(self) -> None:
        if self._bars:
            return
        end_date = datetime.now(NY).date() + timedelta(days=1)
        self._ensure_market_generated_until(end_date)

    def _ensure_market_generated_until(self, end_date: Any) -> None:
        start_date = end_date - timedelta(days=15)
        current = start_date
        while current <= end_date:
            if current.weekday() < 5:
                for instrument in self._instruments.values():
                    existing = self._bars.setdefault(instrument.symbol, [])
                    generated = self._generated_sessions.setdefault(instrument.symbol, set())
                    if current in generated:
                        continue
                    previous_close = existing[-1].close if existing else instrument.base_price
                    existing.extend(_generate_session_bars(instrument, current, previous_close, self._rng))
                    generated.add(current)
            current += timedelta(days=1)
        for symbol in list(self._bars):
            self._bars[symbol].sort(key=lambda bar: bar.time)

    def _aggregate_bars(self, symbol: str, timeframe: str) -> list[HistoricalBar]:
        bars = self._bars[symbol]
        if timeframe == "1m":
            return bars
        minutes = {"5m": 5, "15m": 15, "1h": 60, "1d": 390}.get(timeframe, 1)
        result: list[HistoricalBar] = []
        for index in range(0, len(bars), minutes):
            chunk = bars[index:index + minutes]
            if not chunk:
                continue
            result.append(
                HistoricalBar(
                    time=chunk[-1].time,
                    open=chunk[0].open,
                    high=max(item.high for item in chunk),
                    low=min(item.low for item in chunk),
                    close=chunk[-1].close,
                    volume=sum(item.volume for item in chunk),
                    wap=sum(item.close * item.volume for item in chunk) / max(1.0, sum(item.volume for item in chunk)),
                    count=sum(item.count or 0 for item in chunk),
                )
            )
        return result

    def _resolve_symbol(self, symbol: str) -> SimInstrument:
        key = str(symbol or "").strip().upper()
        if key not in self._instruments:
            raise BrokerCapabilityError(
                f"Unsupported simulated instrument: {symbol}",
                code="unsupported_instrument",
                details={"symbol": symbol, "supported": sorted(self._instruments)},
            )
        return self._instruments[key]

    def _resolve_instrument(self, contract: Mapping[str, Any]) -> SimInstrument:
        symbol = contract.get("symbol") or contract.get("localSymbol") or contract.get("local_symbol")
        return self._resolve_symbol(str(symbol or ""))

    def _contract_payload(self, instrument: SimInstrument, source: Mapping[str, Any]) -> dict[str, Any]:
        con_id = source.get("conId") or source.get("contract_id")
        return {
            "conId": con_id or _stable_con_id(instrument.symbol),
            "symbol": instrument.symbol,
            "secType": instrument.sec_type,
            "exchange": source.get("exchange") or instrument.exchange,
            "currency": source.get("currency") or instrument.currency,
            "localSymbol": source.get("localSymbol") or source.get("local_symbol") or instrument.symbol,
            "tradingClass": source.get("tradingClass") or source.get("trading_class") or instrument.symbol,
            "primaryExchange": source.get("primaryExchange") or source.get("primary_exchange"),
            "minTick": instrument.tick_size,
            "multiplier": str(int(instrument.point_value)) if instrument.sec_type == "FUT" else None,
        }

    def _latest_price(self, instrument: SimInstrument) -> RealTimePrice:
        bar = self._bars[instrument.symbol][-1]
        spread = self._spread(instrument, bar.close)
        return RealTimePrice(
            symbol=instrument.symbol,
            bid=_round_tick(bar.close - spread / 2, instrument.tick_size),
            ask=_round_tick(bar.close + spread / 2, instrument.tick_size),
            last=bar.close,
            last_size=max(1.0, bar.volume * 0.001),
            close=bar.close,
            timestamp=datetime.now(timezone.utc),
            bid_size=max(1.0, bar.volume * 0.0015),
            ask_size=max(1.0, bar.volume * 0.0015),
            open=bar.open,
            high=bar.high,
            low=bar.low,
            volume=bar.volume,
        )

    def _spread(self, instrument: SimInstrument, price: float) -> float:
        base_bps = 2.5 if instrument.sec_type == "STK" else 1.0
        return max(instrument.tick_size, price * base_bps / 10000.0)

    def _mark_position_value(self, position: SimPosition) -> float:
        instrument = self._instruments[position.symbol]
        last = self._latest_price(instrument).last or instrument.base_price
        return position.quantity * last * instrument.point_value

    def _unrealized_pnl(self) -> float:
        total = 0.0
        for position in self._positions.values():
            instrument = self._instruments[position.symbol]
            last = self._latest_price(instrument).last or instrument.base_price
            total += (last - position.avg_cost) * position.quantity * instrument.point_value
        return total

    def _position_item(self, position: SimPosition) -> PositionItem:
        return PositionItem(
            account=self._account,
            contract_id=position.contract_id or _stable_con_id(position.symbol),
            symbol=position.symbol,
            sec_type=position.sec_type,
            exchange=position.exchange,
            currency=position.currency,
            position=position.quantity,
            avg_cost=position.avg_cost,
            local_symbol=position.local_symbol or position.symbol,
            trading_class=position.trading_class or position.symbol,
        )

    def _next_request_id(self) -> int:
        self._next_req_id += 1
        return self._next_req_id


def create_adapter(settings: Mapping[str, Any]) -> SimBrokerAdapter:
    return SimBrokerAdapter(settings)


def _build_instruments() -> dict[str, SimInstrument]:
    rows = [
        ("AAPL", "STK", "SMART", 0.01, 1.0, 210.0, 0.022, 0.18, 0.9, 80_000),
        ("MSFT", "STK", "SMART", 0.01, 1.0, 480.0, 0.020, 0.18, 0.9, 60_000),
        ("NVDA", "STK", "SMART", 0.01, 1.0, 155.0, 0.035, 0.22, 1.0, 140_000),
        ("AMZN", "STK", "SMART", 0.01, 1.0, 220.0, 0.026, 0.18, 0.9, 75_000),
        ("META", "STK", "SMART", 0.01, 1.0, 690.0, 0.027, 0.18, 0.9, 55_000),
        ("GOOGL", "STK", "SMART", 0.01, 1.0, 190.0, 0.023, 0.18, 0.9, 60_000),
        ("TSLA", "STK", "SMART", 0.01, 1.0, 330.0, 0.040, 0.24, 1.1, 150_000),
        ("AMD", "STK", "SMART", 0.01, 1.0, 165.0, 0.034, 0.22, 1.0, 90_000),
        ("JPM", "STK", "SMART", 0.01, 1.0, 290.0, 0.018, 0.16, 0.8, 40_000),
        ("SPY", "STK", "SMART", 0.01, 1.0, 620.0, 0.012, 0.12, 0.7, 300_000),
        ("ES", "FUT", "CME", 0.25, 50.0, 6200.0, 0.011, 0.08, 0.6, 12_000),
        ("MES", "FUT", "CME", 0.25, 5.0, 6200.0, 0.011, 0.08, 0.6, 9_000),
        ("NQ", "FUT", "CME", 0.25, 20.0, 22500.0, 0.016, 0.08, 0.7, 10_000),
        ("MNQ", "FUT", "CME", 0.25, 2.0, 22500.0, 0.016, 0.08, 0.7, 8_000),
        ("YM", "FUT", "CBOT", 1.0, 5.0, 45000.0, 0.010, 0.08, 0.6, 5_000),
        ("MYM", "FUT", "CBOT", 1.0, 0.5, 45000.0, 0.010, 0.08, 0.6, 3_000),
        ("RTY", "FUT", "CME", 0.1, 50.0, 2350.0, 0.015, 0.08, 0.7, 5_500),
        ("M2K", "FUT", "CME", 0.1, 5.0, 2350.0, 0.015, 0.08, 0.7, 3_500),
    ]
    result: dict[str, SimInstrument] = {}
    for symbol, sec_type, exchange, tick, point, base, vol, gap_prob, gap_sigma, volume in rows:
        result[symbol] = SimInstrument(
            symbol=symbol,
            asset_class="equity" if sec_type == "STK" else "future",
            sec_type=sec_type,
            exchange=exchange,
            currency="USD",
            tick_size=tick,
            point_value=point,
            base_price=base,
            daily_volatility=vol,
            gap_probability=gap_prob,
            gap_sigma_multiplier=gap_sigma,
            base_volume=volume,
        )
    return result


def _generate_session_bars(
    instrument: SimInstrument,
    session_date: Any,
    previous_close: float,
    rng: random.Random,
) -> list[HistoricalBar]:
    if instrument.asset_class == "future":
        start = datetime.combine(session_date - timedelta(days=1), dt_time(18, 0), NY)
        total_minutes = 23 * 60
    else:
        start = datetime.combine(session_date, dt_time(9, 30), NY)
        total_minutes = 390
    bars: list[HistoricalBar] = []
    gap = 0.0
    if rng.random() < instrument.gap_probability:
        gap = rng.gauss(0.0, instrument.daily_volatility * instrument.gap_sigma_multiplier)
    price = max(instrument.tick_size, previous_close * math.exp(gap))
    minute_sigma = instrument.daily_volatility / math.sqrt(total_minutes)
    for minute in range(total_minutes):
        timestamp = (start + timedelta(minutes=minute)).astimezone(timezone.utc)
        profile = _u_shape(minute, total_minutes)
        sigma = minute_sigma * (0.65 + 0.75 * profile)
        drift = -0.02 * math.log(max(price, instrument.tick_size) / instrument.base_price) / total_minutes
        open_price = price
        close_price = max(instrument.tick_size, open_price * math.exp(drift + rng.gauss(0.0, sigma)))
        wick = abs(close_price - open_price) + open_price * abs(rng.lognormvariate(-7.2, 0.55))
        upper_share = rng.random()
        high = max(open_price, close_price) + wick * upper_share
        low = min(open_price, close_price) - wick * (1.0 - upper_share)
        low = max(instrument.tick_size, low)
        volume_noise = rng.lognormvariate(-0.5, 0.55)
        gap_boost = 1.0 + min(2.0, abs(gap) * 25.0) if minute < 30 else 1.0
        volume = max(1.0, instrument.base_volume * (0.35 + 1.8 * profile) * volume_noise * gap_boost)
        rounded = HistoricalBar(
            time=timestamp,
            open=_round_tick(open_price, instrument.tick_size),
            high=_round_tick(max(high, open_price, close_price), instrument.tick_size),
            low=_round_tick(min(low, open_price, close_price), instrument.tick_size),
            close=_round_tick(close_price, instrument.tick_size),
            volume=float(round(volume)),
            wap=None,
            count=max(1, int(volume / 100)),
        )
        rounded.wap = (rounded.open + rounded.high + rounded.low + rounded.close) / 4.0
        bars.append(rounded)
        price = rounded.close
    return bars


def _u_shape(index: int, total: int) -> float:
    x = index / max(1, total - 1)
    return 0.25 + 0.75 * (abs(x - 0.5) * 2) ** 1.7


def _round_tick(value: float, tick: float) -> float:
    if tick <= 0:
        return float(value)
    return round(round(value / tick) * tick, 10)


def _bar_size_to_timeframe(bar_size: str) -> str:
    text = str(bar_size or "").strip().lower()
    mapping = {
        "1 min": "1m",
        "1m": "1m",
        "5 mins": "5m",
        "5 min": "5m",
        "5m": "5m",
        "15 mins": "15m",
        "15 min": "15m",
        "15m": "15m",
        "1 hour": "1h",
        "1h": "1h",
        "1 day": "1d",
        "1d": "1d",
    }
    return mapping.get(text, "1m")


def _parse_request_datetime(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        if " " in text:
            token, _, tz_name = text.partition(" ")
            if "-" in token:
                date_token, time_token = token.split("-", 1)
                for fmt in ("%Y%m%d %H:%M:%S", "%Y%m%d %H:%M"):
                    with suppress(ValueError):
                        parsed = datetime.strptime(f"{date_token} {time_token}", fmt)
                        zone = timezone.utc if tz_name.strip().upper() == "UTC" else ZoneInfo(tz_name.strip())
                        return parsed.replace(tzinfo=zone).astimezone(timezone.utc)
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _duration_delta(duration: str, timeframe: str) -> timedelta:
    text = str(duration or "").strip().upper()
    parts = text.split()
    if len(parts) >= 2:
        with suppress(Exception):
            amount = max(1, int(float(parts[0])))
            unit = parts[1]
            if unit.startswith("S"):
                return timedelta(seconds=amount)
            if unit.startswith("D"):
                return timedelta(days=amount)
            if unit.startswith("W"):
                return timedelta(weeks=amount)
            if unit.startswith("M"):
                return timedelta(days=amount * 30)
            if unit.startswith("Y"):
                return timedelta(days=amount * 365)
    return timedelta(minutes=_duration_limit(duration, timeframe))


def _duration_limit(duration: str, timeframe: str) -> int:
    text = str(duration or "").strip().upper()
    multiplier = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "1d": 390}.get(timeframe, 1)
    if text.endswith(" D"):
        with suppress(Exception):
            return max(1, int(text.split()[0]) * 390 // multiplier)
    if text.endswith(" W"):
        with suppress(Exception):
            return max(1, int(text.split()[0]) * 5 * 390 // multiplier)
    return max(1, 390 // multiplier)


def _stable_con_id(symbol: str) -> int:
    return 900000 + sum((idx + 1) * ord(char) for idx, char in enumerate(symbol.upper()))
