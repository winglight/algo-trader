"""ProjectX provider read-only adapter.

This adapter observes provider state and market data.  Every order mutation
method is a stable fail-closed error and no local simulated order is created.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping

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
    BrokerConnectionError,
    BrokerContractError,
    BrokerOrderError,
    dom_not_supported,
    options_trading_not_supported,
)
from ati_shared_sdk.common.trade_update import TradeUpdate

from .client import MNQ_SYMBOL_ID, ProjectXGatewayClient, ProjectXSignalRConnection


ORDER_STATUS = {
    0: "Unknown",
    1: "Submitted",
    2: "Filled",
    3: "Cancelled",
    4: "Expired",
    5: "Rejected",
    6: "PendingSubmit",
}
READ_ONLY_CODE = "read_only_mode"


class ProjectXTopstepReadOnlyAdapter:
    adapter_id = "projectx_topstep"

    def __init__(
        self,
        settings: Mapping[str, Any],
        *,
        client: ProjectXGatewayClient | None = None,
        realtime_connections: list[Any] | None = None,
    ) -> None:
        self.execution_mode = "read_only"
        self._settings = dict(settings)
        self._client = client or ProjectXGatewayClient(
            settings,
            transport=settings.get("provider_transport"),
        )
        self._rtc_base_url = str(
            settings.get("rtc_base_url") or "https://rtc.topstepx.com"
        ).strip().rstrip("/")
        self._connected = False
        self._connected_since: datetime | None = None
        self._reconnect_reason: str | None = None
        self._trade_handler: Callable[[TradeUpdate], Awaitable[None]] | None = None
        self._position_handler: Callable[[list[PositionItem]], Awaitable[None]] | None = None
        self._account_handler: Callable[[list[AccountSummaryItem]], Awaitable[None]] | None = None
        self._connection_listeners: list[
            Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
        ] = []
        self._resub_tasks: list[Callable[[], Awaitable[None]]] = []
        self._account: dict[str, Any] = {}
        self._contract: dict[str, Any] = {}
        self._positions: list[dict[str, Any]] = []
        self._orders: list[dict[str, Any]] = []
        self._trades: list[dict[str, Any]] = []
        self._quote: dict[str, Any] | None = None
        self._quote_queues: set[asyncio.Queue[RealTimePrice]] = set()
        self._bar_queues: dict[int, set[asyncio.Queue[HistoricalBar]]] = {}
        self._current_bars: dict[int, HistoricalBar] = {}
        self._last_completed_bars: dict[int, datetime] = {}
        self._bar_backfill_locks: dict[int, asyncio.Lock] = {}
        self._reconcile_lock = asyncio.Lock()
        self._reconcile_sequence = 0
        self._last_reconciled_at: datetime | None = None
        self._reconciliation_history: list[dict[str, Any]] = []
        self._realtime_connections = realtime_connections
        self._token_refresh_task: asyncio.Task[None] | None = None
        self._reconciliation_task: asyncio.Task[None] | None = None
        self._reconcile_interval_seconds = float(settings.get("reconcile_interval_seconds") or 60)
        self._full_reconcile_interval_seconds = float(
            settings.get("full_reconcile_interval_seconds") or 900
        )
        self._stream_states = {"user": False, "market": False}

    async def start(self) -> None:
        await self.connect()

    async def close(self) -> None:
        if self._reconciliation_task is not None:
            self._reconciliation_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reconciliation_task
            self._reconciliation_task = None
        if self._token_refresh_task is not None:
            self._token_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._token_refresh_task
            self._token_refresh_task = None
        for connection in self._realtime_connections or []:
            await connection.close()
        await self._client.close()
        self._connected = False
        self._notify_connection("disconnected", reconnect_reason="shutdown")

    async def connect(self) -> None:
        await self._client.authenticate()
        await self._client.select_account()
        await self._client.resolve_mnq_contract()
        await self._reconcile(reason="startup")
        if self._realtime_connections is None:
            account_id = int(self._client.selected_account["id"])
            contract_id = str(self._client.selected_contract["id"])
            self._realtime_connections = [
                ProjectXSignalRConnection(
                    hub_url=f"{self._rtc_base_url}/hubs/user",
                    token_factory=lambda: self._client.token,
                    subscriptions=lambda: [
                        ("SubscribeAccounts", []),
                        ("SubscribeOrders", [account_id]),
                        ("SubscribePositions", [account_id]),
                        ("SubscribeTrades", [account_id]),
                    ],
                    event_handler=self._handle_realtime_event,
                    reconnect_handler=lambda: self._reconcile(reason="user_stream_reconnect"),
                    state_handler=lambda state: self._handle_stream_state("user", state),
                ),
                ProjectXSignalRConnection(
                    hub_url=f"{self._rtc_base_url}/hubs/market",
                    token_factory=lambda: self._client.token,
                    subscriptions=lambda: [
                        ("SubscribeContractQuotes", [contract_id]),
                        ("SubscribeContractTrades", [contract_id]),
                    ],
                    event_handler=self._handle_realtime_event,
                    reconnect_handler=self._on_market_reconnect,
                    state_handler=lambda state: self._handle_stream_state("market", state),
                ),
            ]
        started: list[Any] = []
        try:
            for connection in self._realtime_connections:
                await connection.start()
                started.append(connection)
        except Exception:
            for connection in started:
                await connection.close()
            raise
        self._connected = True
        self._connected_since = datetime.now(UTC)
        self._reconnect_reason = None
        self._notify_connection("connected")
        self._token_refresh_task = asyncio.create_task(
            self._token_refresh_loop(), name="projectx-token-refresh"
        )
        self._reconciliation_task = asyncio.create_task(
            self._reconciliation_loop(), name="projectx-periodic-reconciliation"
        )

    async def disconnect(self, reason: str | None = None) -> None:
        for connection in self._realtime_connections or []:
            await connection.close()
        self._connected = False
        self._reconnect_reason = reason
        self._notify_connection("disconnected", reconnect_reason=reason)

    async def reconnect(self, *, reason: str | None = None) -> None:
        await self.disconnect(reason=reason)
        await self._client.authenticate(force=True)
        await self._reconcile(reason=reason or "manual_reconnect")
        for connection in self._realtime_connections or []:
            await connection.start()
        self._connected = True
        self._connected_since = datetime.now(UTC)
        self._notify_connection("connected", reconnect_reason=reason)
        for factory in list(self._resub_tasks):
            await factory()

    async def ensure_connected(self) -> None:
        if not self._connected:
            raise BrokerConnectionError("ProjectX read-only adapter is disconnected")

    def manifest(self) -> BrokerAdapterManifest:
        return BrokerAdapterManifest(
            adapter_id=self.adapter_id,
            display_name="TopstepX / ProjectX Adapter",
            adapter_version="0.2.0",
            protocol_version="1.0",
            environment="PAPER" if not self._client.live else "LIVE",
            entrypoint="src.broker_adapters.projectx_topstep:create_adapter",
            capabilities=self.capabilities(),
        )

    def capabilities(self) -> BrokerCapabilities:
        environment = "PAPER" if not self._client.live else "LIVE"
        return BrokerCapabilities(
            default_time_in_force="DAY",
            adapter_name=self.adapter_id,
            environment=environment,
            asset_classes={"FUT"},
            order_types=set(),
            time_in_force=set(),
            market_data_streams={"historical_bars", "realtime_price", "tick_by_tick"},
            account_features={"summary", "positions", "pnl", "position_updates"},
            supports_fractional=False,
            supports_shorting=False,
            supports_replace=False,
            supports_partial_fills=False,
            supports_screener=False,
            supports_options=False,
            supports_futures=True,
            default_asset_class="FUT",
            symbol_examples={"FUT": ["MNQ", "MES", "M2K"]},
            native={
                "symbols": ["MNQ"],
                "executionMode": "read_only",
                "providerOrderApiEnabled": False,
                "providerAccountApiEnabled": True,
                "reconciliationSequence": self._reconcile_sequence,
            },
        )

    def connection_state_snapshot(self) -> BrokerConnectionState:
        return BrokerConnectionState(
            connected=self._connected,
            adapter=self.adapter_id,
            state="connected" if self._connected else "disconnected",
            connected_since=self._connected_since,
            reconnect_reason=self._reconnect_reason,
        )

    def set_trade_update_handler(
        self, handler: Callable[[TradeUpdate], Awaitable[None]] | None
    ) -> None:
        self._trade_handler = handler

    def set_position_update_handler(
        self, handler: Callable[[list[PositionItem]], Awaitable[None]] | None
    ) -> None:
        self._position_handler = handler

    def set_account_update_handler(
        self, handler: Callable[[list[AccountSummaryItem]], Awaitable[None]] | None
    ) -> None:
        self._account_handler = handler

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
        return self._account_summary_items()

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None]:
        await self.ensure_connected()
        realized = sum(
            float(item.get("profitAndLoss") or 0.0) - float(item.get("fees") or 0.0)
            for item in self._trades
            if item.get("voided") is not True
        )
        return {"RealizedPnL": realized, "UnrealizedPnL": None}

    async def get_positions(self) -> list[PositionItem]:
        await self.ensure_connected()
        return [self._position_item(item) for item in self._positions]

    async def place_stock_order(self, request: StockOrderRequest) -> OrderResult:
        raise self._read_only_error("place_stock_order")

    async def place_future_order(self, request: FutureOrderRequest) -> OrderResult:
        raise self._read_only_error("place_future_order")

    async def place_option_order(self, request: OptionOrderRequest) -> OrderResult:
        raise self._read_only_error("place_option_order")

    async def cancel_order(self, order_id: int | str) -> None:
        raise self._read_only_error("cancel_order")

    async def request_open_orders(self) -> list[TradeUpdate]:
        await self.ensure_connected()
        return [self._order_update(item, source="provider_snapshot") for item in self._orders]

    async def request_executions(self, since: datetime | str | None = None) -> list[TradeUpdate]:
        await self.ensure_connected()
        start = _parse_datetime(since) if since is not None else datetime.now(UTC) - timedelta(hours=72)
        trades = await self._client.trades(start=start)
        self._trades = trades
        return [self._trade_update(item, source="provider_snapshot") for item in trades]

    async def request_completed_orders(self) -> list[TradeUpdate]:
        await self.ensure_connected()
        orders = await self._client.orders(start=datetime.now(UTC) - timedelta(hours=72))
        return [
            self._order_update(item, source="provider_snapshot")
            for item in orders
            if int(item.get("status") or 0) in {2, 3, 4, 5}
        ]

    async def qualify_contract(self, contract: Mapping[str, Any]) -> dict[str, Any]:
        self._assert_mnq_contract(contract)
        return self._contract_payload()

    async def request_contract_details(self, contract: Mapping[str, Any]) -> list[dict[str, Any]]:
        qualified = await self.qualify_contract(contract)
        return [{"contract": qualified, "marketName": "MNQ", "minTick": 0.25}]

    async def request_option_parameters(
        self, *, symbol: str, con_id: int, sec_type: str = "STK", exchange: str = ""
    ) -> list[dict[str, Any]]:
        raise options_trading_not_supported()

    async def request_scanner_parameters(self) -> str:
        raise BrokerCapabilityError("Scanner is not supported", code="scanner_not_supported")

    async def request_scanner_data(
        self,
        payload: Mapping[str, Any],
        *,
        tag_filters: Iterable[Mapping[str, Any]] | None = None,
        stream_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        raise BrokerCapabilityError("Scanner is not supported", code="scanner_not_supported")

    async def request_market_snapshot(
        self,
        contract: Mapping[str, Any],
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]:
        self._assert_mnq_contract(contract)
        await self.ensure_connected()
        if self._quote is None:
            queue: asyncio.Queue[RealTimePrice] = asyncio.Queue(maxsize=1)
            self._quote_queues.add(queue)
            try:
                await asyncio.wait_for(queue.get(), timeout=snapshot_timeout or 5.0)
            except asyncio.TimeoutError as exc:
                raise BrokerConnectionError("ProjectX provider quote is unavailable") from exc
            finally:
                self._quote_queues.discard(queue)
        assert self._quote is not None
        price = self._price_from_quote(self._quote)
        return {
            "contract": self._contract_payload(),
            "symbol": "MNQ",
            "bid": price.bid,
            "ask": price.ask,
            "last": price.last,
            "close": price.close,
            "timestamp": price.timestamp.isoformat(),
            "source": "projectx.market_hub",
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
        self._assert_mnq_contract(contract)
        end = _parse_datetime(end_datetime) if end_datetime is not None else datetime.now(UTC)
        unit, unit_number = _bar_unit(bar_size)
        start = end - _duration_delta(duration)
        rows = await self._client.bars(
            start=start,
            end=end,
            unit=unit,
            unit_number=unit_number,
            limit=20_000,
        )
        bars = [
            HistoricalBar(
                time=_parse_datetime(item.get("t")),
                open=float(item.get("o")),
                high=float(item.get("h")),
                low=float(item.get("l")),
                close=float(item.get("c")),
                volume=float(item.get("v") or 0.0),
                wap=None,
                count=None,
            )
            for item in rows
        ]
        bars.sort(key=lambda item: item.time)
        return bars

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
        raise BrokerCapabilityError(
            "ProjectX historical ticks are not available through the Gateway API",
            code="historical_ticks_not_supported",
        )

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
        history = await self.get_historical_data(
            contract,
            end_datetime=end_datetime,
            duration=duration,
            bar_size=bar_size,
            what_to_show=what_to_show,
            use_rth=use_rth,
        )

        async def iterator() -> AsyncIterator[HistoricalBar]:
            interval = _bar_interval_seconds(bar_size)
            queue: asyncio.Queue[HistoricalBar] = asyncio.Queue(maxsize=64)
            self._bar_queues.setdefault(interval, set()).add(queue)
            if history:
                self._last_completed_bars[interval] = history[-1].time
            try:
                if emit_history:
                    for bar in history:
                        yield bar
                elif history:
                    yield history[-1]
                if keep_up_to_date:
                    while True:
                        yield await queue.get()
            finally:
                self._bar_queues.get(interval, set()).discard(queue)

        return iterator()

    async def stream_real_time_price(
        self, contract: Mapping[str, Any], *, snapshot: bool = False
    ) -> AsyncIterator[RealTimePrice]:
        self._assert_mnq_contract(contract)
        queue: asyncio.Queue[RealTimePrice] = asyncio.Queue(maxsize=32)
        self._quote_queues.add(queue)

        async def iterator() -> AsyncIterator[RealTimePrice]:
            try:
                if self._quote is not None:
                    yield self._price_from_quote(self._quote)
                    if snapshot:
                        return
                while True:
                    yield await queue.get()
                    if snapshot:
                        return
            finally:
                self._quote_queues.discard(queue)

        return iterator()

    async def stream_tick_by_tick_data(
        self,
        contract: Mapping[str, Any],
        *,
        tick_type: str = "BidAsk",
        number_of_ticks: int = 0,
        ignore_size: bool = False,
    ) -> AsyncIterator[TickByTickBidAsk | TickByTickLast | TickByTickMidPoint]:
        source = await self.stream_real_time_price(contract)

        async def iterator() -> AsyncIterator[TickByTickBidAsk | TickByTickLast | TickByTickMidPoint]:
            async for price in source:
                if tick_type.lower() == "last":
                    yield TickByTickLast(
                        time=price.timestamp,
                        price=float(price.last or 0.0),
                        size=float(price.last_size or 0.0),
                    )
                elif tick_type.lower() == "midpoint":
                    yield TickByTickMidPoint(
                        time=price.timestamp,
                        mid_price=(float(price.bid or 0.0) + float(price.ask or 0.0)) / 2,
                    )
                else:
                    yield TickByTickBidAsk(
                        time=price.timestamp,
                        bid_price=float(price.bid or 0.0),
                        ask_price=float(price.ask or 0.0),
                        bid_size=float(price.bid_size or 0.0),
                        ask_size=float(price.ask_size or 0.0),
                    )

        return iterator()

    async def stream_market_depth(
        self, contract: Mapping[str, Any], *, depth: int | None = None
    ) -> AsyncIterator[DOMSnapshot]:
        raise dom_not_supported()

    def read_only_report(self) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "adapterId": self.adapter_id,
            "executionMode": "read_only",
            "account": dict(self._account),
            "activeContract": dict(self._contract),
            "openOrders": list(self._orders),
            "positions": list(self._positions),
            "recentTrades": list(self._trades),
            "reconciliationSequence": self._reconcile_sequence,
            "lastReconciledAt": self._last_reconciled_at.isoformat()
            if self._last_reconciled_at
            else None,
            "reconciliationHistory": list(self._reconciliation_history),
            "reconciliationHealthy": not any(
                item.get("unexplainedDifferenceCount", 0)
                for item in self._reconciliation_history[-1:]
            ),
            "providerCallCounts": dict(self._client.call_counts),
            "localSimulatedOrderCount": 0,
        }

    async def _reconcile(self, *, reason: str) -> None:
        async with self._reconcile_lock:
            before = self._reconciliation_fingerprint()
            self._account = self._client.selected_account
            self._contract = self._client.selected_contract
            self._positions = await self._client.open_positions()
            self._orders = await self._client.open_orders()
            self._trades = await self._client.trades(start=datetime.now(UTC) - timedelta(hours=72))
            self._reconcile_sequence += 1
            self._last_reconciled_at = datetime.now(UTC)
            after = self._reconciliation_fingerprint()
            repaired_fields = [key for key in after if before[key] != after[key]]
            differences = [] if reason == "startup" else [
                {
                    "field": key,
                    "classification": "stream_snapshot_divergence",
                    "action": "replaced_with_provider_snapshot",
                }
                for key in repaired_fields
            ]
            self._reconciliation_history.append(
                {
                    "sequence": self._reconcile_sequence,
                    "reason": reason,
                    "timestamp": self._last_reconciled_at.isoformat(),
                    "repairedFields": repaired_fields,
                    "differenceCount": len(differences),
                    "differences": differences,
                    "unexplainedDifferenceCount": len(differences),
                    "authoritativeSource": "projectx_rest_snapshot",
                }
            )
            self._reconciliation_history = self._reconciliation_history[-100:]
        if self._account_handler is not None:
            await self._account_handler(self._account_summary_items())
        if self._position_handler is not None:
            await self._position_handler([self._position_item(item) for item in self._positions])
        if self._trade_handler is not None:
            for item in self._orders:
                await self._trade_handler(self._order_update(item, source=f"reconcile.{reason}"))

    async def _handle_realtime_event(self, target: str, arguments: list[Any]) -> None:
        payload = next((item for item in reversed(arguments) if isinstance(item, Mapping)), None)
        if payload is None:
            raise BrokerContractError(f"ProjectX realtime event {target} has no object payload")
        item = dict(payload)
        if target == "GatewayUserAccount":
            if int(item.get("id") or -1) != int(self._account.get("id") or -2):
                return
            self._account = item
            if self._account_handler is not None:
                await self._account_handler(self._account_summary_items())
        elif target == "GatewayUserPosition":
            if int(item.get("accountId") or -1) != int(self._account.get("id") or -2):
                return
            self._upsert_or_remove(self._positions, item, remove=float(item.get("size") or 0) == 0)
            if self._position_handler is not None:
                await self._position_handler([self._position_item(row) for row in self._positions])
        elif target == "GatewayUserOrder":
            if int(item.get("accountId") or -1) != int(self._account.get("id") or -2):
                return
            self._upsert_or_remove(
                self._orders,
                item,
                remove=int(item.get("status") or 0) not in {1, 6},
            )
            if self._trade_handler is not None:
                await self._trade_handler(self._order_update(item, source="user_hub"))
        elif target == "GatewayUserTrade":
            if int(item.get("accountId") or -1) != int(self._account.get("id") or -2):
                return
            self._upsert_or_remove(self._trades, item, remove=item.get("voided") is True)
            if self._trade_handler is not None:
                await self._trade_handler(self._trade_update(item, source="user_hub"))
        elif target == "GatewayQuote":
            if str(item.get("symbol") or "") != MNQ_SYMBOL_ID:
                return
            self._quote = item
            price = self._price_from_quote(item)
            for queue in list(self._quote_queues):
                if queue.full():
                    with suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                queue.put_nowait(price)
            self._update_bars(price.timestamp, price.last, price.volume)
        elif target in {"GatewayTrade", "GatewayContractTrade"}:
            if str(item.get("symbol") or item.get("contractId") or "") not in {
                MNQ_SYMBOL_ID,
                str(self._contract.get("id") or ""),
            }:
                return
            self._update_bars(
                _parse_datetime(item.get("timestamp") or item.get("creationTimestamp")),
                _optional_float(item.get("price")),
                _optional_float(item.get("size")),
            )

    async def _token_refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            await self._client.authenticate()

    async def _reconciliation_loop(self) -> None:
        elapsed = 0.0
        while True:
            await asyncio.sleep(self._reconcile_interval_seconds)
            elapsed += self._reconcile_interval_seconds
            full = elapsed >= self._full_reconcile_interval_seconds
            try:
                if full:
                    await self._client.select_account()
                    await self._client.resolve_mnq_contract()
                    elapsed = 0.0
                await self._reconcile(reason="periodic_full" if full else "periodic")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                now = datetime.now(UTC)
                self._reconciliation_history.append(
                    {
                        "sequence": self._reconcile_sequence,
                        "reason": "periodic_full" if full else "periodic",
                        "timestamp": now.isoformat(),
                        "repairedFields": [],
                        "differenceCount": 1,
                        "differences": [{
                            "field": "providerSnapshot",
                            "classification": "reconciliation_failed",
                            "action": "fail_closed_and_retry",
                            "errorType": type(exc).__name__,
                        }],
                        "unexplainedDifferenceCount": 1,
                        "authoritativeSource": "unavailable",
                    }
                )
                self._reconciliation_history = self._reconciliation_history[-100:]
                await self._on_reconciliation_failure(exc)

    async def _on_reconciliation_failure(self, exc: Exception) -> None:
        self._reconnect_reason = f"reconciliation_failed:{type(exc).__name__}"

    async def _on_market_reconnect(self) -> None:
        await self._reconcile(reason="market_stream_reconnect")
        for interval in list(self._bar_queues):
            await self._backfill_bar_gap(interval)

    def _reconciliation_fingerprint(self) -> dict[str, str]:
        def stable(value: Any) -> str:
            return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)

        return {
            "account": stable(self._account),
            "contract": stable(self._contract),
            "positions": stable(sorted(self._positions, key=lambda item: str(item.get("id")))),
            "openOrders": stable(sorted(self._orders, key=lambda item: str(item.get("id")))),
            "trades": stable(sorted(self._trades, key=lambda item: str(item.get("id")))),
        }

    def _update_bars(
        self, timestamp: datetime, price: float | None, volume: float | None
    ) -> None:
        if price is None:
            return
        for interval in list(self._bar_queues):
            start = _bucket_start(timestamp, interval)
            current = self._current_bars.get(interval)
            if current is not None and start > current.time:
                self._publish_completed_bar(interval, current)
                current = None
            if current is None:
                current = HistoricalBar(
                    time=start,
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=float(volume or 0.0),
                    wap=None,
                    count=1,
                )
                self._current_bars[interval] = current
            else:
                current.high = max(current.high, price)
                current.low = min(current.low, price)
                current.close = price
                current.volume += float(volume or 0.0)
                current.count = int(current.count or 0) + 1

    def _publish_completed_bar(self, interval: int, bar: HistoricalBar) -> None:
        self._last_completed_bars[interval] = bar.time
        for queue in list(self._bar_queues.get(interval, set())):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(bar)

    async def _backfill_bar_gap(self, interval: int) -> None:
        last = self._last_completed_bars.get(interval)
        if last is None:
            return
        lock = self._bar_backfill_locks.setdefault(interval, asyncio.Lock())
        async with lock:
            end = datetime.now(UTC)
            rows = await self._client.bars(
                start=last + timedelta(seconds=interval),
                end=end,
                unit=_interval_unit(interval)[0],
                unit_number=_interval_unit(interval)[1],
                limit=20_000,
            )
            for item in rows:
                bar = _history_bar(item)
                if bar.time > last and bar.time + timedelta(seconds=interval) <= end:
                    self._publish_completed_bar(interval, bar)
                    last = bar.time

    async def _handle_stream_state(self, stream: str, state: str) -> None:
        self._stream_states[stream] = state == "connected"
        streams_ready = all(self._stream_states.values())
        if not streams_ready and self._connected:
            self._connected = False
            self._reconnect_reason = f"{stream}_stream_disconnected"
            self._notify_connection("disconnected", reconnect_reason=self._reconnect_reason)
        elif streams_ready and not self._connected:
            self._connected = True
            self._connected_since = datetime.now(UTC)
            self._reconnect_reason = None
            self._notify_connection("connected")

    def _account_summary_items(self) -> list[AccountSummaryItem]:
        account_id = str(self._account.get("id") or "")
        currency = "USD"
        return [
            AccountSummaryItem(account_id, "Currency", currency, currency),
            AccountSummaryItem(account_id, "NetLiquidation", str(self._account.get("balance") or 0), currency),
            AccountSummaryItem(account_id, "CanTrade", str(bool(self._account.get("canTrade"))).lower(), ""),
            AccountSummaryItem(account_id, "Simulated", str(bool(self._account.get("simulated"))).lower(), ""),
        ]

    def _position_item(self, item: Mapping[str, Any]) -> PositionItem:
        contract_id = str(item.get("contractId") or "")
        known_mnq = contract_id == str(self._contract.get("id") or "")
        position_type = int(item.get("type") or 0)
        if position_type not in {1, 2}:
            raise BrokerContractError(f"Unknown ProjectX position type: {position_type}")
        direction = 1.0 if position_type == 1 else -1.0
        return PositionItem(
            account=str(item.get("accountId") or ""),
            contract_id=None,
            symbol="MNQ" if known_mnq else None,
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            position=direction * float(item.get("size") or 0.0),
            avg_cost=float(item.get("averagePrice") or 0.0),
            local_symbol=str(self._contract.get("name") or "") if known_mnq else contract_id,
            trading_class="MNQ" if known_mnq else None,
        )

    def _order_update(self, item: Mapping[str, Any], *, source: str) -> TradeUpdate:
        size = float(item.get("size") or 0.0)
        filled = float(item.get("fillVolume") or 0.0)
        return TradeUpdate(
            adapter_id=self.adapter_id,
            adapter_order_id=str(item.get("id") or "") or None,
            status=ORDER_STATUS.get(int(item.get("status") or 0), "Unknown"),
            filled=filled,
            remaining=max(0.0, size - filled),
            avg_fill_price=_optional_float(item.get("filledPrice")),
            event_time=_parse_datetime(item.get("updateTimestamp") or item.get("creationTimestamp")),
            client_order_id=str(item.get("customTag") or "") or None,
            adapter_metadata={
                "schemaVersion": 1,
                "native": {"executionMode": "read_only", "contractId": str(item.get("contractId") or "")},
            },
            message={"source": source, "provider": "projectx", "order": dict(item)},
        )

    def _trade_update(self, item: Mapping[str, Any], *, source: str) -> TradeUpdate:
        return TradeUpdate(
            adapter_id=self.adapter_id,
            adapter_order_id=str(item.get("orderId") or "") or None,
            adapter_execution_id=str(item.get("id") or "") or None,
            status="Filled",
            filled=float(item.get("size") or 0.0),
            remaining=0.0,
            avg_fill_price=float(item.get("price") or 0.0),
            last_fill_price=float(item.get("price") or 0.0),
            last_fill_quantity=float(item.get("size") or 0.0),
            commission=float(item.get("fees") or 0.0),
            realized_pnl=_optional_float(item.get("profitAndLoss")),
            event_time=_parse_datetime(item.get("creationTimestamp")),
            adapter_metadata={
                "schemaVersion": 1,
                "native": {"executionMode": "read_only", "contractId": str(item.get("contractId") or "")},
            },
            message={"source": source, "provider": "projectx", "trade": dict(item)},
        )

    def _contract_payload(self) -> dict[str, Any]:
        return {
            "conId": None,
            "adapterContractId": str(self._contract.get("id") or ""),
            "symbol": "MNQ",
            "secType": "FUT",
            "exchange": "CME",
            "currency": "USD",
            "localSymbol": str(self._contract.get("name") or ""),
            "tradingClass": "MNQ",
            "minTick": float(self._contract.get("tickSize") or 0.25),
            "tickValue": float(self._contract.get("tickValue") or 0.5),
            "activeContract": self._contract.get("activeContract") is True,
        }

    def _assert_mnq_contract(self, contract: Mapping[str, Any]) -> None:
        symbol = str(contract.get("symbol") or contract.get("localSymbol") or "").upper()
        adapter_contract_id = str(contract.get("adapterContractId") or "")
        if symbol not in {"MNQ", str(self._contract.get("name") or "").upper()}:
            raise BrokerCapabilityError(
                "ProjectX Topstep profile permits MNQ only",
                code="unsupported_instrument",
            )
        if adapter_contract_id and adapter_contract_id != str(self._contract.get("id") or ""):
            raise BrokerContractError("ProjectX contract is not the confirmed active MNQ contract")

    def _price_from_quote(self, item: Mapping[str, Any]) -> RealTimePrice:
        return RealTimePrice(
            symbol="MNQ",
            bid=_optional_float(item.get("bestBid")),
            ask=_optional_float(item.get("bestAsk")),
            last=_optional_float(item.get("lastPrice")),
            last_size=None,
            close=None,
            timestamp=_parse_datetime(item.get("timestamp") or item.get("lastUpdated")),
            open=_optional_float(item.get("open")),
            high=_optional_float(item.get("high")),
            low=_optional_float(item.get("low")),
            volume=_optional_float(item.get("volume")),
        )

    @staticmethod
    def _upsert_or_remove(rows: list[dict[str, Any]], item: dict[str, Any], *, remove: bool) -> None:
        identity = str(item.get("id") or "")
        rows[:] = [row for row in rows if str(row.get("id") or "") != identity]
        if not remove:
            rows.append(item)

    @staticmethod
    def _read_only_error(operation: str) -> BrokerOrderError:
        return BrokerOrderError(
            "ProjectX read-only mode rejects all order mutations",
            code=READ_ONLY_CODE,
            details={"operation": operation, "executionMode": "read_only"},
        )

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


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif value is None or str(value).strip() == "":
        parsed = datetime.now(UTC)
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _bar_unit(value: str) -> tuple[int, int]:
    text = str(value).strip().lower()
    mapping = {
        "1 min": (2, 1),
        "5 mins": (2, 5),
        "15 mins": (2, 15),
        "1 hour": (3, 1),
        "1 day": (4, 1),
    }
    if text in mapping:
        return mapping[text]
    if text.endswith("m") and text[:-1].isdigit():
        return 2, int(text[:-1])
    if text.endswith("h") and text[:-1].isdigit():
        return 3, int(text[:-1])
    if text.endswith("d") and text[:-1].isdigit():
        return 4, int(text[:-1])
    raise BrokerContractError(f"Unsupported ProjectX bar size: {value}")


def _duration_delta(value: str) -> timedelta:
    parts = str(value).strip().upper().split()
    if len(parts) != 2:
        raise BrokerContractError(f"Unsupported ProjectX duration: {value}")
    amount = int(parts[0])
    units = {"S": "seconds", "D": "days", "W": "weeks"}
    if parts[1] not in units:
        raise BrokerContractError(f"Unsupported ProjectX duration: {value}")
    return timedelta(**{units[parts[1]]: amount})


def _bar_interval_seconds(value: str) -> int:
    unit, amount = _bar_unit(value)
    multipliers = {2: 60, 3: 3600, 4: 86400}
    return multipliers[unit] * amount


def _interval_unit(seconds: int) -> tuple[int, int]:
    if seconds % 86400 == 0:
        return 4, seconds // 86400
    if seconds % 3600 == 0:
        return 3, seconds // 3600
    if seconds % 60 == 0:
        return 2, seconds // 60
    raise BrokerContractError(f"Unsupported ProjectX interval: {seconds} seconds")


def _bucket_start(timestamp: datetime, interval: int) -> datetime:
    epoch = int(timestamp.astimezone(UTC).timestamp())
    return datetime.fromtimestamp(epoch - epoch % interval, tz=UTC)


def _history_bar(item: Mapping[str, Any]) -> HistoricalBar:
    return HistoricalBar(
        time=_parse_datetime(item.get("t")),
        open=float(item.get("o")),
        high=float(item.get("h")),
        low=float(item.get("l")),
        close=float(item.get("c")),
        volume=float(item.get("v") or 0.0),
        wap=None,
        count=None,
    )
