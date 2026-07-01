"""Broker adapter protocol definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Literal, Mapping, Protocol

from src.common.trade_update import TradeUpdate

from .dto import (
    AccountSummaryItem,
    BrokerStreamEnvelope,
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


@dataclass(slots=True)
class BrokerCapabilities:
    adapter_name: str
    environment: Literal["SIMULATED", "PAPER", "LIVE"]
    asset_classes: set[str] = field(default_factory=set)
    order_types: set[str] = field(default_factory=set)
    time_in_force: set[str] = field(default_factory=set)
    market_data_streams: set[str] = field(default_factory=set)
    account_features: set[str] = field(default_factory=set)
    supports_fractional: bool = False
    supports_shorting: bool = True
    supports_replace: bool = False
    supports_partial_fills: bool = True
    supports_scanner: bool = False
    supports_options: bool = False
    supports_futures: bool = True
    native: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class BrokerConnectionState:
    connected: bool
    adapter: str
    state: str | None = None
    connected_since: datetime | None = None
    reconnect_reason: str | None = None
    host: str | None = None
    port: int | None = None
    client_id: int | None = None


@dataclass(slots=True)
class BrokerAdapterManifest:
    adapter_id: str
    display_name: str
    version: str
    environment: Literal["SIMULATED", "PAPER", "LIVE"]
    entrypoint: str
    capabilities: BrokerCapabilities


class BrokerAdapter(Protocol):
    adapter_id: str

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def connect(self) -> None: ...
    async def disconnect(self, reason: str | None = None) -> None: ...
    async def reconnect(self, *, reason: str | None = None) -> None: ...
    async def ensure_connected(self) -> None: ...

    def manifest(self) -> BrokerAdapterManifest: ...
    def capabilities(self) -> BrokerCapabilities: ...
    def connection_state_snapshot(self) -> BrokerConnectionState: ...

    def set_trade_update_handler(
        self, handler: Callable[[TradeUpdate], Awaitable[None]] | None
    ) -> None: ...
    def set_position_update_handler(
        self, handler: Callable[[list[PositionItem]], Awaitable[None]] | None
    ) -> None: ...
    def set_account_update_handler(
        self, handler: Callable[[list[AccountSummaryItem]], Awaitable[None]] | None
    ) -> None: ...
    def add_connection_listener(
        self, listener: Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
    ) -> None: ...
    def remove_connection_listener(
        self, listener: Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
    ) -> None: ...
    def add_resub_task(self, coro_factory: Callable[[], Awaitable[None]]) -> None: ...

    async def get_account_summary(self, account: str | None = None) -> list[AccountSummaryItem]: ...
    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None] | None: ...
    async def get_positions(self) -> list[PositionItem]: ...

    async def place_stock_order(self, request: StockOrderRequest) -> OrderResult: ...
    async def place_future_order(self, request: FutureOrderRequest) -> OrderResult: ...
    async def place_option_order(self, request: OptionOrderRequest) -> OrderResult: ...
    async def cancel_order(self, order_id: int | str) -> None: ...
    async def request_open_orders(self) -> list[TradeUpdate]: ...
    async def request_executions(self, since: datetime | str | None = None) -> list[TradeUpdate]: ...
    async def request_completed_orders(self) -> list[TradeUpdate]: ...

    async def qualify_contract(self, contract: Mapping[str, Any]) -> dict[str, Any]: ...
    async def request_contract_details(self, contract: Mapping[str, Any]) -> list[dict[str, Any]]: ...
    async def request_option_parameters(
        self, *, symbol: str, con_id: int, sec_type: str = "STK", exchange: str = ""
    ) -> list[dict[str, Any]]: ...
    async def request_scanner_parameters(self) -> str: ...
    async def request_scanner_data(
        self,
        payload: Mapping[str, Any],
        *,
        tag_filters: Iterable[Mapping[str, Any]] | None = None,
        stream_seconds: float | None = None,
    ) -> list[dict[str, Any]]: ...

    async def request_market_snapshot(
        self,
        contract: Mapping[str, Any],
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]: ...
    async def request_option_snapshot(
        self, contract: Mapping[str, Any], *, snapshot_timeout: float | None = None
    ) -> dict[str, Any]: ...
    async def request_option_greeks(
        self, contract: Mapping[str, Any], *, snapshot_timeout: float | None = None
    ) -> dict[str, Any]: ...
    async def get_historical_data(
        self,
        contract: Mapping[str, Any],
        *,
        end_datetime: datetime | str | None = None,
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> list[HistoricalBar]: ...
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
    ) -> list[HistoricalTickBidAsk | HistoricalTickLast]: ...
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
    ) -> AsyncIterator[HistoricalBar]: ...
    async def stream_real_time_price(
        self, contract: Mapping[str, Any], *, snapshot: bool = False
    ) -> AsyncIterator[RealTimePrice]: ...
    async def stream_tick_by_tick_data(
        self,
        contract: Mapping[str, Any],
        *,
        tick_type: str = "BidAsk",
        number_of_ticks: int = 0,
        ignore_size: bool = False,
    ) -> AsyncIterator[TickByTickBidAsk | TickByTickLast | TickByTickMidPoint]: ...
    async def stream_market_depth(
        self, contract: Mapping[str, Any], *, depth: int | None = None
    ) -> AsyncIterator[DOMSnapshot]: ...
