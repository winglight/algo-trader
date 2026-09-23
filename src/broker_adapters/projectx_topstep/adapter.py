"""TopstepX / ProjectX local execution adapter.

Orders, fills, positions and account state always remain local in ``dry_run``.
Market data can either be deterministic local data or the provider read-only
feed; the latter authenticates and reads contracts/history/market streams but
never selects an account or constructs a provider mutation path.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.broker.adapter import (
    BrokerAdapterManifest,
    BrokerCapabilities,
)
from ati_shared_sdk.common.broker.dto import (
    AccountSummaryItem,
    HistoricalBar,
    RealTimePrice,
    StockOrderRequest,
)
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerOrderError
from ati_shared_sdk.common.execution_templates import (
    FeeFill,
    RISK_TOPSTEP_50K,
    TOPSTEP_PRODUCT_MULTIPLIERS,
    TOPSTEP_SUPPORTED_FUTURE_ROOTS,
    calculate_fill_fees,
    resolve_fee_profile,
)
from ati_shared_sdk.common.prop_evaluation import AccountRuleState, evaluate_account_path
from ati_shared_sdk.common.trade_update import TradeUpdate

from src.broker_adapters.sim.adapter import (
    SimBrokerAdapter,
    SimOrder,
    SimPosition,
)
from .client import MNQ_SYMBOL_ID, ProjectXGatewayClient, ProjectXSignalRConnection
from .read_only import _bar_unit, _duration_delta, _parse_datetime


DRY_RUN = "dry_run"
READ_ONLY = "read_only"
PROVIDER_API = "provider_api"
SUPPORTED_EXECUTION_MODES = {DRY_RUN, READ_ONLY, PROVIDER_API}
DEFAULT_FEE_PROFILE_ID = "fee_profile.topstepx_index_futures.2026_08_02"
LEGACY_FEE_PROFILE_ID = "fee_profile.topstepx.2026_07_20"
STATE_SCHEMA_VERSION = 1
CHICAGO = ZoneInfo("America/Chicago")
NO_ENTRY_START = time(15, 5)
FORCE_FLATTEN_START = time(15, 8)
SESSION_REOPEN = time(17, 0)
LIQUIDATION_BUFFER = 150.0


class ProjectXTopstepAdapter(SimBrokerAdapter):
    """Local Topstep-compatible execution adapter.

    The current implementation intentionally enables only ``dry_run``.  It
    rejects the two provider-backed modes instead of silently falling back to
    simulated execution.
    """

    adapter_id = "projectx_topstep"

    def __init__(self, settings: Mapping[str, Any] | None = None) -> None:
        settings = dict(settings or {})
        self._projectx_settings = settings
        self.execution_mode = str(settings.get("execution_mode") or DRY_RUN).strip().lower()
        if self.execution_mode not in SUPPORTED_EXECUTION_MODES:
            raise ValueError("execution_mode must be dry_run, read_only, or provider_api")
        if self.execution_mode != DRY_RUN:
            raise BrokerCapabilityError(
                f"ProjectX {self.execution_mode} mode is not installed",
                code="projectx_execution_mode_not_implemented",
                details={"executionMode": self.execution_mode},
            )
        fee_profile_id = str(settings.get("fee_profile_id") or DEFAULT_FEE_PROFILE_ID)
        if fee_profile_id != DEFAULT_FEE_PROFILE_ID:
            raise ValueError(f"dry-run requires fee profile {DEFAULT_FEE_PROFILE_ID}")
        allowed_roots = tuple(
            str(item).strip().upper()
            for item in settings.get("allowed_roots", TOPSTEP_SUPPORTED_FUTURE_ROOTS)
        )
        unsupported_roots = sorted(set(allowed_roots) - set(TOPSTEP_SUPPORTED_FUTURE_ROOTS))
        if not allowed_roots or unsupported_roots:
            raise ValueError(
                f"Topstep 50K dry-run unsupported roots: {unsupported_roots or ['<empty>']}"
            )
        self._allowed_roots = tuple(dict.fromkeys(allowed_roots))
        self._market_data_mode = str(settings.get("market_data_mode") or "local").strip().lower()
        if self._market_data_mode not in {"local", "provider_read_only"}:
            raise ValueError("market_data_mode must be local or provider_read_only")
        if self._market_data_mode == "provider_read_only" and self._allowed_roots != ("MNQ",):
            raise ValueError("provider-backed dry-run currently permits MNQ only")

        self._fee_profile = resolve_fee_profile(fee_profile_id)
        self._fee_profile_id = fee_profile_id
        self._state_path = Path(
            str(settings.get("state_path") or "logs/projectx_topstep/dry_run_state.json")
        ).expanduser()
        self._provider_transport = settings.get("provider_transport")
        self._provider_call_count = 0
        self._provider_client: ProjectXGatewayClient | None = None
        self._provider_connections: list[Any] = []
        self._provider_quote: RealTimePrice | None = None
        self._provider_quote_queues: set[asyncio.Queue[RealTimePrice]] = set()
        self._provider_bar_queues: dict[int, set[asyncio.Queue[HistoricalBar]]] = {}
        self._provider_current_bars: dict[int, HistoricalBar] = {}
        self._provider_last_completed: dict[int, HistoricalBar] = {}
        self._provider_backfill_locks: dict[int, asyncio.Lock] = {}
        if self._market_data_mode == "provider_read_only":
            self._provider_client = ProjectXGatewayClient(
                {**settings, "account": ""}, transport=self._provider_transport
            )
        configured_clock = settings.get("clock")
        self._clock: Callable[[], datetime] = (
            configured_clock if callable(configured_clock) else lambda: datetime.now(UTC)
        )
        self._emergency_flattening = False
        self._settled_balance = float(settings.get("initial_cash") or 50_000.0)
        self._fees_paid = 0.0
        self._risk_points: list[dict[str, Any]] = []
        self._risk_transitions: list[dict[str, Any]] = []
        self._account_rule_state = self._new_account_rule_state(self._settled_balance)

        sim_settings = {
            **settings,
            "account": str(settings.get("account") or "TOPSTEP-DRYRUN-50K"),
            "currency": "USD",
            "initial_cash": self._settled_balance,
            "commission_per_order": 0.0,
            "slippage_bps": float(settings.get("slippage_bps") or 0.0),
            "seed": int(settings.get("seed") or 20260721),
        }
        super().__init__(sim_settings)
        self._instruments = {root: self._instruments[root] for root in self._allowed_roots}
        self._bars = {root: self._bars[root] for root in self._allowed_roots}
        self._generated_sessions = {root: self._generated_sessions[root] for root in self._allowed_roots}
        self._restore_state_if_present()

    async def connect(self) -> None:
        await super().connect()
        if self._provider_client is None:
            return
        await self._provider_client.authenticate()
        await self._provider_client.resolve_mnq_contract()
        contract_id = str(self._provider_client.selected_contract["id"])
        configured_connections = self._settings_value("market_realtime_connections")
        if isinstance(configured_connections, list):
            self._provider_connections = configured_connections
        else:
            rtc_base_url = str(self._settings_value("rtc_base_url") or "https://rtc.topstepx.com").rstrip("/")
            self._provider_connections = [
                ProjectXSignalRConnection(
                    hub_url=f"{rtc_base_url}/hubs/market",
                    token_factory=lambda: self._provider_client.token,
                    subscriptions=lambda: [
                        ("SubscribeContractQuotes", [contract_id]),
                        ("SubscribeContractTrades", [contract_id]),
                    ],
                    event_handler=self._handle_provider_market_event,
                    reconnect_handler=self._recover_provider_bar_gaps,
                )
            ]
        started: list[Any] = []
        try:
            for connection in self._provider_connections:
                await connection.start()
                started.append(connection)
        except Exception:
            for connection in started:
                await connection.close()
            await super().disconnect(reason="provider_market_connect_failed")
            raise

    async def close(self) -> None:
        for connection in self._provider_connections:
            await connection.close()
        self._provider_connections.clear()
        if self._provider_client is not None:
            await self._provider_client.close()
        await super().close()

    def _settings_value(self, key: str) -> Any:
        return getattr(self, "_projectx_settings", {}).get(key)

    @property
    def provider_call_count(self) -> int:
        return self._provider_call_count

    @property
    def fee_profile_id(self) -> str:
        return self._fee_profile_id

    def manifest(self) -> BrokerAdapterManifest:
        return BrokerAdapterManifest(
            adapter_id=self.adapter_id,
            display_name="TopstepX / ProjectX Adapter",
            adapter_version="0.1.0",
            protocol_version="1.0",
            environment="SIMULATED",
            entrypoint="src.broker_adapters.projectx_topstep:create_adapter",
            capabilities=self.capabilities(),
        )

    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            default_time_in_force="DAY",
            adapter_name=self.adapter_id,
            environment="SIMULATED",
            asset_classes={"FUT"},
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
            symbol_examples={"FUT": ["MNQ", "MES", "M2K"]},
            native={
                "symbols": list(self._allowed_roots),
                "executionMode": self.execution_mode,
                "marketDataMode": self._market_data_mode,
                "feeProfileId": self._fee_profile_id,
                "providerOrderApiEnabled": False,
                "providerAccountApiEnabled": False,
                "providerMarketDataApiEnabled": self._provider_client is not None,
            },
        )

    async def place_stock_order(self, request: StockOrderRequest) -> Any:
        raise BrokerCapabilityError(
            "Topstep 50K dry-run permits futures only",
            code="unsupported_instrument",
            details={"symbol": request.symbol, "supported": list(self._allowed_roots)},
        )

    async def _place_order(self, **kwargs: Any) -> Any:
        await self._evaluate_risk_and_safety()
        if self._account_rule_state.hard_breach:
            raise BrokerOrderError(
                "Account is halted after a maximum-loss breach",
                code="account_risk_halt",
            )
        if self._account_rule_state.session_locked:
            raise BrokerOrderError(
                "Account is locked for the current trading session",
                code="account_session_locked",
            )
        symbol = str(kwargs.get("symbol") or "").strip().upper()
        if symbol not in self._allowed_roots:
            raise BrokerCapabilityError(
                f"Unsupported Topstep dry-run instrument: {symbol or '<empty>'}",
                code="unsupported_instrument",
                details={"symbol": symbol, "supported": list(self._allowed_roots)},
            )
        if self._no_entry_window() and self._would_increase_exposure(
            symbol=symbol,
            side=str(kwargs.get("side") or ""),
            quantity=float(kwargs.get("quantity") or 0.0),
        ):
            raise BrokerOrderError(
                f"New {symbol} exposure is blocked from 15:05 until 17:00 America/Chicago",
                code="market_close_entry_blocked",
            )
        self._validate_projected_position(
            symbol=symbol,
            side=str(kwargs.get("side") or ""),
            quantity=float(kwargs.get("quantity") or 0.0),
        )
        result = await super()._place_order(**kwargs)
        self._persist_state()
        return result

    async def cancel_order(self, order_id: int | str) -> None:
        await super().cancel_order(order_id)
        self._persist_state()

    async def _fill_order(self, order: SimOrder, instrument: Any) -> None:
        fee = calculate_fill_fees(
            self._fee_profile,
            FeeFill(
                product=instrument.symbol,
                assetClass=instrument.sec_type,
                side="buy" if order.side == "BUY" else "sell",
                quantity=Decimal(str(order.quantity)),
                price=Decimal(str(self._fill_price(order, instrument))),
            ),
        )
        self._commission_per_order = float(fee.total)
        await super()._fill_order(order, instrument)
        self._fees_paid += self._commission_per_order
        self._settled_balance += float(order.realized_pnl or 0.0) - self._commission_per_order
        now = order.updated_at or datetime.now(UTC)
        equity = self._settled_balance + self._unrealized_pnl()
        point = {
            "timestamp": now.astimezone(UTC).isoformat(),
            "equity": equity,
            "balance": self._settled_balance,
        }
        transition = self._account_rule_state.advance(**point)
        self._risk_points.append(point)
        self._risk_transitions.append(asdict(transition))

    async def request_market_snapshot(
        self,
        contract: Mapping[str, Any],
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]:
        snapshot = await super().request_market_snapshot(
            contract,
            generic_tick_list=generic_tick_list,
            snapshot_timeout=snapshot_timeout,
        )
        if self._market_data_mode == "provider_read_only":
            snapshot["source"] = "projectx.market_hub.dry_run"
        await self._evaluate_risk_and_safety()
        return snapshot

    def _latest_price(self, instrument: Any) -> RealTimePrice:
        if self._market_data_mode == "provider_read_only":
            if self._provider_quote is None:
                raise BrokerOrderError(
                    "ProjectX provider quote is unavailable for dry-run execution",
                    code="provider_quote_required",
                )
            return self._provider_quote
        return super()._latest_price(instrument)

    def _fill_price(self, order: SimOrder, instrument: Any) -> float:
        if self._market_data_mode != "provider_read_only":
            return super()._fill_price(order, instrument)
        quote = self._latest_price(instrument)
        executable = quote.ask if order.side == "BUY" else quote.bid
        reference = executable if executable is not None else quote.last
        if reference is None:
            raise BrokerOrderError(
                "ProjectX provider quote has no executable price",
                code="provider_quote_required",
            )
        slippage = reference * (float(self._projectx_settings.get("slippage_bps") or 0.0) / 10000.0)
        price = reference + slippage if order.side == "BUY" else reference - slippage
        return round(price / instrument.tick_size) * instrument.tick_size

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
        if self._provider_client is None:
            return await super().get_historical_data(
                contract,
                end_datetime=end_datetime,
                duration=duration,
                bar_size=bar_size,
                what_to_show=what_to_show,
                use_rth=use_rth,
            )
        self._assert_provider_mnq(contract)
        end = _parse_datetime(end_datetime) if end_datetime is not None else self._now()
        unit, unit_number = _bar_unit(bar_size)
        rows = await self._provider_client.bars(
            start=end - _duration_delta(duration),
            end=end,
            unit=unit,
            unit_number=unit_number,
            limit=20_000,
        )
        bars = [self._historical_bar(item) for item in rows]
        bars.sort(key=lambda item: item.time)
        return bars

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
        if self._provider_client is None:
            return await super().stream_historical_bars(
                contract,
                end_datetime=end_datetime,
                duration=duration,
                bar_size=bar_size,
                what_to_show=what_to_show,
                use_rth=use_rth,
                keep_up_to_date=keep_up_to_date,
                emit_history=emit_history,
            )
        history = await self.get_historical_data(
            contract,
            end_datetime=end_datetime,
            duration=duration,
            bar_size=bar_size,
            what_to_show=what_to_show,
            use_rth=use_rth,
        )
        interval = self._bar_interval_seconds(bar_size)
        if history:
            self._provider_last_completed[interval] = history[-1]
        queue: asyncio.Queue[HistoricalBar] = asyncio.Queue(maxsize=128)
        self._provider_bar_queues.setdefault(interval, set()).add(queue)
        self._provider_backfill_locks.setdefault(interval, asyncio.Lock())

        async def iterator() -> AsyncIterator[HistoricalBar]:
            try:
                if emit_history:
                    for bar in history:
                        yield bar
                elif history:
                    yield history[-1]
                while keep_up_to_date:
                    yield await queue.get()
            finally:
                self._provider_bar_queues.get(interval, set()).discard(queue)

        return iterator()

    async def stream_real_time_price(
        self,
        contract: Mapping[str, Any],
        *,
        snapshot: bool = False,
    ) -> AsyncIterator[RealTimePrice]:
        if self._provider_client is None:
            source = await super().stream_real_time_price(contract, snapshot=snapshot)
        else:
            self._assert_provider_mnq(contract)
            queue: asyncio.Queue[RealTimePrice] = asyncio.Queue(maxsize=32)
            self._provider_quote_queues.add(queue)

            async def provider_source() -> AsyncIterator[RealTimePrice]:
                try:
                    if self._provider_quote is not None:
                        yield self._provider_quote
                        if snapshot:
                            return
                    while True:
                        yield await queue.get()
                        if snapshot:
                            return
                finally:
                    self._provider_quote_queues.discard(queue)

            source = provider_source()

        async def guarded() -> AsyncIterator[RealTimePrice]:
            async for price in source:
                await self._evaluate_risk_and_safety(timestamp=price.timestamp)
                yield price

        return guarded()

    async def _handle_provider_market_event(self, target: str, arguments: list[Any]) -> None:
        payload = next((item for item in reversed(arguments) if isinstance(item, Mapping)), None)
        if payload is None:
            return
        item = dict(payload)
        if target == "GatewayQuote":
            if str(item.get("symbol") or "") != MNQ_SYMBOL_ID:
                return
            timestamp = _parse_datetime(item.get("timestamp") or item.get("lastUpdated"))
            price = RealTimePrice(
                symbol="MNQ",
                bid=self._optional_float(item.get("bestBid")),
                ask=self._optional_float(item.get("bestAsk")),
                last=self._optional_float(item.get("lastPrice")),
                last_size=self._optional_float(item.get("lastSize")),
                close=None,
                timestamp=timestamp,
            )
            self._provider_quote = price
            self._provider_call_count += 1
            self._publish_quote(price)
            await self._update_provider_bars(price, volume=float(item.get("lastSize") or 0.0))
        elif target in {"GatewayTrade", "GatewayContractTrade"}:
            contract_id = str(item.get("contractId") or "")
            if contract_id and contract_id != str(self._provider_client.selected_contract["id"]):
                return
            last = self._optional_float(item.get("price") or item.get("lastPrice"))
            if last is None:
                return
            timestamp = _parse_datetime(
                item.get("timestamp") or item.get("creationTimestamp") or item.get("lastUpdated")
            )
            quote = RealTimePrice(
                symbol="MNQ",
                bid=self._provider_quote.bid if self._provider_quote else None,
                ask=self._provider_quote.ask if self._provider_quote else None,
                last=last,
                last_size=self._optional_float(item.get("volume") or item.get("size")),
                close=None,
                timestamp=timestamp,
            )
            self._provider_quote = quote
            self._publish_quote(quote)
            await self._update_provider_bars(
                quote, volume=float(item.get("volume") or item.get("size") or 0.0)
            )

    def _publish_quote(self, price: RealTimePrice) -> None:
        for queue in list(self._provider_quote_queues):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(price)

    async def _update_provider_bars(self, price: RealTimePrice, *, volume: float) -> None:
        mark = price.last if price.last is not None else price.bid
        if mark is None:
            return
        for interval, queues in list(self._provider_bar_queues.items()):
            bucket = self._bucket_start(price.timestamp, interval)
            current = self._provider_current_bars.get(interval)
            if current is not None and bucket == current.time:
                current.high = max(current.high, mark)
                current.low = min(current.low, mark)
                current.close = mark
                current.volume += volume
                continue
            if current is not None and bucket > current.time:
                await self._publish_completed_bar(interval, current)
            last_completed = self._provider_last_completed.get(interval)
            if last_completed is not None and bucket > last_completed.time + timedelta(seconds=interval):
                await self._backfill_provider_gap(
                    interval,
                    last_completed.time + timedelta(seconds=interval),
                    bucket,
                )
            self._provider_current_bars[interval] = HistoricalBar(
                time=bucket,
                open=mark,
                high=mark,
                low=mark,
                close=mark,
                volume=volume,
                wap=None,
                count=None,
            )

    async def _publish_completed_bar(self, interval: int, bar: HistoricalBar) -> None:
        previous = self._provider_last_completed.get(interval)
        if previous is not None and bar.time <= previous.time:
            return
        self._provider_last_completed[interval] = bar
        for queue in list(self._provider_bar_queues.get(interval, set())):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(bar)

    async def _backfill_provider_gap(self, interval: int, start: datetime, end: datetime) -> None:
        if self._provider_client is None or end <= start:
            return
        lock = self._provider_backfill_locks.setdefault(interval, asyncio.Lock())
        async with lock:
            unit, unit_number = self._interval_unit(interval)
            rows = await self._provider_client.bars(
                start=start,
                end=end,
                unit=unit,
                unit_number=unit_number,
                limit=20_000,
            )
            for row in sorted((self._historical_bar(item) for item in rows), key=lambda item: item.time):
                if row.time < end:
                    await self._publish_completed_bar(interval, row)

    async def _recover_provider_bar_gaps(self) -> None:
        now = self._now()
        for interval, last in list(self._provider_last_completed.items()):
            await self._backfill_provider_gap(
                interval, last.time + timedelta(seconds=interval), now
            )

    def _assert_provider_mnq(self, contract: Mapping[str, Any]) -> None:
        symbol = str(contract.get("symbol") or contract.get("localSymbol") or "").upper()
        if symbol != "MNQ" and not symbol.startswith("MNQ"):
            raise BrokerCapabilityError(
                "ProjectX provider-backed dry-run permits MNQ only",
                code="unsupported_instrument",
            )

    @staticmethod
    def _historical_bar(item: Mapping[str, Any]) -> HistoricalBar:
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

    @staticmethod
    def _bar_interval_seconds(bar_size: str) -> int:
        normalized = str(bar_size).strip().lower()
        number = int(normalized.split()[0])
        if "sec" in normalized:
            return number
        if "min" in normalized:
            return number * 60
        if "hour" in normalized:
            return number * 3600
        raise BrokerCapabilityError(
            f"Unsupported ProjectX realtime bar size: {bar_size}",
            code="bar_size_not_supported",
        )

    @staticmethod
    def _interval_unit(interval: int) -> tuple[int, int]:
        if interval % 3600 == 0:
            return 3, interval // 3600
        if interval % 60 == 0:
            return 2, interval // 60
        return 1, interval

    @staticmethod
    def _bucket_start(timestamp: datetime, interval: int) -> datetime:
        value = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
        epoch = int(value.astimezone(UTC).timestamp())
        return datetime.fromtimestamp(epoch - epoch % interval, tz=UTC)

    @staticmethod
    def _optional_float(value: Any) -> float | None:
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _order_update(self, order: SimOrder, source: str) -> TradeUpdate:
        update = super()._order_update(order, source)
        if update.adapter_execution_id:
            update.adapter_execution_id = f"projectx-dry-run-{order.order_id}"
        update.adapter_metadata = {
            "schemaVersion": 1,
            "native": {
                "executionMode": DRY_RUN,
                "feeProfileId": self._fee_profile_id,
                "providerApiCalled": False,
            },
        }
        if isinstance(update.message, dict):
            update.message["source"] = f"projectx.dry_run.{source}"
        return update

    async def get_account_summary(self, account: str | None = None) -> list[AccountSummaryItem]:
        await self.ensure_connected()
        await self._evaluate_risk_and_safety()
        account_id = account or self._account
        unrealized = self._unrealized_pnl()
        net_liq = self._settled_balance + unrealized
        return [
            AccountSummaryItem(account_id, "Currency", self._currency, self._currency),
            AccountSummaryItem(account_id, "TotalCashValue", f"{self._settled_balance:.2f}", self._currency),
            AccountSummaryItem(account_id, "NetLiquidation", f"{net_liq:.2f}", self._currency),
            AccountSummaryItem(account_id, "UnrealizedPnL", f"{unrealized:.2f}", self._currency),
            AccountSummaryItem(account_id, "FeesPaid", f"{self._fees_paid:.2f}", self._currency),
            AccountSummaryItem(account_id, "EquityFloor", f"{self._account_rule_state.equity_floor:.2f}", self._currency),
        ]

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None]:
        return {
            "RealizedPnL": self._settled_balance - self._initial_cash,
            "UnrealizedPnL": self._unrealized_pnl(),
        }

    def dry_run_snapshot(self) -> dict[str, Any]:
        """Return a safe, serializable view for tests, audit and diagnostics."""

        return {
            "schemaVersion": STATE_SCHEMA_VERSION,
            "adapterId": self.adapter_id,
            "executionMode": self.execution_mode,
            "account": self._account,
            "initialBalance": self._initial_cash,
            "settledBalance": self._settled_balance,
            "engineCash": self._cash,
            "feesPaid": self._fees_paid,
            "feeProfileId": self._fee_profile_id,
            "positions": [self._serialize_position(item) for item in self._positions.values()],
            "orders": [self._serialize_order(item) for item in self._orders.values()],
            "riskPoints": list(self._risk_points),
            "riskTransitions": list(self._risk_transitions),
            "riskState": {
                "equityFloor": self._account_rule_state.equity_floor,
                "hardBreach": self._account_rule_state.hard_breach,
                "sessionLocked": self._account_rule_state.session_locked,
            },
            "providerCallCount": self._provider_call_count,
            "updatedAt": datetime.now(UTC).isoformat(),
        }

    def dry_run_report(self) -> dict[str, Any]:
        snapshot = self.dry_run_snapshot()
        evaluation = evaluate_account_path(
            risk_spec=RISK_TOPSTEP_50K.materialize(),
            equity_path=self._risk_points,
            initial_balance=self._initial_cash,
            timezone_name="America/Chicago",
            session_reopen_time="17:00",
        )
        return {
            "schemaVersion": 1,
            "adapterId": self.adapter_id,
            "executionMode": DRY_RUN,
            "dataSource": (
                "projectx_provider_read_only"
                if self._market_data_mode == "provider_read_only"
                else "local"
            ),
            "fillModel": (
                "local_simulated_provider_quote"
                if self._market_data_mode == "provider_read_only"
                else "simulated_latest_mark"
            ),
            "seed": self._seed,
            "feeProfileId": self._fee_profile_id,
            "simulatedOrders": snapshot["orders"],
            "simulatedFills": [
                item for item in snapshot["orders"] if item.get("status") == "Filled"
            ],
            "positions": snapshot["positions"],
            "equity": self._settled_balance + self._unrealized_pnl(),
            "settledBalance": self._settled_balance,
            "feesPaid": self._fees_paid,
            "riskTriggerTrace": snapshot["riskTransitions"],
            "firmRequirementResult": evaluation,
            "backtestSimulationComparison": {
                "status": "not_linked",
                "reason": "No Backtest/Simulation run reference is attached to this local adapter session",
            },
            "providerCallCount": self._provider_call_count,
            "generatedAt": datetime.now(UTC).isoformat(),
        }

    async def reset_local_state(self) -> None:
        """Reset only the adapter's local dry-run ledger and persist the reset."""

        async with self._lock:
            self._cash = self._initial_cash
            self._settled_balance = self._initial_cash
            self._fees_paid = 0.0
            self._orders.clear()
            self._positions.clear()
            self._executions.clear()
            self._risk_points.clear()
            self._risk_transitions.clear()
            self._next_order_id = 100000
            self._account_rule_state = self._new_account_rule_state(self._initial_cash)
            self._persist_state()

    async def _evaluate_risk_and_safety(self, *, timestamp: datetime | None = None) -> None:
        """Apply generic account state and EE safety actions to the current mark."""

        if self._emergency_flattening:
            return
        now = timestamp or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        equity = self._settled_balance + self._unrealized_pnl()
        transition = self._account_rule_state.advance(
            timestamp=now,
            equity=equity,
            balance=self._settled_balance,
        )
        point = {
            "timestamp": now.astimezone(UTC).isoformat(),
            "equity": equity,
            "balance": self._settled_balance,
        }
        transition_payload = asdict(transition)
        self._risk_points.append(point)
        self._risk_transitions.append(transition_payload)

        open_positions = [
            position for position in self._positions.values() if abs(position.quantity) > 1e-9
        ]
        if not open_positions:
            return
        local_time = now.astimezone(CHICAGO).time().replace(tzinfo=None)
        close_window = FORCE_FLATTEN_START <= local_time < SESSION_REOPEN
        buffer_hit = equity <= self._account_rule_state.equity_floor + LIQUIDATION_BUFFER
        if not close_window and not buffer_hit and not transition.hard_breach:
            return

        reason = (
            "market_close_protection"
            if close_window
            else "equity_floor_breached"
            if transition.hard_breach
            else "equity_floor_liquidation_buffer"
        )
        transition_payload["action"] = "emergency_flatten"
        transition_payload["reason"] = reason
        self._emergency_flattening = True
        try:
            for position in open_positions:
                await super()._place_order(
                    symbol=position.symbol,
                    sec_type="FUT",
                    side="SELL" if position.quantity > 0 else "BUY",
                    quantity=abs(position.quantity),
                    order_type="MKT",
                    limit_price=None,
                    stop_price=None,
                    exchange=position.exchange,
                    currency=position.currency,
                    client_order_id=f"dry-run-emergency-{reason}-{position.symbol}-{int(now.timestamp())}",
                    account=self._account,
                    order_id=None,
                    local_symbol=position.local_symbol,
                    trading_class=position.trading_class,
                    contract_id=position.contract_id,
                )
        finally:
            self._emergency_flattening = False
        self._persist_state()

    def _validate_projected_position(self, *, symbol: str, side: str, quantity: float) -> None:
        if quantity <= 0:
            return
        existing = self._positions.get(symbol)
        current = existing.quantity if existing is not None else 0.0
        signed = quantity if side.upper() == "BUY" else -quantity
        projected = current + signed
        max_mini_equivalent = 5.0
        projected_mini_equivalent = sum(
            abs(position.quantity) * TOPSTEP_PRODUCT_MULTIPLIERS[product]
            for product, position in self._positions.items()
            if product != symbol
        )
        projected_mini_equivalent += abs(projected) * TOPSTEP_PRODUCT_MULTIPLIERS[symbol]
        if projected_mini_equivalent > max_mini_equivalent:
            raise BrokerOrderError(
                f"Projected {symbol} position exceeds the Topstep 50K position limit",
                code="position_limit_exceeded",
            )

    def _would_increase_exposure(self, *, symbol: str, side: str, quantity: float) -> bool:
        existing = self._positions.get(symbol)
        current = existing.quantity if existing is not None else 0.0
        signed = quantity if side.upper() == "BUY" else -quantity
        return abs(current + signed) > abs(current)

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime):
            raise ValueError("ProjectX adapter clock must return datetime")
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    def _no_entry_window(self) -> bool:
        local_time = self._now().astimezone(CHICAGO).time().replace(tzinfo=None)
        return NO_ENTRY_START <= local_time < SESSION_REOPEN

    def _new_account_rule_state(self, initial_balance: float) -> AccountRuleState:
        return AccountRuleState(
            risk_spec=RISK_TOPSTEP_50K.materialize(),
            initial_balance=initial_balance,
            timezone_name="America/Chicago",
            session_reopen_time="17:00",
        )

    def _persist_state(self) -> None:
        payload = self.dry_run_snapshot()
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_name(f".{self._state_path.name}.tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, self._state_path)

    def _restore_state_if_present(self) -> None:
        if not self._state_path.exists():
            return
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid ProjectX dry-run state file: {self._state_path}") from exc
        identity = (
            payload.get("schemaVersion"),
            payload.get("adapterId"),
            payload.get("executionMode"),
            payload.get("account"),
        )
        expected = (
            STATE_SCHEMA_VERSION,
            self.adapter_id,
            DRY_RUN,
            self._account,
        )
        compatible_fee_profile = payload.get("feeProfileId") in {
            self._fee_profile_id,
            LEGACY_FEE_PROFILE_ID,
        }
        if (
            identity != expected
            or not compatible_fee_profile
            or float(payload.get("initialBalance")) != self._initial_cash
        ):
            raise ValueError("ProjectX dry-run state identity does not match adapter settings")
        self._settled_balance = float(payload.get("settledBalance"))
        self._cash = float(payload.get("engineCash"))
        self._fees_paid = float(payload.get("feesPaid"))
        self._orders = {
            int(item["order_id"]): self._deserialize_order(item)
            for item in payload.get("orders", [])
        }
        self._positions = {
            str(item["symbol"]): SimPosition(**item)
            for item in payload.get("positions", [])
        }
        self._next_order_id = max([100000, *(order_id + 1 for order_id in self._orders)])
        self._risk_points = list(payload.get("riskPoints") or [])
        self._risk_transitions = []
        self._account_rule_state = self._new_account_rule_state(self._initial_cash)
        for point in self._risk_points:
            transition = self._account_rule_state.advance(
                timestamp=point["timestamp"],
                equity=float(point["equity"]),
                balance=float(point["balance"]),
            )
            self._risk_transitions.append(asdict(transition))
        self._executions = [
            self._order_update(order, "execDetailsEvent")
            for order in self._orders.values()
            if order.status == "Filled"
        ]

    @staticmethod
    def _serialize_order(order: SimOrder) -> dict[str, Any]:
        payload = asdict(order)
        for key in ("created_at", "updated_at"):
            value = payload.get(key)
            payload[key] = value.astimezone(UTC).isoformat() if isinstance(value, datetime) else None
        return payload

    @staticmethod
    def _deserialize_order(payload: Mapping[str, Any]) -> SimOrder:
        values = dict(payload)
        for key in ("created_at", "updated_at"):
            value = values.get(key)
            values[key] = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
        return SimOrder(**values)

    @staticmethod
    def _serialize_position(position: SimPosition) -> dict[str, Any]:
        return asdict(position)
