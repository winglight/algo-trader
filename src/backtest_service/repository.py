"""In-memory backtest state repository."""

from __future__ import annotations

import asyncio
import gc
import os
import threading
import hashlib
import logging
import math
import pickle
import resource
import shutil
import tracemalloc
from dataclasses import replace as dataclass_replace
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
import contextlib
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any, Mapping, Sequence
from uuid import uuid4

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from src.common.market_data.aggregation import aggregate_records, normalize_interval_token, resolve_interval_spec
from src.common.orders import OrderSide
from src.common.pricing_defaults import resolve_index_future_point_value
from src.database import BaseRepository, DatabaseSettings, create_async_engine, create_session_factory
from src.market_data.storage import (
    DataUnavailableError,
    HistoricalDataProvider,
    IndexedFile,
    LocalDataIndexer,
)
from src.risk.engine import OrderEvaluationContext, PositionRiskContext
from src.risk.models import LossLimit, PositionLimit, RiskRule
from src.risk.repository import RiskRuleRepository
from src.risk.strategy_manager import StrategyOrderRequest, StrategyRiskConfig, StrategyRiskManager
from src.strategy.exit import ExitMode
from src.strategy.orders_client import OrdersClientError
from src.strategy.repository import StrategyRepository, StrategyRiskSettingsRepository
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.strategy.discovery import discover_strategy_templates
from src.strategy.playback import StrategyPlaybackEngine
from src.strategy.registry import StrategyConfigModel, StrategyRegistry
from src.strategy.resources import StrategyServiceResources
from src.strategy_service.config import StrategyServiceSettings
from src.strategies.brr_strategy import BRRStrategy
from src.strategies.buy_the_dip import BuyTheDipStrategy
from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy
from collections import deque
from src.strategies.indicator_utils import EmaTracker, RsiTracker
from src.strategies.mean_reversion_strategy import MeanReversionStrategy
from src.strategies.orb_dynamic import DynamicORBStrategy
from src.strategies.orb_fvg import OpeningRangeBreakoutStrategy

from .config import BacktestServiceSettings
from .engine.matching import MatchingEngine
from .engine.replay import ReplayEngine
from .schemas import (
    AccountField,
    AccountSummaryResponse,
    BacktestCompareEntry,
    BacktestCompareResponse,
    BacktestLogEntry,
    BacktestReportResponse,
    BacktestRunLogsResponse,
    BacktestRunEvent,
    BacktestRunRequest,
    BacktestRunSummary,
    BacktestRunTradesResponse,
    BacktestTradeRecord,
    MarketLatestBarResponse,
    MarketLatestDOMResponse,
    MarketLatestTickerResponse,
    MarketSubscriptionConfig,
    MarketSubscriptionResponse,
    MarketSubscriptionStartRequest,
    MarketSubscriptionStopRequest,
    MarketSubscriptionStopResponse,
    MarketSubscriptionSubscriber,
    AccountSubscriptionStatus,
    OrderRecord,
    OrderSubmissionRequest,
    OrdersListResponse,
    OrdersSyncResponse,
    PositionRecord,
    PositionsResponse,
)

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class _SubscriptionState:
    subscription_id: str
    symbol: str
    source: str
    owner_id: str
    sec_type: str | None
    exchange: str | None
    currency: str | None
    local_symbol: str | None
    enable_dom: bool
    enable_ticker: bool
    enable_bars: bool
    depth_rows: int
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True)
class _PositionState:
    quantity: float = 0.0
    avg_cost: float = 0.0


@dataclass(slots=True)
class _ClosedTrade:
    symbol: str
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    side: str
    position: float | None
    quantity: float
    pnl: float
    exit_reason: str
    mae: float | None = None
    mfe: float | None = None

    @property
    def holding_seconds(self) -> float:
        return max(0.0, (self.exit_time - self.entry_time).total_seconds())

    def to_record(self) -> BacktestTradeRecord:
        return BacktestTradeRecord(
            entry_time=self.entry_time,
            exit_time=self.exit_time,
            entry_price=self.entry_price,
            exit_price=self.exit_price,
            side=self.side,
            position=self.position,
            quantity=self.quantity,
            pnl=self.pnl,
            exit_reason=self.exit_reason,
            holding_seconds=self.holding_seconds,
            mae=self.mae,
            mfe=self.mfe,
        )


class _BacktestOrdersAdapter:
    def __init__(
        self,
        repository: "BacktestRepository",
        state_store: RiskStateStore,
        *,
        run_id: str,
        log_path: Path,
        strategy_identifier: str | int | None = None,
        strategy_risk_manager: StrategyRiskManager | None = None,
    ) -> None:
        self._repository = repository
        self._state_store = state_store
        self._run_id = run_id
        self._log_path = log_path
        self._strategy_identifier = strategy_identifier
        self._strategy_risk_manager = strategy_risk_manager

    async def submit_order(self, submission: Any) -> Mapping[str, Any]:
        payload = submission.as_payload() if hasattr(submission, "as_payload") else dict(submission)
        if self._strategy_risk_manager is not None and self._strategy_identifier is not None:
            symbol = str(payload.get("symbol") or "").strip().upper()
            current_state = self._repository._positions.get(symbol)
            current_position = float(current_state.quantity) if current_state is not None else 0.0
            decision = self._strategy_risk_manager.assess_order(
                self._strategy_identifier,
                StrategyOrderRequest(
                    symbol=symbol,
                    side=_coerce_order_side(payload.get("side")),
                    quantity=self._repository._safe_float(payload.get("quantity"), 0.0),
                    current_position=current_position,
                    position_source="backtest_repository",
                ),
            )
            if not decision.permitted:
                reason = decision.reason or "order_blocked_by_strategy_risk"
                self._repository._append_log(
                    self._log_path,
                    level="warning",
                    message="Backtest order blocked by strategy risk",
                    context={
                        "symbol": symbol,
                        "side": payload.get("side"),
                        "quantity": payload.get("quantity"),
                        "current_position": current_position,
                        "reason": reason,
                    },
                )
                raise OrdersClientError(reason)
        order = self._repository.submit_order(OrderSubmissionRequest.model_validate(payload))
        positions_payload = self._repository.positions().model_dump(mode="json")
        await self._state_store.update_positions(positions_payload)
        await self._state_store.update_account_prices(positions_payload)
        current_position = 0.0
        for item in positions_payload.get("positions", []):
            if str(item.get("symbol") or "").strip().upper() == str(order.symbol).strip().upper():
                current_position = float(item.get("position") or 0.0)
                current_unrealized = float(item.get("unrealized_pnl") or 0.0)
                current_avg_cost = float(item.get("avg_cost") or 0.0)
                break
        else:
            current_unrealized = 0.0
            current_avg_cost = 0.0
        if self._strategy_risk_manager is not None and self._strategy_identifier is not None:
            with contextlib.suppress(Exception):
                await self._strategy_risk_manager.record_execution(
                    self._strategy_identifier,
                    symbol=order.symbol,
                    net_position=current_position,
                    unrealized_pnl=current_unrealized,
                    avg_entry_price=current_avg_cost if abs(current_position) > 1e-9 else None,
                )
        self._repository._append_run_event(
            self._run_id,
            stage="order",
            event_name="backtest.order.filled",
            message=f"{order.symbol} {order.side} {order.filled_quantity}@{order.avg_fill_price}",
            payload={
                "symbol": order.symbol,
                "side": order.side,
                "amount": order.filled_quantity,
                "quantity": order.filled_quantity,
                "price": order.avg_fill_price,
                "avg_fill_price": order.avg_fill_price,
                "position": current_position,
                "current_position": current_position,
                "executed_at": order.updated_at.isoformat() if isinstance(order.updated_at, datetime) else None,
                "strategy_name": getattr(order, "strategy_name", None),
                "notes": getattr(order, "notes", None),
            },
        )
        self._repository._append_log(
            self._log_path,
            level="info",
            message=f"{order.symbol} {order.side} 成交 {order.filled_quantity} @ {order.avg_fill_price}",
            context={
                "symbol": order.symbol,
                "side": order.side,
                "amount": order.filled_quantity,
                "quantity": order.filled_quantity,
                "price": order.avg_fill_price,
                "avg_fill_price": order.avg_fill_price,
                "position": current_position,
                "current_position": current_position,
                "executed_at": order.updated_at.isoformat() if isinstance(order.updated_at, datetime) else None,
                "notes": getattr(order, "notes", None),
            },
        )
        state = self._repository._runs.get(self._run_id)
        if state is not None:
            self._repository._accumulate_trade_from_order(state, order)
            self._repository._update_run_state(
                self._run_id,
                live_trade_count=len(state.incremental_trades),
                status_message=f"最新成交: {order.symbol} {order.side}，当前已闭合交易 {len(state.incremental_trades)} 笔。",
            )
        return order.model_dump(mode="json")

    async def aclose(self) -> None:
        return None


class _BacktestAccountAdapter:
    def __init__(self, repository: "BacktestRepository") -> None:
        self._repository = repository

    async def fetch_positions(self, *, refresh: bool = False) -> Any:
        payload = self._repository.positions().model_dump(mode="python")
        payload["positions"] = [SimpleNamespace(**item) for item in payload.get("positions", [])]
        return SimpleNamespace(**payload)

    async def fetch_summary(self, *, refresh: bool = False) -> Any:
        return SimpleNamespace(**self._repository.account_summary().model_dump(mode="python"))

    async def subscribe(self) -> Any:
        return self._repository.subscribe_account()

    async def unsubscribe(self) -> Any:
        return self._repository.unsubscribe_account()


class _BacktestRiskAdapter:
    def __init__(
        self,
        risk_service: RiskService,
        repository: "BacktestRepository",
        *,
        run_id: str,
        log_path: Path,
        orders_adapter: _BacktestOrdersAdapter,
    ) -> None:
        self._risk_service = risk_service
        self._repository = repository
        self._run_id = run_id
        self._log_path = log_path
        self._orders_adapter = orders_adapter

    async def create_exit_intent(self, payload: Any) -> Any:
        raw = payload.model_dump(mode="json", exclude_none=True) if hasattr(payload, "model_dump") else dict(payload)
        result = await self._risk_service.record_strategy_intent(raw)
        self._repository._append_run_event(
            self._run_id,
            stage="risk",
            event_name="backtest.exit_intent.recorded",
            message=f"{raw.get('symbol')} exit intent {raw.get('action')}",
            payload=dict(result),
        )
        self._repository._append_log(
            self._log_path,
            level="info",
            message="Exit intent recorded",
            context=dict(result),
        )
        symbol = str(raw.get("symbol") or "").strip().upper()
        side = str(raw.get("side") or "").strip().upper()
        quantity = BacktestRepository._safe_float(raw.get("quantity"), 0.0)
        if quantity <= 0 or side not in {"BUY", "SELL"}:
            state = self._repository._positions.get(symbol)
            position = float(state.quantity) if state is not None else 0.0
            if abs(position) > 1e-9:
                quantity = abs(position)
                side = "SELL" if position > 0 else "BUY"
        if quantity > 0 and side in {"BUY", "SELL"} and symbol:
            metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
            strategy_name = (
                metadata.get("strategy_name")
                or metadata.get("origin_strategy_name")
                or raw.get("strategy_id")
            )
            metrics_owner_id = metadata.get("origin_metrics_owner_id") or raw.get("strategy_id")
            await self._orders_adapter.submit_order(
                {
                    "symbol": symbol,
                    "side": side,
                    "quantity": quantity,
                    "order_type": "MKT",
                    "sec_type": "FUT",
                    "strategy_name": str(strategy_name) if strategy_name is not None else None,
                    "metrics_owner_id": str(metrics_owner_id) if metrics_owner_id is not None else None,
                    "reason": raw.get("reason") or metadata.get("reason") or "strategy_exit",
                    "notes": metadata.get("notes") or "strategy_exit",
                    "metadata": {
                        **dict(metadata),
                        "close_position": True,
                        "exit_intent": raw.get("action") or "close_position",
                    },
                }
            )
            self._repository._append_run_event(
                self._run_id,
                stage="risk",
                event_name="backtest.exit_intent.executed",
                message=f"{symbol} exit intent executed locally",
                payload={"symbol": symbol, "side": side, "quantity": quantity},
            )
        return SimpleNamespace(**result)


class _BacktestPubSub:
    async def publish(self, channel: str, message: Mapping[str, object]) -> int:
        return 0

    async def listen(self, channel: str) -> Any:
        async def _generator() -> Any:
            while False:
                yield None
        return _generator()


@dataclass(slots=True)
class _BacktestRunState:
    run_id: str
    strategy_id: int | None
    strategy_name: str
    symbols: list[str]
    timeframe: str
    status: str
    progress: float
    start_time: datetime | None
    end_time: datetime | None
    started_at: datetime
    finished_at: datetime | None
    created_at: datetime
    updated_at: datetime
    status_message: str | None = None
    processed_bars: int = 0
    total_bars: int = 0
    current_bar_time: datetime | None = None
    live_trade_count: int = 0
    order_start_index: int = 0
    report: dict[str, Any] = field(default_factory=dict)
    trades: list[BacktestTradeRecord] = field(default_factory=list)
    log_path: str | None = None
    exit_profile: str | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    progress_messages: list[dict[str, Any]] = field(default_factory=list)
    incremental_open_lots: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    incremental_trades: list[_ClosedTrade] = field(default_factory=list)
    details_loaded: bool = True
    stream_version: int = 0
    stream_condition: threading.Condition = field(default_factory=threading.Condition)


def _coerce_order_side(value: Any) -> OrderSide:
    token = str(value or "").strip().upper()
    if token in {"BUY", "BOT", "LONG"}:
        return OrderSide.BUY
    return OrderSide.SELL


@dataclass(slots=True)
class _SyntheticTrade:
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    side: str
    position: float | None
    quantity: float
    pnl: float
    exit_reason: str
    mae: float | None = None
    mfe: float | None = None

    @property
    def holding_seconds(self) -> float:
        return max(0.0, (self.exit_time - self.entry_time).total_seconds())

    def to_record(self) -> BacktestTradeRecord:
        return BacktestTradeRecord(
            entry_time=self.entry_time,
            exit_time=self.exit_time,
            entry_price=self.entry_price,
            exit_price=self.exit_price,
            side=self.side,
            position=self.position,
            quantity=self.quantity,
            pnl=self.pnl,
            exit_reason=self.exit_reason,
            holding_seconds=self.holding_seconds,
            mae=self.mae,
            mfe=self.mfe,
        )


@dataclass(slots=True)
class _BarChunkRef:
    path: Path
    count: int


@dataclass(slots=True)
class _AtrTracker:
    period: int
    value: float | None = None
    _seed: list[float] = field(default_factory=list)
    _previous_close: float | None = None

    def update(self, high: float, low: float, close: float) -> float | None:
        prev_close = self._previous_close
        if prev_close is None:
            tr = max(high - low, 0.0)
        else:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        self._previous_close = close
        if self.value is None:
            self._seed.append(tr)
            if len(self._seed) < self.period:
                return None
            self.value = sum(self._seed[-self.period :]) / self.period
            return self.value
        self.value = ((self.value * (self.period - 1)) + tr) / self.period
        return self.value


class _RunCancelled(RuntimeError):
    pass


class BacktestRepository:
    """Simple in-memory storage for compatibility endpoints."""

    def __init__(self, settings: BacktestServiceSettings) -> None:
        self._settings = settings
        if not tracemalloc.is_tracing():
            tracemalloc.start(10)
        self._replay = ReplayEngine(default_price=settings.default_price)
        self._matching = MatchingEngine()
        self._market_data_base_url = (
            getattr(settings, "market_data_service_url", None) or ""
        ).strip().rstrip("/")
        self._market_data_indexer = LocalDataIndexer(base_path=settings.market_data_root)
        self._market_data_provider = HistoricalDataProvider(
            base_path=settings.market_data_root,
            indexer=self._market_data_indexer,
        )
        self._feature_cache_root = Path(settings.feature_cache_root)
        self._feature_cache_root.mkdir(parents=True, exist_ok=True)

        self._subscriptions: dict[str, _SubscriptionState] = {}
        self._orders: list[OrderRecord] = []
        self._positions: dict[str, _PositionState] = {}
        self._runs: dict[str, _BacktestRunState] = {}
        self._run_events: dict[str, list[BacktestRunEvent]] = {}
        self._run_tasks: dict[str, threading.Thread] = {}
        self._run_cancel_flags: dict[str, threading.Event] = {}
        self._recent_run_requests: dict[str, tuple[datetime, str]] = {}
        self._recent_run_requests_lock = threading.Lock()
        self._market_prices: dict[str, float] = {}
        self._latest_bars: dict[str, dict[str, Any]] = {}
        self._log_dir = Path(settings.log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._purge_expired_logs()
        self._thread_context = threading.local()
        self._persistence_engine = None
        self._persistence_repository: BaseRepository | None = None

        self._next_order_id = 1
        self._realized_pnl = 0.0
        self._account_subscription_count = 0
        if self._settings.mariadb_url:
            with contextlib.suppress(Exception):
                self._persistence_engine = create_async_engine(
                    DatabaseSettings(dsn=self._settings.mariadb_url)
                )
                self._persistence_repository = BaseRepository(
                    create_session_factory(self._persistence_engine)
                )
                self._run_background_coro(self._restore_persisted_runs())

    @contextlib.asynccontextmanager
    async def _temporary_repository(self):
        if not self._settings.mariadb_url:
            yield None
            return
        engine = create_async_engine(DatabaseSettings(dsn=self._settings.mariadb_url))
        repository = BaseRepository(create_session_factory(engine))
        try:
            yield repository
        finally:
            with contextlib.suppress(Exception):
                await engine.dispose()

    def start_subscription(self, request: MarketSubscriptionStartRequest) -> MarketSubscriptionResponse:
        subscription_id = request.subscription_id or str(uuid4())
        owner_id = request.owner_id or request.source or "strategy"
        symbol = request.symbol.strip().upper()
        source = (request.source or "strategy").strip() or "strategy"

        state = _SubscriptionState(
            subscription_id=subscription_id,
            symbol=symbol,
            source=source,
            owner_id=owner_id,
            sec_type=request.sec_type,
            exchange=request.exchange,
            currency=request.currency,
            local_symbol=request.local_symbol,
            enable_dom=bool(request.enable_dom),
            enable_ticker=bool(request.enable_ticker),
            enable_bars=bool(request.enable_bars),
            depth_rows=max(1, int(request.depth_rows or 5)),
            metadata=dict(request.metadata or {}),
        )
        self._subscriptions[subscription_id] = state

        streams = {
            "dom": {"enabled": state.enable_dom},
            "ticker": {"enabled": state.enable_ticker},
            "bars": {"enabled": state.enable_bars},
        }

        subscribers = self._subscribers_for(state)
        return MarketSubscriptionResponse(
            subscription_id=state.subscription_id,
            status="active",
            symbol=state.symbol,
            symbol_state={
                "symbol": state.symbol,
                "sec_type": state.sec_type,
                "exchange": state.exchange,
                "currency": state.currency,
                "local_symbol": state.local_symbol,
            },
            enable_dom=state.enable_dom,
            enable_ticker=state.enable_ticker,
            enable_bars=state.enable_bars,
            streams=streams,
            metadata={
                "mode": "backtest",
                "owner_id": state.owner_id,
                "source": state.source,
                **state.metadata,
            },
            subscribers=subscribers,
            dom_subscribers=[item for item in subscribers if item.stream == "dom"],
            ticker_subscribers=[item for item in subscribers if item.stream == "ticker"],
            bar_subscribers=[item for item in subscribers if item.stream == "bars"],
            stop_allowed=True,
        )

    def list_subscriptions(self) -> list[MarketSubscriptionConfig]:
        payload: list[MarketSubscriptionConfig] = []
        for state in self._subscriptions.values():
            subscribers = self._subscribers_for(state)
            payload.append(
                MarketSubscriptionConfig(
                    subscription_id=state.subscription_id,
                    symbol=state.symbol,
                    sec_type=state.sec_type,
                    exchange=state.exchange,
                    currency=state.currency,
                    local_symbol=state.local_symbol,
                    enable_dom=state.enable_dom,
                    enable_ticker=state.enable_ticker,
                    enable_bars=state.enable_bars,
                    symbol_metadata={
                        "symbol": state.symbol,
                        "sec_type": state.sec_type,
                        "exchange": state.exchange,
                        "currency": state.currency,
                    },
                    stop_allowed=True,
                    dom_subscribers=[item for item in subscribers if item.stream == "dom"],
                    ticker_subscribers=[item for item in subscribers if item.stream == "ticker"],
                    bar_subscribers=[item for item in subscribers if item.stream == "bars"],
                    streams={
                        "dom": {"enabled": state.enable_dom},
                        "ticker": {"enabled": state.enable_ticker},
                        "bars": {"enabled": state.enable_bars},
                    },
                    metadata={"mode": "backtest", "source": state.source, "owner_id": state.owner_id},
                )
            )
        return payload

    def resubscribe(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "count": len(self._subscriptions),
            "updated_at": datetime.now(UTC).isoformat(),
        }

    def stop_subscription(self, request: MarketSubscriptionStopRequest) -> MarketSubscriptionStopResponse:
        state = self._resolve_subscription(request.subscription_id, request.symbol)
        if state is None:
            raise KeyError("subscription_not_found")

        if request.enable_dom is False:
            state.enable_dom = False
        if request.enable_ticker is False:
            state.enable_ticker = False
        if request.enable_bars is False:
            state.enable_bars = False

        subscribers = self._subscribers_for(state)
        return MarketSubscriptionStopResponse(
            subscription_id=state.subscription_id,
            symbol=state.symbol,
            status="stopped",
            enable_dom=state.enable_dom,
            enable_ticker=state.enable_ticker,
            enable_bars=state.enable_bars,
            subscribers=subscribers,
            dom_subscribers=[item for item in subscribers if item.stream == "dom"],
            ticker_subscribers=[item for item in subscribers if item.stream == "ticker"],
            bar_subscribers=[item for item in subscribers if item.stream == "bars"],
        )

    def latest_bar(
        self, *, subscription_id: str | None = None, symbol: str | None = None
    ) -> MarketLatestBarResponse:
        state = self._resolve_subscription(subscription_id, symbol)
        if state is None:
            raise KeyError("subscription_not_found")

        latest_bar = self._latest_bars.get(state.symbol)
        if latest_bar is not None:
            price = self._safe_float(latest_bar.get("close"), self._current_market_price(state.symbol))
            open_price = self._safe_float(latest_bar.get("open"), price)
            high = self._safe_float(latest_bar.get("high"), price)
            low = self._safe_float(latest_bar.get("low"), price)
            volume = self._safe_float(latest_bar.get("volume"), 0.0)
            timestamp = latest_bar.get("timestamp")
            if not isinstance(timestamp, datetime):
                timestamp = datetime.now(UTC)
        else:
            price = self._replay.next_price(state.symbol)
            open_price = round(price - 0.25, 4)
            high = round(price + 0.4, 4)
            low = round(max(0.01, price - 0.45), 4)
            volume = 1200.0
            timestamp = datetime.now(UTC)
        return MarketLatestBarResponse(
            status="ok",
            timestamp=timestamp,
            open=open_price,
            high=high,
            low=low,
            close=price,
            volume=volume,
            subscription_id=state.subscription_id,
            symbol=state.symbol,
            metadata={"mode": "backtest"},
        )

    def latest_dom(
        self, *, subscription_id: str | None = None, symbol: str | None = None
    ) -> MarketLatestDOMResponse:
        state = self._resolve_subscription(subscription_id, symbol)
        if state is None:
            raise KeyError("subscription_not_found")

        mid = self._current_market_price(state.symbol)
        depth = state.depth_rows
        bids = [
            {"price": round(mid - 0.25 - index * 0.25, 4), "size": 2 + index}
            for index in range(depth)
        ]
        asks = [
            {"price": round(mid + 0.25 + index * 0.25, 4), "size": 2 + index}
            for index in range(depth)
        ]
        return MarketLatestDOMResponse(
            status="ok",
            subscription_id=state.subscription_id,
            symbol=state.symbol,
            timestamp=datetime.now(UTC),
            bids=bids,
            asks=asks,
            depth=depth,
            metadata={"mode": "backtest"},
        )

    def latest_ticker(
        self, *, subscription_id: str | None = None, symbol: str | None = None
    ) -> MarketLatestTickerResponse:
        state = self._resolve_subscription(subscription_id, symbol)
        if state is None:
            raise KeyError("subscription_not_found")

        last = self._current_market_price(state.symbol)
        bid = round(last - 0.1, 4)
        ask = round(last + 0.1, 4)
        return MarketLatestTickerResponse(
            status="ok",
            subscription_id=state.subscription_id,
            symbol=state.symbol,
            timestamp=datetime.now(UTC),
            bid=bid,
            ask=ask,
            last=last,
            close=last,
            bid_size=3.0,
            ask_size=3.0,
            last_size=1.0,
            mid_price=round((bid + ask) / 2.0, 4),
            spread=round(ask - bid, 4),
            open=round(last - 0.8, 4),
            high=round(last + 0.6, 4),
            low=round(max(0.01, last - 0.9), 4),
            volume=2500.0,
            metadata={"mode": "backtest"},
        )

    def submit_order(self, request: OrderSubmissionRequest) -> OrderRecord:
        symbol = request.symbol.strip().upper()
        market_price = self._current_market_price(symbol)
        match = self._matching.match(
            side=request.side,
            quantity=request.quantity,
            order_type=request.order_type,
            market_price=market_price,
            limit_price=request.limit_price,
        )

        now = self._simulated_now() or datetime.now(UTC)
        order = OrderRecord(
            id=self._next_order_id,
            symbol=symbol,
            side=request.side,
            quantity=float(request.quantity),
            order_type=request.order_type,
            status=match.status,
            filled_quantity=match.filled_quantity,
            avg_fill_price=match.fill_price,
            account=request.account or self._settings.account_id,
            sec_type=request.sec_type,
            created_at=now,
            updated_at=now,
            strategy=request.strategy,
            strategy_name=request.strategy_name,
            rule_id=request.rule_id,
            notes=self._extract_request_extra(request, "notes"),
            order_source=self._extract_request_extra(request, "order_source"),
            decision_trace_id=self._extract_request_extra(request, "decision_trace_id"),
            sim_run_id=self._extract_request_extra(request, "sim_run_id"),
            exec_plan_id=self._extract_request_extra(request, "exec_plan_id"),
            raw_payload=self._extract_request_extra(request, "raw_payload"),
        )
        self._next_order_id += 1
        self._orders.append(order)

        if match.status == "Filled" and match.filled_quantity > 0:
            self._apply_fill(symbol=symbol, side=request.side, quantity=match.filled_quantity, price=match.fill_price)

        return order

    def list_orders(
        self,
        *,
        page: int,
        page_size: int,
        symbol: str | None = None,
        status: str | None = None,
    ) -> OrdersListResponse:
        records = list(self._orders)
        if symbol:
            needle = symbol.strip().upper()
            records = [item for item in records if item.symbol.upper() == needle]
        if status:
            token = status.strip().lower()
            records = [item for item in records if item.status.lower() == token]

        total = len(records)
        start = max(0, (page - 1) * page_size)
        end = start + page_size
        window = records[start:end]
        return OrdersListResponse(
            items=window,
            total=total,
            page=page,
            page_size=page_size,
            has_next=end < total,
        )

    def sync_orders(self) -> OrdersSyncResponse:
        return OrdersSyncResponse(
            accepted=True,
            job_id=str(uuid4()),
            started=True,
            status="running",
            received_at=datetime.now(UTC),
        )

    def positions(self) -> PositionsResponse:
        items: list[PositionRecord] = []
        now = datetime.now(UTC)
        for symbol, state in self._positions.items():
            market_price = self._current_market_price(symbol)
            unrealized = (
                (market_price - state.avg_cost)
                * state.quantity
                * self._point_value(symbol)
            )
            items.append(
                PositionRecord(
                    account=self._settings.account_id,
                    symbol=symbol,
                    sec_type="FUT",
                    exchange="SIM",
                    currency=self._settings.currency,
                    position=round(state.quantity, 6),
                    avg_cost=round(state.avg_cost, 6),
                    market_price=market_price,
                    mark_price=market_price,
                    unrealized_pnl=round(unrealized, 6),
                )
            )

        return PositionsResponse(
            account=self._settings.account_id,
            currency=self._settings.currency,
            updated_at=now,
            positions=items,
            count=len(items),
        )

    def account_summary(self) -> AccountSummaryResponse:
        positions = self.positions()
        unrealized = sum(item.unrealized_pnl or 0.0 for item in positions.positions)
        gross_position = sum(abs(item.position) for item in positions.positions)
        net_liquidation = self._settings.initial_cash + self._realized_pnl + unrealized

        fields = {
            "NetLiquidation": AccountField(value=f"{net_liquidation:.2f}", currency=self._settings.currency),
            "UnrealizedPnL": AccountField(value=f"{unrealized:.2f}", currency=self._settings.currency),
            "GrossPositionValue": AccountField(value=f"{gross_position:.2f}", currency=self._settings.currency),
        }
        metrics = {
            "net_liquidation": round(net_liquidation, 6),
            "unrealized_pnl": round(unrealized, 6),
            "gross_position_value": round(gross_position, 6),
            "cash": round(self._settings.initial_cash + self._realized_pnl, 6),
        }

        return AccountSummaryResponse(
            account=self._settings.account_id,
            currency=self._settings.currency,
            updated_at=datetime.now(UTC),
            fields=fields,
            metrics=metrics,
        )

    def subscribe_account(self) -> AccountSubscriptionStatus:
        self._account_subscription_count += 1
        return AccountSubscriptionStatus(
            status="subscribed",
            subscriptions=self._account_subscription_count,
        )

    def unsubscribe_account(self) -> AccountSubscriptionStatus:
        self._account_subscription_count = max(0, self._account_subscription_count - 1)
        return AccountSubscriptionStatus(
            status="unsubscribed",
            subscriptions=self._account_subscription_count,
        )

    async def start_backtest_run(self, request: BacktestRunRequest) -> BacktestRunSummary:
        run_id = (request.run_id or f"bt_{uuid4().hex[:12]}").strip()
        now = datetime.now(UTC)
        symbols = [item.strip().upper() for item in request.symbols if item and item.strip()]
        if not symbols:
            symbols = sorted({item.symbol for item in self._subscriptions.values()}) or ["MNQ"]

        if request.start_time is None or request.end_time is None:
            raise ValueError("start_time and end_time are required")
        timeframe = (request.timeframe or "1m").strip() or "1m"
        duplicate = self._find_recent_duplicate_run(
            request=request,
            symbols=symbols,
            timeframe=timeframe,
            now=now,
        )
        if duplicate is not None:
            LOGGER.info(
                "Reusing recent duplicate backtest request run_id=%s strategy=%s symbols=%s timeframe=%s",
                duplicate.run_id,
                request.strategy_name,
                symbols,
                timeframe,
            )
            return duplicate

        log_path = self._log_dir / f"{run_id}.jsonl"
        state = _BacktestRunState(
            run_id=run_id,
            strategy_id=request.strategy_id,
            strategy_name=request.strategy_name.strip() or "strategy",
            symbols=symbols,
            timeframe=timeframe,
            exit_profile=(request.exit_profile or "").strip().lower() or None,
            parameters=dict(request.parameters or {}),
            status="running",
            progress=0.02,
            start_time=request.start_time,
            end_time=request.end_time,
            started_at=now,
            finished_at=None,
            created_at=now,
            updated_at=now,
            order_start_index=len(self._orders),
            report={},
            trades=[],
            log_path=str(log_path),
        )
        self._runs[run_id] = state
        self._remember_recent_run_request(
            request=request,
            symbols=symbols,
            timeframe=timeframe,
            run_id=run_id,
            created_at=now,
        )
        await self._persist_run_state(state, request=request, include_details=False)
        self._update_run_state(run_id, progress=0.03, status_message="回测任务已创建，等待执行。")
        self._append_log(
            log_path,
            level="info",
            message="Backtest run created",
            context={
                "run_id": run_id,
                "strategy_name": request.strategy_name,
                "symbols": symbols,
                "timeframe": timeframe,
                "start_time": request.start_time.isoformat(),
                "end_time": request.end_time.isoformat(),
            },
        )
        self._append_run_event(
            run_id,
            stage="run",
            event_name="backtest.run.started",
            message=f"Backtest run started for {state.strategy_name}",
            payload={"symbols": symbols, "timeframe": state.timeframe, "start_date": request.start_time.date().isoformat()},
        )
        worker = threading.Thread(
            target=self._run_backtest_thread,
            kwargs={"run_id": run_id, "request": request, "log_path": log_path, "created_at": now},
            name=f"backtest-run-{run_id}",
            daemon=True,
        )
        self._run_cancel_flags[run_id] = threading.Event()
        self._run_tasks[run_id] = worker
        worker.start()
        return self._to_run_summary(state)

    def _normalize_run_request_payload(
        self,
        *,
        request: BacktestRunRequest,
        symbols: Sequence[str],
        timeframe: str,
    ) -> str:
        payload = {
            "strategy_id": request.strategy_id,
            "strategy_name": (request.strategy_name or "").strip(),
            "symbols": sorted(str(item).strip().upper() for item in symbols if str(item).strip()),
            "timeframe": timeframe,
            "start_time": request.start_time.isoformat() if request.start_time is not None else None,
            "end_time": request.end_time.isoformat() if request.end_time is not None else None,
            "exit_profile": (request.exit_profile or "").strip().lower() or None,
            "use_precomputed": bool(request.use_precomputed),
            "parameters": request.parameters or {},
        }
        return json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str)

    def _find_recent_duplicate_run(
        self,
        *,
        request: BacktestRunRequest,
        symbols: Sequence[str],
        timeframe: str,
        now: datetime,
    ) -> BacktestRunSummary | None:
        payload = self._normalize_run_request_payload(
            request=request,
            symbols=symbols,
            timeframe=timeframe,
        )
        request_key = hashlib.sha1(payload.encode("utf-8")).hexdigest()
        with self._recent_run_requests_lock:
            expired = [
                key
                for key, (created_at, _) in self._recent_run_requests.items()
                if (now - created_at).total_seconds() > 3.0
            ]
            for key in expired:
                self._recent_run_requests.pop(key, None)
            recent = self._recent_run_requests.get(request_key)
        if recent is None:
            return None
        _, existing_run_id = recent
        existing = self._runs.get(existing_run_id)
        if existing is None:
            return None
        return self._to_run_summary(existing)

    def _remember_recent_run_request(
        self,
        *,
        request: BacktestRunRequest,
        symbols: Sequence[str],
        timeframe: str,
        run_id: str,
        created_at: datetime,
    ) -> None:
        payload = self._normalize_run_request_payload(
            request=request,
            symbols=symbols,
            timeframe=timeframe,
        )
        request_key = hashlib.sha1(payload.encode("utf-8")).hexdigest()
        with self._recent_run_requests_lock:
            self._recent_run_requests[request_key] = (created_at, run_id)

    def _run_backtest_thread(
        self,
        *,
        run_id: str,
        request: BacktestRunRequest,
        log_path: Path,
        created_at: datetime,
    ) -> None:
        asyncio.run(
            self._execute_backtest_run(
                run_id=run_id,
                request=request,
                log_path=log_path,
                created_at=created_at,
            )
        )

    async def _execute_backtest_run(
        self,
        *,
        run_id: str,
        request: BacktestRunRequest,
        log_path: Path,
        created_at: datetime,
    ) -> None:
        state = self._runs.get(run_id)
        if state is None:
            return
        symbols = list(state.symbols)
        timeframe = state.timeframe
        start_order_index = len(self._orders)
        self._reset_runtime_state_for_symbols(symbols)
        try:
            self._assert_run_not_cancelled(run_id)
            self._update_run_state(run_id, progress=0.05, status_message="校验本地数据覆盖范围。")
            warmup_start = (request.start_time or datetime.now(UTC)) - timedelta(days=7)
            strategy_type = self._resolve_strategy_type(request.strategy_name)
            session = await self._build_playback_session(
                run_id=run_id,
                request=request,
                symbols=symbols,
                timeframe=timeframe,
                log_path=log_path,
            )
            precomputed_strategy_type = str(session.get("precomputed_strategy_type") or "").strip().lower() or None
            use_precomputed = precomputed_strategy_type is not None
            source_interval = str(session.get("source_interval") or (normalize_interval_token(timeframe) or "1m"))
            bars_by_symbol: dict[str, list[dict[str, Any]]] = {}
            bar_chunks_by_symbol: dict[str, list[_BarChunkRef]] = {}
            chunk_temp_dirs: list[Path] = []
            precomputed_by_symbol: dict[str, dict[str, list[dict[str, Any]]]] = {}
            for symbol in symbols:
                self._assert_run_not_cancelled(run_id)
                self._append_log(
                    log_path,
                    level="info",
                    message="Checking local availability",
                    context={
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "start_time": request.start_time.isoformat() if request.start_time else None,
                        "end_time": request.end_time.isoformat() if request.end_time else None,
                    },
                )
                await self._ensure_local_availability(
                    symbol=symbol,
                    timeframe=timeframe,
                    start=request.start_time,
                    end=request.end_time,
                )
                self._append_log(
                    log_path,
                    level="info",
                    message="Local availability ready",
                    context={
                        "symbol": symbol,
                        "timeframe": timeframe,
                    },
                )
                if use_precomputed:
                    dataset = await self._load_or_build_strategy_precomputed(
                        strategy_type=precomputed_strategy_type,
                        symbol=symbol,
                        timeframe=timeframe,
                        warmup_start=warmup_start,
                        end=request.end_time,
                        parameters=dict(request.parameters or {}),
                        log_path=log_path,
                        run_id=run_id,
                    )
                    features = list(dataset.get("features") or [])
                    if not features:
                        raise ValueError(f"{symbol} 预计算缓存中没有可用特征。")
                    precomputed_by_symbol[symbol] = dataset
                else:
                    replay_timeframe = timeframe if bool(request.use_precomputed) and not use_precomputed else source_interval
                    self._append_log(
                        log_path,
                        level="info",
                        message="Starting local bar load",
                        context={
                            "symbol": symbol,
                            "requested_timeframe": timeframe,
                            "replay_timeframe": replay_timeframe,
                            "warmup_start": warmup_start.isoformat(),
                            "end_time": request.end_time.isoformat() if request.end_time else None,
                        },
                    )
                    chunks, chunk_temp_dir = await self._prepare_bar_chunks(
                        symbol=symbol,
                        strategy_type=strategy_type,
                        timeframe=replay_timeframe,
                        start=warmup_start,
                        end=request.end_time,
                        run_id=run_id,
                        log_path=log_path,
                        use_precomputed_cache=bool(request.use_precomputed and not use_precomputed),
                    )
                    if chunk_temp_dir is not None:
                        chunk_temp_dirs.append(chunk_temp_dir)
                    if chunks:
                        bar_chunks_by_symbol[symbol] = chunks
                    else:
                        bars = await self._fetch_bars(
                            symbol=symbol,
                            timeframe=replay_timeframe,
                            start=warmup_start,
                            end=request.end_time,
                            run_id=run_id,
                            log_path=log_path,
                        )
                        if not bars:
                            raise ValueError(f"{symbol} 在请求区间内没有可用 K 线。")
                        bars_by_symbol[symbol] = bars
                    self._append_log(
                        log_path,
                        level="info",
                        message="Loaded local bars",
                        context={
                            "symbol": symbol,
                            "timeframe": replay_timeframe,
                            "requested_timeframe": timeframe,
                            "bars": (
                                sum(chunk.count for chunk in bar_chunks_by_symbol.get(symbol, []))
                                if symbol in bar_chunks_by_symbol
                                else len(bars_by_symbol.get(symbol, []))
                            ),
                            "warmup_start": warmup_start.isoformat(),
                            "end_time": request.end_time.isoformat() if request.end_time else None,
                        },
                    )
            if use_precomputed:
                total_bars = sum(
                    1
                    for dataset in precomputed_by_symbol.values()
                    for row in dataset.get("features") or []
                    if self._bar_timestamp(row) >= (request.start_time or datetime.min.replace(tzinfo=UTC))
                )
            else:
                total_bars = sum(
                    sum(chunk.count for chunk in chunks)
                    for chunks in bar_chunks_by_symbol.values()
                ) + sum(
                    1 for bars in bars_by_symbol.values()
                    for bar in bars
                    if self._bar_timestamp(bar) >= (request.start_time or datetime.min.replace(tzinfo=UTC))
                )
            self._update_run_state(
                run_id,
                total_bars=total_bars,
                status_message=f"准备回放 {total_bars} 根{'缓存' if use_precomputed else ''} K 线。",
            )
            processed = 0
            for symbol_index, symbol in enumerate(symbols, start=1):
                self._assert_run_not_cancelled(run_id)
                self._update_run_state(
                    run_id,
                    progress=min(0.88, 0.12 + ((symbol_index - 1) / max(len(symbols), 1)) * 0.7),
                    status_message=f"回放 {symbol}{' 预计算缓存' if use_precomputed else ''} 并驱动 strategy / risk。"
                )
                if use_precomputed:
                    processed = await self._replay_precomputed_strategy(
                        strategy_type=precomputed_strategy_type or "",
                        session=session,
                        run_id=run_id,
                        symbol=symbol,
                        dataset=precomputed_by_symbol[symbol],
                        start_time=request.start_time,
                        log_path=log_path,
                        processed=processed,
                        total=total_bars,
                    )
                else:
                    if symbol in bar_chunks_by_symbol:
                        processed = await self._replay_symbol_bar_chunks(
                            session=session,
                            run_id=run_id,
                            symbol=symbol,
                            chunks=bar_chunks_by_symbol[symbol],
                            start_time=request.start_time,
                            source_interval=session["source_interval"],
                            log_path=log_path,
                            processed=processed,
                            total=total_bars,
                        )
                    else:
                        bars = bars_by_symbol[symbol]
                        processed = await self._replay_symbol_bars(
                            session=session,
                            run_id=run_id,
                            symbol=symbol,
                            bars=bars,
                            start_time=request.start_time,
                            source_interval=session["source_interval"],
                            log_path=log_path,
                            processed=processed,
                            total=total_bars,
                        )

            self._update_run_state(run_id, progress=0.9, status_message="回放完成，处理剩余持仓。")
            await self._flatten_open_positions(
                run_id=run_id,
                symbols=symbols,
                strategy_name=request.strategy_name,
                log_path=log_path,
            )
            with contextlib.suppress(Exception):
                await session["runner"].stop_strategy(session["strategy_name"])

            self._update_run_state(run_id, progress=0.94, status_message="汇总成交与回测报告。")
            orders = self._orders[start_order_index:]
            trades = list(state.incremental_trades) or self._pair_orders_to_trades(orders)
            excursion_bars = (
                {symbol: list(dataset.get("bars_5m") or []) for symbol, dataset in precomputed_by_symbol.items()}
                if use_precomputed
                else bars_by_symbol
            )
            if excursion_bars:
                self._annotate_trade_excursions(trades, bars_by_symbol=excursion_bars)
            if bar_chunks_by_symbol:
                self._annotate_trade_excursions_from_chunks(trades, chunks_by_symbol=bar_chunks_by_symbol)
            report = self._build_report_from_trades(
                run_id=run_id,
                strategy_name=request.strategy_name,
                symbols=symbols,
                timeframe=timeframe,
                trades=trades,
                generated_at=created_at,
                run_events=self._run_events.get(run_id) or [],
            )
            trade_records = [trade.to_record() for trade in trades]
            report["trades"] = [item.model_dump(mode="json") for item in trade_records]

            state.report = report
            state.trades = trade_records
            state.status = "completed"
            state.progress = 1.0
            state.finished_at = datetime.now(UTC)
            state.updated_at = state.finished_at
            state.status_message = "回测已完成。"
            state.processed_bars = total_bars
            state.total_bars = total_bars
            state.live_trade_count = len(trade_records)
            with state.stream_condition:
                state.stream_version += 1
                state.stream_condition.notify_all()
            self._append_run_event(
                run_id,
                stage="run",
                event_name="backtest.run.completed",
                message="Backtest run finished",
                payload={
                    "bar_count": total_bars,
                    "return_ratio": report["summary"]["return_ratio"],
                    "max_drawdown": report["summary"]["max_drawdown"],
                    "total_orders": report["order_stats"]["total_orders"],
                    "wins": report["order_stats"]["wins"],
                    "losses": report["order_stats"]["losses"],
                },
            )
            self._append_log(
                log_path,
                level="info",
                message="Backtest run completed",
                context={
                    "run_id": run_id,
                    "trade_count": len(trade_records),
                    "win_rate": report["order_stats"]["win_rate"],
                    "ending_equity": report["summary"]["ending_equity"],
                },
            )
            try:
                await self._persist_run_state(state, request=request, include_details=True)
                self._compact_run_details(state)
                self._prune_run_order_history(run_id)
            except Exception as persist_exc:
                warning_text = f"回测已完成，但结果持久化失败: {persist_exc}"
                state.status = "completed"
                state.progress = 1.0
                state.updated_at = datetime.now(UTC)
                state.status_message = warning_text
                with state.stream_condition:
                    state.stream_version += 1
                    state.stream_condition.notify_all()
                self._append_log(
                    log_path,
                    level="warning",
                    message="Backtest completion persistence failed",
                    context={"run_id": run_id, "error": str(persist_exc)},
                )
        except Exception as exc:
            if isinstance(exc, _RunCancelled) and run_id not in self._runs:
                return
            failure_time = datetime.now(UTC)
            state.status = "failed"
            state.progress = 1.0
            state.finished_at = failure_time
            state.updated_at = failure_time
            state.status_message = str(exc)
            with state.stream_condition:
                state.stream_version += 1
                state.stream_condition.notify_all()
            self._append_run_event(
                run_id,
                stage="run",
                event_name="backtest.run.failed",
                level="error",
                message="Backtest run failed",
                payload={"error": str(exc)},
            )
            self._append_log(
                log_path,
                level="error",
                message="Backtest run failed",
                context={"run_id": run_id, "error": str(exc)},
            )
            await self._persist_run_state(state, request=request, include_details=True)
        finally:
            for temp_dir in locals().get("chunk_temp_dirs", []):
                with contextlib.suppress(Exception):
                    shutil.rmtree(temp_dir, ignore_errors=True)
            self._set_simulated_time(None)
            if "session" in locals():
                engine = session.get("risk_db_engine")
                if engine is not None:
                    with contextlib.suppress(Exception):
                        await engine.dispose()
            self._run_tasks.pop(run_id, None)
            self._run_cancel_flags.pop(run_id, None)

    async def _build_playback_session(
        self,
        *,
        run_id: str,
        request: BacktestRunRequest,
        symbols: list[str],
        timeframe: str,
        log_path: Path,
    ) -> dict[str, Any]:
        strategy_type = self._resolve_strategy_type(request.strategy_name)
        source_interval = normalize_interval_token(timeframe) or "1m"
        if source_interval not in {"1m", "1h", "1d", "1w", "1mo", "1y"}:
            source_interval = "1m"
        strategy_settings = replace(
            StrategyServiceSettings(),
            orders_service_base_url="http://backtest.local",
            account_service_base_url="http://backtest.local",
            risk_service_base_url="http://risk.local",
            service_registry_enabled=False,
            service_discovery_enabled=False,
            cors_enabled=False,
        )
        risk_settings = replace(
            RiskServiceSettings(),
            service_registry_enabled=False,
            service_discovery_enabled=False,
            sim_service_enabled=False,
            sim_service_dry_run=False,
        )
        state_store = RiskStateStore()
        risk_service = RiskService(risk_settings, state_store=state_store)
        risk_db_engine = None
        risk_repository = None
        if self._settings.mariadb_url:
            try:
                risk_db_engine = create_async_engine(DatabaseSettings(dsn=self._settings.mariadb_url))
                risk_repository = RiskRuleRepository(create_session_factory(risk_db_engine))
                await self._ensure_risk_rules_schema(risk_repository)
            except Exception:
                self._append_log(
                    log_path,
                    level="warning",
                    message="Failed to initialize persisted risk rules for backtest",
                    context={"mariadb_url": self._settings.mariadb_url},
                )
        orders_adapter = _BacktestOrdersAdapter(
            self,
            state_store,
            run_id=run_id,
            log_path=log_path,
        )
        account_adapter = _BacktestAccountAdapter(self)
        risk_adapter = _BacktestRiskAdapter(
            risk_service,
            self,
            run_id=run_id,
            log_path=log_path,
            orders_adapter=orders_adapter,
        )
        await risk_service.startup()
        registry = StrategyRegistry()
        for template in discover_strategy_templates(strategy_settings.strategy_package):
            identifier = getattr(template, "strategy_type", None)
            if not identifier:
                continue
            with contextlib.suppress(Exception):
                registry.register(template, identifier=identifier)
        for template, identifier in (
            (MeanReversionStrategy, "mean_reversion"),
            (OpeningRangeBreakoutStrategy, "orb_fvg"),
            (BRRStrategy, "brr"),
            (FiveMinuteMomentumStrategy, "momentum"),
            (DynamicORBStrategy, "dynamic_orb_breakout"),
            (BuyTheDipStrategy, "buy_the_dip"),
        ):
            if registry.get_template(identifier) is None:
                with contextlib.suppress(Exception):
                    registry.register(template, identifier=identifier)
        resources = StrategyServiceResources(
            registry=registry,
            orders_client=orders_adapter,
            account_client=account_adapter,
            risk_client=risk_adapter,
            pubsub_channel=_BacktestPubSub(),
        )
        resources.initialise(strategy_settings)
        resources.shared_dependencies["pubsub"] = resources.pubsub_channel
        for template, identifier in (
            (MeanReversionStrategy, "mean_reversion"),
            (OpeningRangeBreakoutStrategy, "orb_fvg"),
            (BRRStrategy, "brr"),
            (FiveMinuteMomentumStrategy, "momentum"),
            (DynamicORBStrategy, "dynamic_orb_breakout"),
            (BuyTheDipStrategy, "buy_the_dip"),
        ):
            if resources.registry.get_template(identifier) is None:
                with contextlib.suppress(Exception):
                    resources.registry.register(template, identifier=identifier)
        async def _risk_evaluator(strategy_key: Any, submission: Any) -> Any:
            raw_payload = {}
            if hasattr(submission, "raw_payload") and isinstance(submission.raw_payload, Mapping):
                raw_payload = dict(submission.raw_payload)
            current_position = self._positions.get(str(submission.symbol).upper(), _PositionState()).quantity
            decision = await risk_service.evaluate_order(
                OrderEvaluationContext(
                    symbol=submission.symbol,
                    side=_coerce_order_side(getattr(submission, "side", None)),
                    quantity=float(submission.quantity),
                    current_position=float(current_position),
                    account_equity=float(self.account_summary().metrics.get("net_liquidation") or 0.0),
                )
            )
            return SimpleNamespace(
                permitted=decision.permitted,
                reason=decision.reason,
                events=decision.events,
                raw_payload=raw_payload,
            )
        resources.shared_dependencies["risk_evaluator"] = _risk_evaluator
        if resources.order_executor is not None:
            resources.order_executor._risk_evaluator = _risk_evaluator

        strategy_title = f"{run_id}_{strategy_type}"
        resolved_strategy_id = await self._resolve_persisted_strategy_id(
            strategy_id=request.strategy_id,
            strategy_type=strategy_type,
            symbol=symbols[0],
        )
        persisted_parameters = await self._load_persisted_strategy_parameters(
            strategy_type=strategy_type,
            symbol=symbols[0],
        )
        persisted_risk_settings = await self._load_persisted_strategy_risk_settings(
            strategy_id=resolved_strategy_id,
        )
        parameters = dict(persisted_parameters)
        parameters.update(dict(request.parameters or {}))
        parameters = self._normalize_trade_quantity_parameters(parameters)
        parameters = self._apply_requested_exit_profile(
            parameters=parameters,
            exit_profile=request.exit_profile,
        )
        state = self._runs.get(run_id)
        if state is not None:
            state.exit_profile = (request.exit_profile or "").strip().lower() or None
        # Backtest request selection must win over persisted strategy defaults.
        # Otherwise a strategy copied from another live symbol can replay bars for
        # one symbol while still trading against the stale persisted symbol.
        parameters["symbol"] = symbols[0]
        parameters["primary_symbol"] = symbols[0]
        if strategy_type == "brr":
            parameters["entry_timeframe"] = timeframe
        else:
            parameters["interval"] = timeframe
        if state is not None:
            state.parameters = dict(parameters)
        config = StrategyConfigModel(
            id=resolved_strategy_id or 1,
            strategy_type=strategy_type,
            title=strategy_title,
            description=request.strategy_name,
            enabled=True,
            parameters=parameters,
            primary_symbol=symbols[0],
        )
        strategy = registry.create_instance(config)
        setattr(strategy, "runtime_mode", "backtest")
        setattr(strategy, "identifier", strategy_title)
        explicit_trade_quantity = self._safe_float(parameters.get("trade_quantity"))
        if explicit_trade_quantity is not None and explicit_trade_quantity > 0:
            setattr(strategy, "_force_trade_quantity", max(1, int(explicit_trade_quantity)))
        if hasattr(strategy, "allow_history_replay_orders"):
            setattr(strategy, "allow_history_replay_orders", True)
        if hasattr(strategy, "_history_replay_in_progress"):
            setattr(strategy, "_history_replay_in_progress", False)
        session_clock = {"timestamp": 0.0}
        if hasattr(strategy, "_monotonic_now"):
            setattr(strategy, "_monotonic_now", lambda: float(session_clock["timestamp"]))
        if hasattr(strategy, "_wall_clock_now"):
            setattr(strategy, "_wall_clock_now", lambda: float(session_clock["timestamp"]))
        for attr, value in (
            ("_cooldown_until", 0.0),
            ("_last_signal_monotonic", 0.0),
            ("_last_signal_wall", None),
        ):
            if hasattr(strategy, attr):
                setattr(strategy, attr, value)
        resources.manager.register(strategy, auto_start=False)
        resources._strategy_configs[strategy.name] = config
        resources._index_strategy_config(config)
        resources._record_strategy_identity(strategy.name, config.id)
        resources._refresh_risk_symbol_index()
        max_position = self._resolve_max_position_limit(
            parameters=parameters,
            persisted_risk_settings=persisted_risk_settings,
        )
        allow_add_ons = self._resolve_allow_add_ons(
            parameters=parameters,
            persisted_risk_settings=persisted_risk_settings,
            max_position=max_position,
        )
        max_trade_quantity = self._resolve_max_trade_quantity(
            parameters=parameters,
            persisted_risk_settings=persisted_risk_settings,
            max_position=max_position,
        )
        if resources.risk_manager is not None:
            strategy_key = getattr(strategy, "identifier", None) or strategy.name
            resources.risk_manager.register_strategy(
                StrategyRiskConfig(
                    strategy_id=strategy_key,
                    max_position=max_position,
                    max_trade_quantity=max_trade_quantity,
                    allow_add_ons=allow_add_ons,
                    suppress_unset_loss_warning=True,
                )
            )
            orders_adapter._strategy_identifier = strategy_key
            orders_adapter._strategy_risk_manager = resources.risk_manager
            with contextlib.suppress(Exception):
                normalized_key = resources.risk_manager._normalise_id(strategy_key)
                state = resources.risk_manager._state.get(normalized_key)
                if state is not None:
                    state.loss_threshold_unset_warned = True
        if hasattr(strategy, "allow_pyramiding"):
            setattr(strategy, "allow_pyramiding", bool(allow_add_ons))
        if hasattr(strategy, "forbid_pyramiding"):
            setattr(strategy, "forbid_pyramiding", not bool(allow_add_ons))
        await self._configure_exit_rules(
            risk_service=risk_service,
            symbol=symbols[0],
            timeframe=timeframe,
            exit_profile=request.exit_profile,
            parameters=parameters,
        )
        await self._configure_order_risk_rules(
            risk_service=risk_service,
            symbol=symbols[0],
            parameters=parameters,
            persisted_risk_settings=persisted_risk_settings,
            risk_repository=risk_repository,
        )
        runner = resources.create_runner()
        playback = StrategyPlaybackEngine(
            resources.manager,
            runner,
            performance_service=resources.performance_service,
        )
        source_interval, precomputed_strategy_type = self._resolve_backtest_replay_mode(
            strategy=strategy,
            strategy_type=strategy_type,
            timeframe=timeframe,
            use_precomputed_requested=bool(request.use_precomputed),
        )
        self._append_log(
            log_path,
            level="info",
            message="Playback session ready",
            context={
                "strategy_type": strategy_type,
                "strategy_title": strategy_title,
                "source_interval": source_interval,
                "precomputed_strategy_type": precomputed_strategy_type,
                "exit_profile": request.exit_profile,
                "parameters": parameters,
            },
        )
        return {
            "resources": resources,
            "risk_service": risk_service,
            "state_store": state_store,
            "risk_adapter": risk_adapter,
            "orders_adapter": orders_adapter,
            "runner": runner,
            "playback": playback,
            "strategy_name": strategy_title,
            "source_interval": source_interval,
            "precomputed_strategy_type": precomputed_strategy_type,
            "requires_atr": (request.exit_profile or "").strip().lower() in {"atr", "trail_atr", "trailing_atr"},
            "atr_buffer": {symbol: [] for symbol in symbols},
            "start_time": request.start_time,
            "timeframe": timeframe,
            "session_clock": session_clock,
            "risk_db_engine": risk_db_engine,
        }

    async def _configure_exit_rules(
        self,
        *,
        risk_service: RiskService,
        symbol: str,
        timeframe: str,
        exit_profile: str | None,
        parameters: Mapping[str, Any],
    ) -> None:
        profile = (exit_profile or "fixed").strip().lower()
        rr_ratio = max(0.1, self._safe_float(parameters.get("rr_ratio"), 2.0))
        risk_amount = max(0.01, self._safe_float(parameters.get("risk_amount"), 40.0))
        atr_mult = max(0.1, self._safe_float(parameters.get("atr_mult"), 2.0))
        template_settings: dict[str, Any]
        rule_notes: dict[str, Any] = {
            "template_id": f"{symbol}:template:{profile}",
            "strategy_signal_exit_enabled": True,
            "dom_signal_exit_enabled": True,
            "candle_signal_exit_enabled": True,
            "reverse_signal_policy": "close_only",
            "reverse_signal_confirm_ticks": 1,
            "reverse_signal_cooldown_seconds": 0.0,
            "reverse_signal_min_hold_seconds": 0.0,
            "reverse_signal_window_seconds": 0.0,
        }
        if profile == "atr":
            template_settings = {
                "exit_mode": "atr",
                "atr_timeframe": timeframe,
                "stop_loss_mode": "atr",
                "take_profit_mode": "rr",
                "stop_loss_offset": atr_mult,
                "take_profit_offset": rr_ratio,
            }
        elif profile == "trail_atr":
            template_settings = {
                "exit_mode": "trail_atr",
                "atr_timeframe": timeframe,
                "stop_loss_mode": "atr",
                "take_profit_mode": "rr",
                "stop_loss_offset": atr_mult,
                "take_profit_offset": rr_ratio,
                "trailing_enabled": True,
                "trailing_offset": atr_mult,
            }
        else:
            template_settings = {
                "exit_mode": "fixed_rr",
                "atr_timeframe": timeframe,
                "stop_loss_mode": "offset",
                "take_profit_mode": "rr",
                "stop_loss_offset": risk_amount,
                "take_profit_offset": rr_ratio,
            }
        template_rule = RiskRule(
            id=rule_notes["template_id"],
            symbol=symbol,
            enabled=True,
            rule_type="exit_template",
            notes=f"exit_config: {json.dumps(template_settings, ensure_ascii=True)}",
        )
        exit_rule = RiskRule(
            id=f"{symbol}:strategy_exit",
            symbol=symbol,
            enabled=True,
            loss_limit=LossLimit(max_unrealized=1_000_000.0),
            rule_type="strategy_exit",
            notes=f"exit_config: {json.dumps(rule_notes, ensure_ascii=True)}",
        )
        await risk_service.upsert_rule(template_rule)
        await risk_service.upsert_rule(exit_rule)

    @classmethod
    def _apply_requested_exit_profile(
        cls,
        *,
        parameters: Mapping[str, Any],
        exit_profile: str | None,
    ) -> dict[str, Any]:
        merged = dict(parameters)
        existing = merged.get("exit_config")
        exit_config = dict(existing) if isinstance(existing, Mapping) else {}
        profile = (exit_profile or "fixed").strip().lower()

        rr_ratio = merged.get("rr_ratio", exit_config.get("rr_ratio"))
        risk_amount = merged.get("risk_amount", exit_config.get("risk_amount"))
        atr_length = merged.get("atr_length", exit_config.get("atr_length"))
        atr_multiplier = merged.get("atr_multiplier", merged.get("atr_mult", exit_config.get("atr_multiplier")))
        trailing_multiplier = merged.get(
            "trailing_multiplier",
            merged.get("atr_trailing_multiplier", exit_config.get("trailing_multiplier")),
        )

        if rr_ratio is not None:
            exit_config["rr_ratio"] = max(0.1, cls._safe_float(rr_ratio, 2.0))
            merged["rr_ratio"] = exit_config["rr_ratio"]
        if risk_amount is not None:
            exit_config["risk_amount"] = max(0.01, cls._safe_float(risk_amount, 40.0))
            merged["risk_amount"] = exit_config["risk_amount"]
        if atr_length is not None:
            exit_config["atr_length"] = max(1, int(cls._safe_float(atr_length, 14.0)))
            merged["atr_length"] = exit_config["atr_length"]
        if atr_multiplier is not None:
            exit_config["atr_multiplier"] = max(0.1, cls._safe_float(atr_multiplier, 2.0))
            merged["atr_multiplier"] = exit_config["atr_multiplier"]
        if trailing_multiplier is not None:
            exit_config["trailing_multiplier"] = max(0.1, cls._safe_float(trailing_multiplier, 1.5))
            merged["trailing_multiplier"] = exit_config["trailing_multiplier"]

        if profile == "atr":
            exit_config["mode"] = ExitMode.ATR.value
        elif profile == "trail_atr":
            exit_config["mode"] = ExitMode.TRAILING_ATR.value
        else:
            exit_config["mode"] = ExitMode.FIXED_RR.value

        merged["exit_config"] = exit_config
        return merged

    async def _configure_order_risk_rules(
        self,
        *,
        risk_service: RiskService,
        symbol: str,
        parameters: Mapping[str, Any],
        persisted_risk_settings: Mapping[str, Any] | None = None,
        risk_repository: RiskRuleRepository | None = None,
    ) -> None:
        loaded_rules = False
        if risk_repository is not None:
            persisted_rules = await self._load_persisted_risk_rules(
                repository=risk_repository,
                symbol=symbol,
            )
            if persisted_rules:
                loaded_rules = True
                for rule in persisted_rules:
                    risk_service.engine.upsert_rule(rule)

        max_position = self._resolve_max_position_limit(
            parameters=parameters,
            persisted_risk_settings=persisted_risk_settings,
        )
        if max_position is None or max_position <= 0:
            return

        updated = False
        for existing in list(risk_service.engine.list_rules()):
            if not existing.matches(symbol):
                continue
            if existing.position_limit is None:
                continue
            position_limit = PositionLimit(
                max_net=max_position,
                max_long=max_position,
                max_short=max_position,
            )
            risk_service.engine.upsert_rule(
                dataclass_replace(existing, position_limit=position_limit)
            )
            updated = True
        if updated:
            return

        risk_service.engine.upsert_rule(
            RiskRule(
                id=f"{symbol}:backtest_position_limit",
                symbol=symbol,
                enabled=True,
                position_limit=PositionLimit(
                    max_net=max_position,
                    max_long=max_position,
                    max_short=max_position,
                ),
                rule_type="backtest_position_limit",
                notes=(
                    f"backtest_risk: {json.dumps({'max_position': max_position}, ensure_ascii=True)}"
                ),
            )
        )

    async def _load_persisted_risk_rules(
        self,
        *,
        repository: RiskRuleRepository,
        symbol: str,
    ) -> list[RiskRule]:
        rules = await repository.list_rules()
        resolved: list[RiskRule] = []
        for rule in rules:
            if not rule.enabled:
                continue
            if rule.symbol is None or rule.matches(symbol):
                resolved.append(rule)
        return resolved

    async def _ensure_risk_rules_schema(self, repository: RiskRuleRepository) -> None:
        await repository.execute(
            """
            CREATE TABLE IF NOT EXISTS risk_rules (
                id INTEGER PRIMARY KEY AUTO_INCREMENT,
                symbol VARCHAR(64) NULL,
                enabled TINYINT(1) NOT NULL DEFAULT 1,
                position_limit TEXT NULL,
                loss_limit TEXT NULL,
                stop_loss_offset DOUBLE NULL,
                take_profit_offset DOUBLE NULL,
                stop_loss_price DOUBLE NULL,
                take_profit_price DOUBLE NULL,
                max_loss_percent DOUBLE NULL,
                max_time_span INTEGER NULL,
                trailing_stop TEXT NULL,
                auto_trailing TINYINT(1) NOT NULL DEFAULT 0,
                atr_params TEXT NULL,
                atr_day_percentage DOUBLE NULL,
                session_decay DOUBLE NULL,
                rule_type VARCHAR(64) NOT NULL DEFAULT 'fixed',
                min_adx DOUBLE NULL,
                max_adx DOUBLE NULL,
                min_atr_ratio DOUBLE NULL,
                max_atr_ratio DOUBLE NULL,
                max_bullish_fractals INTEGER NULL,
                max_bearish_fractals INTEGER NULL,
                notes TEXT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            )
            """.strip()
        )

    async def _replay_symbol_bars(
        self,
        *,
        session: Mapping[str, Any],
        run_id: str,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
        start_time: datetime | None,
        source_interval: str,
        log_path: Path,
        processed: int,
        total: int,
    ) -> int:
        runner = session["runner"]
        strategy_name = session["strategy_name"]
        risk_service: RiskService = session["risk_service"]
        state_store: RiskStateStore = session["state_store"]
        atr_buffer: list[dict[str, Any]] = session["atr_buffer"][symbol]
        requires_atr = bool(session.get("requires_atr"))
        session_clock: dict[str, float] | None = session.get("session_clock")
        strategy = None
        with contextlib.suppress(Exception):
            strategy = runner._manager.get(strategy_name)
        if strategy is not None and not getattr(strategy, "active", False):
            runner._manager.start(strategy_name, ignore_schedule=True)
        for bar in bars:
            self._assert_run_not_cancelled(run_id)
            timestamp = self._bar_timestamp(bar)
            if session_clock is not None:
                session_clock["timestamp"] = timestamp.timestamp()
            self._set_simulated_time(timestamp)
            is_warmup = timestamp < (start_time or timestamp)
            self._update_market_snapshot(symbol, bar)
            await state_store.update_price(
                {
                    "symbol": symbol,
                    "last": bar.get("close"),
                    "close": bar.get("close"),
                    "bid": bar.get("close"),
                    "ask": bar.get("close"),
                    "timestamp": timestamp,
                }
            )
            atr_value = None
            if requires_atr:
                atr_buffer.append(dict(bar))
                if len(atr_buffer) > 256:
                    del atr_buffer[:-256]
                atr_value = await state_store.update_atr_from_bars(
                    symbol,
                    atr_buffer[-64:],
                    source_timeframe=source_interval,
                    target_timeframe=session["timeframe"],
                    lookback=14,
                )
            candle_payload = {
                "symbol": symbol,
                "timestamp": timestamp,
                "start": timestamp,
                "end": self._interval_end(timestamp, source_interval),
                "open": self._safe_float(bar.get("open")),
                "high": self._safe_float(bar.get("high")),
                "low": self._safe_float(bar.get("low")),
                "close": self._safe_float(bar.get("close")),
                "volume": self._safe_float(bar.get("volume")),
                "interval": source_interval,
                "timeframe": source_interval,
                "is_closed": True,
                "is_snapshot": is_warmup,
            }
            event_payload = {
                "type": "bar",
                "stream": "bar",
                "symbol": symbol,
                "interval": source_interval,
                "timeframe": source_interval,
                "is_snapshot": is_warmup,
                "bar": candle_payload,
            }
            if strategy is not None:
                result = strategy.on_market_event(dict(event_payload))
                if asyncio.iscoroutine(result):
                    await result
            else:
                await runner.dispatch_market_event(
                    strategy_name,
                    event_payload,
                )
            if is_warmup:
                continue
            if strategy is not None:
                orders = await strategy.generate_orders()
                if orders:
                    for handler in list(getattr(runner, "_order_handlers", [])):
                        await handler(strategy, list(orders))
                    self._sync_strategy_position_state(strategy, symbol)
            await self._update_risk_position_state(risk_service, state_store, symbol, atr_value=atr_value)
            if strategy is not None:
                self._sync_strategy_position_state(strategy, symbol)
            processed += 1
            if processed == 1 or processed % 250 == 0 or processed >= total:
                progress = 0.12 + (processed / max(total, 1)) * 0.76
                self._update_run_state(
                    run_id,
                    progress=min(0.88, progress),
                    processed_bars=processed,
                    total_bars=total,
                    current_bar_time=timestamp,
                    status_message=f"已回放 {processed}/{total} 根 K 线。",
                )
            self._capture_memory_profile(run_id, log_path, processed=processed, total=total)
        self._set_simulated_time(None)
        self._append_log(
            log_path,
            level="info",
            message="Symbol playback finished",
            context={"symbol": symbol, "processed": processed, "total": total},
        )
        strategy = None
        with contextlib.suppress(Exception):
            strategy = runner._manager.get(strategy_name)
        if strategy is not None:
            self._append_log(
                log_path,
                level="info",
                message="Strategy state after playback",
                context={
                    "symbol": symbol,
                    "history_5m": len(getattr(strategy, "_history", {}).get("5m", []))
                    if isinstance(getattr(strategy, "_history", None), Mapping)
                    else None,
                    "history_1h": len(getattr(strategy, "_history", {}).get("1h", []))
                    if isinstance(getattr(strategy, "_history", None), Mapping)
                    else None,
                    "hourly_bias": getattr(strategy, "_hourly_bias_value", None),
                    "last_order_block": getattr(strategy, "_last_order_block", None),
                    "last_signal_bar": (
                        getattr(strategy, "_last_signal_bar", None).isoformat()
                        if isinstance(getattr(strategy, "_last_signal_bar", None), datetime)
                        else None
                    ),
                    "last_exit_time": (
                        getattr(strategy, "_last_exit_time", None).isoformat()
                        if isinstance(getattr(strategy, "_last_exit_time", None), datetime)
                        else None
                    ),
                },
            )
        return processed

    async def _replay_symbol_bar_chunks(
        self,
        *,
        session: Mapping[str, Any],
        run_id: str,
        symbol: str,
        chunks: Sequence[_BarChunkRef],
        start_time: datetime | None,
        source_interval: str,
        log_path: Path,
        processed: int,
        total: int,
    ) -> int:
        for chunk in chunks:
            with chunk.path.open("rb") as handle:
                bars = pickle.load(handle)
            processed = await self._replay_symbol_bars(
                session=session,
                run_id=run_id,
                symbol=symbol,
                bars=bars,
                start_time=start_time,
                source_interval=source_interval,
                log_path=log_path,
                processed=processed,
                total=total,
            )
        return processed

    def _sync_strategy_position_state(self, strategy: Any, symbol: str) -> None:
        state = self._positions.get(str(symbol).strip().upper())
        quantity = float(state.quantity) if state is not None else 0.0
        avg_cost = float(state.avg_cost) if state is not None else 0.0
        if hasattr(strategy, "_position"):
            setattr(strategy, "_position", quantity)
        if hasattr(strategy, "_entry_price"):
            setattr(strategy, "_entry_price", avg_cost if abs(quantity) > 1e-9 else None)
        if abs(quantity) > 1e-9 and hasattr(strategy, "_active_exit_entry_price"):
            stored_entry = getattr(strategy, "_active_exit_entry_price", None)
            try:
                stored_entry_value = float(stored_entry) if stored_entry is not None else None
            except (TypeError, ValueError):
                stored_entry_value = None
            if stored_entry_value is not None and not math.isclose(stored_entry_value, avg_cost, abs_tol=1e-9):
                delta = avg_cost - stored_entry_value
                stop_loss = getattr(strategy, "_active_stop_loss", None)
                take_profit = getattr(strategy, "_active_take_profit", None)
                if stop_loss is not None:
                    try:
                        setattr(strategy, "_active_stop_loss", float(stop_loss) + delta)
                    except (TypeError, ValueError):
                        pass
                if take_profit is not None:
                    try:
                        setattr(strategy, "_active_take_profit", float(take_profit) + delta)
                    except (TypeError, ValueError):
                        pass
                setattr(strategy, "_active_exit_entry_price", avg_cost)
        elif hasattr(strategy, "_active_exit_entry_price"):
            with contextlib.suppress(Exception):
                setattr(strategy, "_active_exit_entry_price", None)

    async def _update_risk_position_state(
        self,
        risk_service: RiskService,
        state_store: RiskStateStore,
        symbol: str,
        *,
        atr_value: float | None = None,
    ) -> None:
        positions_payload = self.positions().model_dump(mode="json")
        await state_store.update_positions(positions_payload)
        await state_store.update_account_prices(positions_payload)
        position = next((item for item in positions_payload.get("positions", []) if item.get("symbol") == symbol), None)
        if not position:
            return
        quantity = self._safe_float(position.get("position"))
        if abs(quantity) < 1e-9:
            return
        market_price = self._safe_float(position.get("market_price"))
        unrealized = self._safe_float(position.get("unrealized_pnl"))
        await risk_service.evaluate_position(
            PositionRiskContext(
                symbol=symbol,
                quantity=quantity,
                avg_cost=self._safe_float(position.get("avg_cost")),
                market_price=market_price,
                unrealized_pnl=unrealized,
                account_equity=float(self.account_summary().metrics.get("net_liquidation") or 0.0),
                atr_value=atr_value,
            )
        )

    async def _flatten_open_positions(
        self,
        *,
        run_id: str,
        symbols: Sequence[str],
        strategy_name: str,
        log_path: Path,
    ) -> None:
        run_state = self._runs.get(run_id)
        flatten_time = None
        if run_state is not None:
            flatten_time = run_state.current_bar_time or run_state.end_time
        previous_time = self._simulated_now()
        try:
            if flatten_time is not None:
                self._set_simulated_time(flatten_time)
            for symbol in symbols:
                state = self._positions.get(symbol)
                if state is None or abs(state.quantity) < 1e-9:
                    continue
                side = "SELL" if state.quantity > 0 else "BUY"
                quantity = abs(state.quantity)
                self.submit_order(
                    OrderSubmissionRequest.model_validate(
                        {
                            "symbol": symbol,
                            "side": side,
                            "quantity": quantity,
                            "order_type": "MKT",
                            "strategy_name": strategy_name,
                            "notes": "end_of_backtest",
                            "order_source": "backtest",
                        }
                    )
                )
                self._append_run_event(
                    run_id,
                    stage="risk",
                    event_name="backtest.force_flattened",
                    message=f"{symbol} remaining position flattened at end of backtest",
                    payload={"symbol": symbol, "quantity": quantity, "side": side},
                )
                self._append_log(
                    log_path,
                    level="info",
                    message="Flattened remaining position",
                    context={"symbol": symbol, "quantity": quantity, "side": side},
                )
        finally:
            self._set_simulated_time(previous_time)

    def _accumulate_trade_from_order(
        self,
        state: _BacktestRunState,
        order: OrderRecord,
    ) -> None:
        self._apply_order_to_trade_episodes(
            open_positions=state.incremental_open_lots,
            trades=state.incremental_trades,
            order=order,
        )

    def _pair_orders_to_trades(self, orders: Sequence[OrderRecord]) -> list[_ClosedTrade]:
        open_lots: dict[str, list[dict[str, Any]]] = {}
        trades: list[_ClosedTrade] = []
        for order in orders:
            self._apply_order_to_trade_episodes(
                open_positions=open_lots,
                trades=trades,
                order=order,
            )
        trades.sort(key=lambda item: item.exit_time)
        return trades

    def _apply_order_to_trade_episodes(
        self,
        *,
        open_positions: dict[str, list[dict[str, Any]]],
        trades: list[_ClosedTrade],
        order: OrderRecord,
    ) -> None:
        if str(order.status).lower() != "filled":
            return
        quantity = self._safe_float(order.filled_quantity or order.quantity)
        if quantity <= 0:
            return
        symbol = str(order.symbol).upper()
        execution_price = self._safe_float(order.avg_fill_price)
        execution_time = order.updated_at
        signed_qty = quantity if str(order.side).upper() in {"BUY", "BOT"} else -quantity
        episodes = open_positions.setdefault(symbol, [])
        episode = episodes[0] if episodes else None
        if episode is None or abs(float(episode.get("size") or 0.0)) <= 1e-9:
            open_positions[symbol] = [
                {
                    "size": signed_qty,
                    "entry_price": execution_price,
                    "entry_time": execution_time,
                    "max_abs_position": abs(signed_qty),
                }
            ]
            return

        current_size = float(episode.get("size") or 0.0)
        if current_size * signed_qty > 0:
            total_qty = abs(current_size) + abs(signed_qty)
            weighted_cost = (
                (abs(current_size) * self._safe_float(episode.get("entry_price")))
                + (abs(signed_qty) * execution_price)
            )
            episode["size"] = current_size + signed_qty
            episode["entry_price"] = weighted_cost / max(total_qty, 1e-9)
            episode["max_abs_position"] = max(
                self._safe_float(episode.get("max_abs_position"), abs(current_size)),
                abs(float(episode["size"])),
            )
            if not episode.get("entry_time"):
                episode["entry_time"] = execution_time
            return

        close_qty = min(abs(current_size), abs(signed_qty))
        direction = 1.0 if current_size > 0 else -1.0
        pnl = (
            (execution_price - self._safe_float(episode.get("entry_price")))
            * close_qty
            * self._point_value(symbol)
            * direction
        )
        trades.append(
            _ClosedTrade(
                symbol=symbol,
                entry_time=episode.get("entry_time") or execution_time,
                exit_time=execution_time,
                entry_price=self._safe_float(episode.get("entry_price")),
                exit_price=execution_price,
                side="LONG" if direction > 0 else "SHORT",
                position=self._safe_float(episode.get("max_abs_position"), close_qty),
                quantity=close_qty,
                pnl=round(pnl, 2),
                exit_reason=self._infer_exit_reason(order),
            )
        )
        remaining = current_size + signed_qty
        if abs(remaining) <= 1e-9:
            open_positions[symbol] = []
            return
        if current_size * remaining < 0:
            open_positions[symbol] = [
                {
                    "size": remaining,
                    "entry_price": execution_price,
                    "entry_time": execution_time,
                    "max_abs_position": abs(remaining),
                }
            ]
            return
        episode["size"] = remaining

    def _annotate_trade_excursions(
        self,
        trades: Sequence[_ClosedTrade],
        *,
        bars_by_symbol: Mapping[str, Sequence[Mapping[str, Any]]],
    ) -> None:
        for trade in trades:
            bars = bars_by_symbol.get(trade.symbol) or []
            if not bars:
                continue
            min_low = None
            max_high = None
            for candle in bars:
                candle_end = self._bar_timestamp(candle)
                if candle_end is None:
                    continue
                if candle_end < trade.entry_time or candle_end > trade.exit_time:
                    continue
                high = float(candle.get("high") or candle.get("open") or 0.0)
                low = float(candle.get("low") or candle.get("open") or 0.0)
                if min_low is None or low < min_low:
                    min_low = low
                if max_high is None or high > max_high:
                    max_high = high
            if min_low is None or max_high is None:
                continue
            if str(trade.side).upper() == "SHORT":
                trade.mae = max(0.0, round(max_high - trade.entry_price, 4))
                trade.mfe = max(0.0, round(trade.entry_price - min_low, 4))
            else:
                trade.mae = max(0.0, round(trade.entry_price - min_low, 4))
                trade.mfe = max(0.0, round(max_high - trade.entry_price, 4))

    def _annotate_trade_excursions_from_chunks(
        self,
        trades: Sequence[_ClosedTrade],
        *,
        chunks_by_symbol: Mapping[str, Sequence[_BarChunkRef]],
    ) -> None:
        trades_by_symbol: dict[str, list[_ClosedTrade]] = {}
        for trade in trades:
            trades_by_symbol.setdefault(trade.symbol, []).append(trade)
        for symbol, symbol_trades in trades_by_symbol.items():
            chunks = chunks_by_symbol.get(symbol) or []
            if not chunks:
                continue
            extrema: dict[int, dict[str, float]] = {}
            for chunk in chunks:
                with chunk.path.open("rb") as handle:
                    bars = pickle.load(handle)
                for candle in bars:
                    candle_end = self._bar_timestamp(candle)
                    high = float(candle.get("high") or candle.get("open") or 0.0)
                    low = float(candle.get("low") or candle.get("open") or 0.0)
                    for index, trade in enumerate(symbol_trades):
                        if candle_end < trade.entry_time or candle_end > trade.exit_time:
                            continue
                        bucket = extrema.setdefault(index, {"min_low": low, "max_high": high})
                        bucket["min_low"] = min(bucket["min_low"], low)
                        bucket["max_high"] = max(bucket["max_high"], high)
            for index, trade in enumerate(symbol_trades):
                bucket = extrema.get(index)
                if not bucket:
                    continue
                min_low = bucket["min_low"]
                max_high = bucket["max_high"]
                if str(trade.side).upper() == "SHORT":
                    trade.mae = max(0.0, round(max_high - trade.entry_price, 4))
                    trade.mfe = max(0.0, round(trade.entry_price - min_low, 4))
                else:
                    trade.mae = max(0.0, round(trade.entry_price - min_low, 4))
                    trade.mfe = max(0.0, round(max_high - trade.entry_price, 4))

    def _build_report_from_trades(
        self,
        *,
        run_id: str,
        strategy_name: str,
        symbols: list[str],
        timeframe: str,
        trades: list[_ClosedTrade],
        generated_at: datetime,
        run_events: Sequence[BacktestRunEvent],
    ) -> dict[str, Any]:
        initial_cash = float(self._settings.initial_cash)
        equity_curve, max_drawdown = self._build_closed_trade_curve(trades, initial_cash=initial_cash)
        metrics = self._summarize_trade_metrics(
            trades,
            initial_cash=initial_cash,
            max_drawdown=max_drawdown,
            start_time=min((trade.entry_time for trade in trades), default=None),
            end_time=max((trade.exit_time for trade in trades), default=None),
        )
        total_orders = sum(1 for event in run_events if event.stage in {"strategy", "risk"} and "order" in event.event_name)
        event_rows = []
        for event in run_events:
            event_rows.append(
                {
                    "timestamp": event.timestamp.isoformat(),
                    "stage": event.stage,
                    "event_name": event.event_name,
                    "level": event.level,
                    "message": event.message,
                    "data": dict(event.payload or {}),
                }
            )
        return {
            "run_id": run_id,
            "strategy_name": strategy_name,
            "symbols": symbols,
            "timeframe": timeframe,
            "generated_at": generated_at,
            "summary": {
                "initial_cash": initial_cash,
                "ending_equity": metrics["ending_equity"],
                "return_ratio": metrics["return_ratio"],
                "max_drawdown": metrics["max_drawdown_ratio"],
                "max_drawdown_amount": metrics["max_drawdown_amount"],
                "gross_profit": metrics["gross_profit"],
                "gross_loss": metrics["gross_loss"],
                "total_pnl": metrics["total_pnl"],
                "avg_pnl": metrics["avg_pnl"],
                "profit_factor": metrics["profit_factor"],
                "trade_count": metrics["trade_count"],
                "win_count": metrics["win_count"],
                "loss_count": metrics["loss_count"],
                "avg_holding_seconds": metrics["avg_holding_seconds"],
                "avg_daily_trades": metrics["avg_daily_trades"],
                "avg_position_size": metrics["avg_position_size"],
                "median_position_size": metrics["median_position_size"],
                "sharpe_ratio": metrics["sharpe_ratio"],
            },
            "order_stats": {
                "total_signals": len(trades),
                "total_orders": total_orders or len(trades) * 2,
                "filled_orders": len(trades) * 2,
                "wins": metrics["win_count"],
                "losses": metrics["loss_count"],
                "win_rate": metrics["win_rate"],
            },
            "risk_stats": {
                "blocked_by_risk": sum(1 for event in run_events if event.event_name.endswith("block_order")),
                "avg_holding_seconds": int(metrics["avg_holding_seconds"]),
            },
            "conversion_stats": {
                "signal_to_order_conversion": 1.0 if trades else 0.0,
            },
            "pnl_curve": equity_curve,
            "events": event_rows,
        }

    def _build_closed_trade_curve(
        self,
        trades: Sequence[_ClosedTrade],
        *,
        initial_cash: float,
    ) -> tuple[list[dict[str, Any]], float]:
        equity = initial_cash
        peak = initial_cash
        max_drawdown = 0.0
        curve: list[dict[str, Any]] = []
        daily: dict[str, float] = {}
        for index, trade in enumerate(sorted(trades, key=lambda item: item.exit_time), start=1):
            equity = round(equity + trade.pnl, 2)
            peak = max(peak, equity)
            drawdown = round(peak - equity, 2)
            max_drawdown = max(max_drawdown, drawdown)
            date_key = trade.exit_time.date().isoformat()
            daily[date_key] = round(daily.get(date_key, 0.0) + trade.pnl, 2)
            curve.append(
                {
                    "step": index,
                    "timestamp": trade.exit_time.isoformat(),
                    "date": date_key,
                    "equity": equity,
                    "pnl": round(equity - initial_cash, 2),
                    "trade_pnl": round(trade.pnl, 2),
                    "daily_pnl": daily[date_key],
                    "drawdown": drawdown,
                }
            )
        return curve, max_drawdown

    @staticmethod
    def _bar_timestamp(bar: Mapping[str, Any]) -> datetime:
        timestamp = bar.get("timestamp") or bar.get("start") or bar.get("end")
        if isinstance(timestamp, datetime):
            if timestamp.tzinfo is None:
                return timestamp.replace(tzinfo=UTC)
            return timestamp.astimezone(UTC)
        value = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @staticmethod
    def _interval_end(start: datetime, interval: str) -> datetime:
        try:
            spec = resolve_interval_spec(interval)
        except ValueError:
            return start
        return start + spec.duration

    def _reset_runtime_state_for_symbols(self, symbols: Sequence[str]) -> None:
        for symbol in symbols:
            token = str(symbol).strip().upper()
            self._positions.pop(token, None)
            self._market_prices.pop(token, None)
            self._latest_bars.pop(token, None)

    @staticmethod
    def _infer_exit_reason(order: OrderRecord) -> str:
        raw_payload = getattr(order, "raw_payload", None)
        if isinstance(raw_payload, Mapping):
            metadata = raw_payload.get("metadata")
            if isinstance(metadata, Mapping):
                for key in ("exit_reason", "reason", "exit_intent"):
                    value = metadata.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
            for key in ("reason", "exit_intent"):
                value = raw_payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        notes = getattr(order, "notes", None)
        if isinstance(notes, str) and notes.strip():
            token = notes.strip()
            if "|" in token:
                primary = token.split("|", 1)[0].strip()
                if primary:
                    return primary
            return token
        return "unknown"

    async def _run_strategy_replay(
        self,
        *,
        run_id: str,
        symbol: str,
        strategy_name: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        exit_profile: str | None,
        parameters: dict[str, Any],
        log_path: Path,
    ) -> tuple[list[_SyntheticTrade], int, int]:
        root_dir = Path(__file__).resolve().parents[2]
        script_path = root_dir / "scripts" / "run" / "simulate_strategies.py"
        strategy_type = self._resolve_strategy_type(strategy_name)
        command = [
            sys.executable,
            str(script_path),
            "--symbol",
            symbol,
            "--intervals",
            timeframe,
            "--start",
            self._format_cli_timestamp(start),
            "--end",
            self._format_cli_timestamp(end),
            "--market-data-url",
            self._market_data_base_url or "http://127.0.0.1:8102",
            "--data-root",
            str(Path(self._settings.market_data_root).resolve()),
            "--strategy",
            strategy_type,
            "--replay",
            "--local-data-only",
            "--no-load-db-params",
        ]
        self._extend_command_with_exit_args(command, exit_profile=exit_profile, parameters=parameters)
        self._append_log(
            log_path,
            level="info",
            message="Launching replay script",
            context={
                "symbol": symbol,
                "strategy_type": strategy_type,
                "command": " ".join(shlex.quote(part) for part in command),
            },
        )

        with tempfile.TemporaryDirectory(prefix=f"{run_id}_{symbol}_", dir=self._log_dir) as temp_dir:
            env = os.environ.copy()
            existing_pythonpath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{root_dir}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(root_dir)
            )
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=temp_dir,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await process.communicate()
            output = stdout.decode("utf-8", errors="replace")
            self._append_process_output(log_path, symbol=symbol, output=output)
            if process.returncode != 0:
                raise ValueError(
                    f"Replay script failed for {symbol} ({strategy_type}), exit code {process.returncode}."
                )
            report = self._load_generated_report(Path(temp_dir))
        trades = self._trades_from_script_report(report)
        trade_count = len(trades)
        return trades, trade_count, 0

    async def _prepare_bar_chunks(
        self,
        *,
        symbol: str,
        strategy_type: str | None = None,
        timeframe: str,
        start: datetime,
        end: datetime,
        run_id: str | None = None,
        log_path: Path | None = None,
        use_precomputed_cache: bool = False,
    ) -> tuple[list[_BarChunkRef], Path | None]:
        normalized = normalize_interval_token(timeframe) or "1m"
        source_interval = normalized if normalized in {"1m", "1h", "1d", "1w", "1mo", "1y"} else "1m"
        source_timeframe = f"bar_{source_interval}"
        entries = await self._market_data_indexer.get_ranges(symbol, source_timeframe, refresh=False)
        if log_path is not None:
            self._append_log(
                log_path,
                level="info",
                message="Resolved local bar files",
                context={
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "source_timeframe": source_timeframe,
                    "entries": len(entries),
                },
            )
        filtered_entries = [
            entry
            for entry in entries
            if not ((start and entry.end and entry.end < start) or (end and entry.start and entry.start > end))
        ]
        if log_path is not None:
            self._append_log(
                log_path,
                level="info",
                message="Filtered local bar files",
                context={
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "source_timeframe": source_timeframe,
                    "entries": len(filtered_entries),
                },
            )
        if not filtered_entries:
            return [], None

        temp_dir: Path
        cleanup_dir: Path | None
        if use_precomputed_cache:
            cache_dir = self._feature_cache_root / (strategy_type or "generic") / symbol.upper() / "bar_chunks"
            cache_dir.mkdir(parents=True, exist_ok=True)
            token = self._cache_token(symbol.upper(), source_interval, normalized, start.isoformat(), end.isoformat())
            temp_dir = cache_dir / token
            manifest_path = temp_dir / "manifest.json"
            if manifest_path.exists():
                with manifest_path.open("r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                chunks: list[_BarChunkRef] = []
                for item in payload if isinstance(payload, list) else []:
                    if not isinstance(item, Mapping):
                        continue
                    chunk_path = item.get("chunk_path")
                    count = item.get("count")
                    if not chunk_path:
                        continue
                    chunks.append(_BarChunkRef(path=Path(str(chunk_path)), count=max(0, int(count or 0))))
                if chunks:
                    if log_path is not None:
                        self._append_log(
                            log_path,
                            level="info",
                            message="Loaded precomputed bar cache",
                            context={
                                "symbol": symbol,
                                "strategy_type": strategy_type,
                                "timeframe": normalized,
                                "chunks": len(chunks),
                                "cache_dir": str(temp_dir),
                            },
                        )
                    return chunks, None
            if temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            temp_dir.mkdir(parents=True, exist_ok=True)
            cleanup_dir = None
        else:
            temp_dir = Path(tempfile.mkdtemp(prefix="backtest-bars-"))
            cleanup_dir = temp_dir
        command = [
            sys.executable,
            "-m",
            "src.backtest_service.bar_loader_helper",
            "--data-root",
            str(Path(self._settings.market_data_root).resolve()),
            "--symbol",
            symbol,
            "--source-interval",
            source_interval,
            "--target-interval",
            normalized,
            "--start",
            start.isoformat(),
            "--end",
            end.isoformat(),
            "--output-dir",
            str(temp_dir),
        ]
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(Path(__file__).resolve().parents[2]),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert process.stdout is not None
        while True:
            raw_line = await process.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                if log_path is not None:
                    self._append_log(
                        log_path,
                        level="warning",
                        message="Local bar loader output",
                        context={"symbol": symbol, "line": line},
                    )
                continue
            if payload.get("event") != "chunk":
                continue
            index = int(payload.get("file_index") or 0)
            total_entries = int(payload.get("file_total") or len(filtered_entries) or 1)
            if run_id:
                self._update_run_state(
                    run_id,
                    progress=0.05,
                    status_message=f"加载本地K线 {index}/{total_entries} 文件。",
                )
            if log_path is not None:
                self._append_log(
                    log_path,
                    level="info",
                    message="Loaded local bar chunk",
                    context={
                        "symbol": symbol,
                        "file_index": index,
                        "file_total": total_entries,
                        "path": payload.get("path"),
                        "records": payload.get("records"),
                        "aggregated_records": payload.get("aggregated_records"),
                    },
                )
        returncode = await process.wait()
        if returncode != 0:
            raise DataUnavailableError(
                f"Failed to load local bars for {symbol} {normalized}",
                reason="local_loader_failed",
                hint=f"helper_exit_code={returncode}",
            )
        manifest_path = temp_dir / "manifest.json"
        if not manifest_path.exists():
            raise DataUnavailableError(
                f"Failed to load local bars for {symbol} {normalized}",
                reason="local_manifest_missing",
                hint="bar loader helper did not produce manifest.json",
            )
        with manifest_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        chunks: list[_BarChunkRef] = []
        for item in payload if isinstance(payload, list) else []:
            if not isinstance(item, Mapping):
                continue
            chunk_path = item.get("chunk_path")
            count = item.get("count")
            if not chunk_path:
                continue
            chunks.append(_BarChunkRef(path=Path(str(chunk_path)), count=max(0, int(count or 0))))
        if use_precomputed_cache and log_path is not None:
            self._append_log(
                log_path,
                level="info",
                message="Built precomputed bar cache",
                context={
                    "symbol": symbol,
                    "strategy_type": strategy_type,
                    "timeframe": normalized,
                    "chunks": len(chunks),
                    "cache_dir": str(temp_dir),
                },
            )
        return chunks, cleanup_dir

    async def _fetch_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        run_id: str | None = None,
        log_path: Path | None = None,
    ) -> list[dict[str, Any]]:
        normalized = normalize_interval_token(timeframe) or "1m"
        source_interval = normalized if normalized in {"1m", "1h", "1d", "1w", "1mo", "1y"} else "1m"
        source_timeframe = f"bar_{source_interval}"
        try:
            entries = await self._market_data_indexer.get_ranges(symbol, source_timeframe, refresh=False)
            if log_path is not None:
                self._append_log(
                    log_path,
                    level="info",
                    message="Resolved local bar files",
                    context={
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "source_timeframe": source_timeframe,
                        "entries": len(entries),
                    },
                )
            filtered_entries = [
                entry
                for entry in entries
                if not ((start and entry.end and entry.end < start) or (end and entry.start and entry.start > end))
            ]
            if log_path is not None:
                self._append_log(
                    log_path,
                    level="info",
                    message="Filtered local bar files",
                    context={
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "source_timeframe": source_timeframe,
                        "entries": len(filtered_entries),
                    },
                )
            if filtered_entries:
                loaded_records = await self._load_bars_from_entries(
                    entries=filtered_entries,
                    symbol=symbol,
                    normalized_interval=normalized,
                    source_interval=source_interval,
                    start=start,
                    end=end,
                    run_id=run_id,
                    log_path=log_path,
                )
                if loaded_records:
                    return loaded_records
            if log_path is not None:
                self._append_log(
                    log_path,
                    level="info",
                    message="Falling back to provider bar load",
                    context={
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "source_timeframe": source_timeframe,
                    },
                )
            local_items = await self._market_data_provider.fetch_bars(
                symbol=symbol,
                timeframe=source_timeframe,
                start=start,
                end=end,
            )
            if local_items:
                if source_interval != normalized:
                    return self._aggregate_bars(local_items, interval=normalized, symbol=symbol)
                return [item for item in local_items if isinstance(item, dict)]
        except DataUnavailableError as exc:
            raise DataUnavailableError(
                f"Missing local bars for {symbol} {timeframe}",
                reason=exc.reason,
                hint=exc.hint,
            ) from exc
        except Exception as exc:
            raise DataUnavailableError(
                f"Failed to load local bars for {symbol} {timeframe}",
                reason="local_read_failed",
                hint=str(exc),
            ) from exc

        raise DataUnavailableError(
            f"Missing local bars for {symbol} {timeframe}",
            reason="dataset_empty",
            hint="Run backfill to populate local parquet data before running backtest.",
        )

    async def _load_bars_from_entries(
        self,
        *,
        entries: Sequence[IndexedFile],
        symbol: str,
        normalized_interval: str,
        source_interval: str,
        start: datetime,
        end: datetime,
        run_id: str | None,
        log_path: Path | None,
    ) -> list[dict[str, Any]]:
        with tempfile.TemporaryDirectory(prefix="backtest-bars-") as temp_dir:
            command = [
                sys.executable,
                "-m",
                "src.backtest_service.bar_loader_helper",
                "--data-root",
                str(Path(self._settings.market_data_root).resolve()),
                "--symbol",
                symbol,
                "--source-interval",
                source_interval,
                "--target-interval",
                normalized_interval,
                "--start",
                start.isoformat(),
                "--end",
                end.isoformat(),
                "--output-dir",
                temp_dir,
            ]
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(Path(__file__).resolve().parents[2]),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            assert process.stdout is not None
            while True:
                raw_line = await process.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    if log_path is not None:
                        self._append_log(
                            log_path,
                            level="warning",
                            message="Local bar loader output",
                            context={"symbol": symbol, "line": line},
                        )
                    continue
                if payload.get("event") != "chunk":
                    continue
                index = int(payload.get("file_index") or 0)
                total_entries = int(payload.get("file_total") or len(entries) or 1)
                if run_id:
                    self._update_run_state(
                        run_id,
                        progress=0.05,
                        status_message=f"加载本地K线 {index}/{total_entries} 文件。",
                    )
                if log_path is not None:
                    self._append_log(
                        log_path,
                        level="info",
                        message="Loaded local bar chunk",
                        context={
                            "symbol": symbol,
                            "file_index": index,
                            "file_total": total_entries,
                            "path": payload.get("path"),
                            "records": payload.get("records"),
                            "aggregated_records": payload.get("aggregated_records"),
                        },
                    )
            returncode = await process.wait()
            if returncode != 0:
                raise DataUnavailableError(
                    f"Failed to load local bars for {symbol} {normalized_interval}",
                    reason="local_loader_failed",
                    hint=f"helper_exit_code={returncode}",
                )
            manifest_path = Path(temp_dir) / "manifest.json"
            if not manifest_path.exists():
                return []
            with manifest_path.open("r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            loaded: list[dict[str, Any]] = []
            for item in manifest if isinstance(manifest, list) else []:
                if not isinstance(item, Mapping) or not item.get("chunk_path"):
                    continue
                with Path(str(item["chunk_path"])).open("rb") as chunk_handle:
                    batch = pickle.load(chunk_handle)
                loaded.extend(entry for entry in batch if isinstance(entry, dict))
            return loaded

    async def _ensure_local_availability(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> None:
        source_timeframe = self.resolve_source_timeframe(timeframe)
        availability = await self._market_data_indexer.query_availability(
            symbol=symbol,
            data_type=source_timeframe,
            refresh=False,
        )
        if availability.get("status") != "ready":
            raise DataUnavailableError(
                f"Missing local bars for {symbol} {timeframe}",
                reason="dataset_missing",
                hint="Run backfill to populate local parquet data before running backtest.",
            )
        available_start_raw = availability.get("start")
        available_end_raw = availability.get("end")
        if not available_start_raw or not available_end_raw:
            raise DataUnavailableError(
                f"Missing local bars for {symbol} {timeframe}",
                reason="dataset_empty",
                hint="Run backfill to populate local parquet data before running backtest.",
            )
        available_start = datetime.fromisoformat(str(available_start_raw).replace("Z", "+00:00"))
        available_end = datetime.fromisoformat(str(available_end_raw).replace("Z", "+00:00"))
        if available_start.tzinfo is None:
            available_start = available_start.replace(tzinfo=UTC)
        if available_end.tzinfo is None:
            available_end = available_end.replace(tzinfo=UTC)
        buffer = timedelta(hours=48)
        if available_start > start + buffer or available_end < end - buffer:
            raise DataUnavailableError(
                f"Missing local bars for {symbol} {timeframe}",
                reason="coverage_incomplete",
                hint=(
                    f"Local range is {available_start.isoformat()} -> {available_end.isoformat()}, "
                    f"requested {start.isoformat()} -> {end.isoformat()}."
                ),
            )

    def _aggregate_bars(
        self,
        records: list[dict[str, Any]],
        *,
        interval: str,
        symbol: str,
    ) -> list[dict[str, Any]]:
        try:
            spec = resolve_interval_spec(interval)
        except ValueError:
            return records
        aggregated = aggregate_records(
            records,
            symbol=symbol,
            interval=spec.duration,
            timestamp_getter=lambda record: record.get("timestamp"),
        )
        for bucket in aggregated:
            bucket["interval"] = interval
        return aggregated

    @staticmethod
    def _resolve_backtest_replay_mode(
        *,
        strategy: Any,
        strategy_type: str,
        timeframe: str,
        use_precomputed_requested: bool,
    ) -> tuple[str, str | None]:
        normalized_timeframe = normalize_interval_token(timeframe) or "1m"
        default_source_interval = normalized_timeframe
        if default_source_interval not in {"1m", "1h", "1d", "1w", "1mo", "1y"}:
            default_source_interval = "1m"

        precomputed_strategy_type = (
            strategy_type if use_precomputed_requested and strategy_type in {"momentum", "buy_the_dip"} else None
        )
        if precomputed_strategy_type == "momentum":
            return "5m", precomputed_strategy_type

        # For non-momentum strategies, the "use precomputed" toggle means replaying
        # the requested timeframe directly and allowing the backtest layer to cache
        # those aggregated bars on disk. This keeps the visible bar count aligned
        # with the selected timeframe and avoids re-aggregating 1m source bars on
        # every repeated run.
        if precomputed_strategy_type is not None:
            return normalized_timeframe, precomputed_strategy_type

        resolver = getattr(strategy, "_resolve_subscription_intervals", None)
        if callable(resolver):
            with contextlib.suppress(Exception):
                intervals = list(resolver() or [])
                if intervals:
                    candidate = normalize_interval_token(intervals[0]) or intervals[0]
                    if candidate in {"1m", "1h", "1d", "1w", "1mo", "1y"}:
                        return candidate, None
        return default_source_interval, None

    def list_runs(self) -> list[BacktestRunSummary]:
        runs = [self._to_run_summary(item) for item in self._runs.values()]
        runs.sort(key=lambda item: item.created_at, reverse=True)
        return runs

    def get_run(self, run_id: str) -> BacktestRunSummary:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
        return self._to_run_summary(state)

    def get_run_progress_payload(self, run_id: str) -> dict[str, Any]:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
        summary = self._to_run_summary(state).model_dump(mode="json")
        recent_logs: list[dict[str, Any]] = []
        if state.log_path:
            path = Path(state.log_path)
            if path.exists():
                try:
                    with path.open("r", encoding="utf-8") as handle:
                        for raw in handle.readlines()[-12:]:
                            raw = raw.strip()
                            if not raw:
                                continue
                            with contextlib.suppress(json.JSONDecodeError):
                                recent_logs.append(json.loads(raw))
                except OSError:
                    recent_logs = []
        return {
            "run": summary,
            "processed_bars": state.processed_bars,
            "total_bars": state.total_bars,
            "progress_ratio": state.progress,
            "current_bar_time": state.current_bar_time.isoformat() if state.current_bar_time else None,
            "live_trade_count": state.live_trade_count,
            "messages": list(state.progress_messages[-12:]),
            "recent_logs": recent_logs[-12:],
        }

    async def wait_for_run_stream_update(
        self,
        run_id: str,
        *,
        last_version: int,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")

        def _wait() -> int:
            with state.stream_condition:
                if state.stream_version > last_version:
                    return state.stream_version
                state.stream_condition.wait(timeout=timeout)
                return state.stream_version

        version = await asyncio.to_thread(_wait)
        payload = self.get_run_progress_payload(run_id)
        payload["stream_version"] = version
        return payload

    def delete_run(self, run_id: str) -> None:
        cancel_flag = self._run_cancel_flags.get(run_id)
        if cancel_flag is not None:
            cancel_flag.set()
        state = self._runs.pop(run_id, None)
        self._run_tasks.pop(run_id, None)
        self._run_events.pop(run_id, None)
        self._prune_run_order_history(run_id)
        if self._persistence_repository is not None:
            with contextlib.suppress(Exception):
                self._run_background_coro(self._delete_persisted_run(run_id))
        if state is None:
            return
        if state.log_path:
            with contextlib.suppress(OSError):
                Path(state.log_path).unlink()

    def _assert_run_not_cancelled(self, run_id: str) -> None:
        cancel_flag = self._run_cancel_flags.get(run_id)
        if cancel_flag is not None and cancel_flag.is_set():
            raise _RunCancelled(f"Backtest run {run_id} was cancelled")

    def _prune_run_order_history(self, run_id: str) -> None:
        prefix = f"{run_id}_"
        self._orders = [
            order
            for order in self._orders
            if str(getattr(order, "sim_run_id", "") or "").strip() != run_id
            and not str(getattr(order, "strategy_name", "") or "").startswith(prefix)
        ]

    def _compact_run_details(self, state: _BacktestRunState) -> None:
        report = dict(state.report or {})
        state.report = {
            "generated_at": report.get("generated_at"),
            "summary": dict(report.get("summary") or {}),
            "order_stats": dict(report.get("order_stats") or {}),
            "risk_stats": dict(report.get("risk_stats") or {}),
            "conversion_stats": dict(report.get("conversion_stats") or {}),
        }
        state.trades = []
        state.progress_messages = []
        self._run_events.pop(state.run_id, None)
        state.details_loaded = False

    def _capture_memory_profile(self, run_id: str, log_path: Path, *, processed: int, total: int) -> None:
        if processed <= 0 or (processed % 10000 != 0 and processed != total):
            return
        rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        current_bytes = peak_bytes = 0
        top_allocations: list[str] = []
        if tracemalloc.is_tracing():
            current_bytes, peak_bytes = tracemalloc.get_traced_memory()
            for stat in tracemalloc.take_snapshot().statistics("lineno")[:5]:
                top_allocations.append(str(stat))
        self._append_log(
            log_path,
            level="info",
            message="Backtest memory profile",
            context={
                "run_id": run_id,
                "processed": processed,
                "total": total,
                "rss_mb": round(rss_mb, 2),
                "tracemalloc_current_mb": round(current_bytes / (1024 * 1024), 2),
                "tracemalloc_peak_mb": round(peak_bytes / (1024 * 1024), 2),
                "gc_counts": list(gc.get_count()),
                "orders_cached": len(self._orders),
                "runs_cached": len(self._runs),
                "top_allocations": top_allocations,
            },
        )

    async def _ensure_run_details_loaded(self, run_id: str) -> _BacktestRunState:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
        if state.details_loaded:
            return state
        async with self._temporary_repository() as repository:
            if repository is None:
                return state
            row = await repository.fetch_one(
                """
                SELECT report_json, trades_json, events_json, progress_messages_json
                FROM backtest_runs
                WHERE run_id = ?
                """,
                (run_id,),
            )
        if not row:
            return state
        report_payload = self._decode_json(row.get("report_json"), default={})
        if isinstance(report_payload, Mapping):
            state.report = dict(report_payload)
        trades: list[BacktestTradeRecord] = []
        for item in self._decode_json(row.get("trades_json"), default=[]):
            with contextlib.suppress(Exception):
                trades.append(BacktestTradeRecord.model_validate(item))
        state.trades = trades
        state.progress_messages = list(self._decode_json(row.get("progress_messages_json"), default=[]))
        self._run_events[run_id] = self._decode_run_events(row.get("events_json"))
        state.details_loaded = True
        return state

    async def get_run_events(self, run_id: str) -> list[BacktestRunEvent]:
        await self._ensure_run_details_loaded(run_id)
        if run_id not in self._runs:
            raise KeyError("run_not_found")
        items = list(self._run_events.get(run_id, []))
        items.sort(key=lambda item: item.timestamp)
        return items

    async def get_run_trades(self, run_id: str) -> BacktestRunTradesResponse:
        state = await self._ensure_run_details_loaded(run_id)
        items = sorted(state.trades, key=lambda item: item.entry_time)
        return BacktestRunTradesResponse(run_id=run_id, items=items, total=len(items))

    def get_run_logs(self, run_id: str) -> BacktestRunLogsResponse:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
        cutoff = datetime.now(UTC) - timedelta(days=self._settings.log_retention_days)
        items: list[BacktestLogEntry] = []
        if state.log_path:
            path = Path(state.log_path)
            if path.exists():
                with path.open("r", encoding="utf-8") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            payload = json.loads(line)
                            timestamp = datetime.fromisoformat(payload["timestamp"])
                        except Exception:
                            continue
                        if timestamp.tzinfo is None:
                            timestamp = timestamp.replace(tzinfo=UTC)
                        if timestamp < cutoff:
                            continue
                        items.append(
                            BacktestLogEntry(
                                timestamp=timestamp,
                                level=str(payload.get("level") or "info"),
                                message=str(payload.get("message") or ""),
                                context=payload.get("context") or {},
                            )
                        )
        items.sort(key=lambda item: item.timestamp)
        return BacktestRunLogsResponse(run_id=run_id, items=items, total=len(items))

    async def get_report(self, run_id: str) -> BacktestReportResponse:
        state = await self._ensure_run_details_loaded(run_id)
        report = dict(state.report or {})
        return BacktestReportResponse(
            run_id=state.run_id,
            strategy_name=state.strategy_name,
            symbols=list(state.symbols),
            timeframe=state.timeframe,
            status=state.status,
            generated_at=report.get("generated_at") or state.updated_at,
            summary=dict(report.get("summary") or {}),
            pnl_curve=list(report.get("pnl_curve") or []),
            order_stats=dict(report.get("order_stats") or {}),
            risk_stats=dict(report.get("risk_stats") or {}),
            conversion_stats=dict(report.get("conversion_stats") or {}),
            trades=list(state.trades),
        )

    def compare_reports(self, run_ids: list[str]) -> BacktestCompareResponse:
        items: list[BacktestCompareEntry] = []
        best_run_id: str | None = None
        best_return: float | None = None
        for run_id in run_ids:
            state = self._runs.get(run_id)
            if state is None:
                continue
            report = state.report or {}
            summary = report.get("summary") or {}
            order_stats = report.get("order_stats") or {}
            conversion = report.get("conversion_stats") or {}
            entry = BacktestCompareEntry(
                run_id=run_id,
                strategy_name=state.strategy_name,
                return_ratio=float(summary.get("return_ratio") or 0.0),
                max_drawdown=float(summary.get("max_drawdown") or 0.0),
                win_rate=float(order_stats.get("win_rate") or 0.0),
                total_orders=int(order_stats.get("total_orders") or 0),
                total_signals=int(order_stats.get("total_signals") or 0),
                signal_to_order_conversion=float(
                    conversion.get("signal_to_order_conversion") or 0.0
                ),
            )
            items.append(entry)
            if best_return is None or entry.return_ratio > best_return:
                best_return = entry.return_ratio
                best_run_id = run_id
        return BacktestCompareResponse(items=items, best_run_id=best_run_id)

    def _normalize_bars(self, bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for item in bars:
            timestamp_raw = item.get("timestamp") or item.get("time") or item.get("start")
            if not timestamp_raw:
                continue
            try:
                timestamp = datetime.fromisoformat(str(timestamp_raw).replace("Z", "+00:00"))
            except ValueError:
                continue
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            open_price = self._safe_float(item.get("open"))
            close_price = self._safe_float(item.get("close"), open_price)
            high_price = self._safe_float(item.get("high"), max(open_price, close_price))
            low_price = self._safe_float(item.get("low"), min(open_price, close_price))
            normalized.append(
                {
                    "timestamp": timestamp,
                    "open": open_price,
                    "high": high_price,
                    "low": low_price,
                    "close": close_price,
                    "volume": self._safe_float(item.get("volume"), 0.0),
                }
            )
        normalized.sort(key=lambda entry: entry["timestamp"])
        return normalized

    def _resolve_strategy_type(self, strategy_name: str) -> str:
        token = str(strategy_name or "").strip().lower()
        aliases = {
            "mean reversion": "mean_reversion",
            "mean_reversion": "mean_reversion",
            "orb fvg": "orb_fvg",
            "orb_fvg": "orb_fvg",
            "brr": "brr",
            "momentum": "momentum",
            "dynamic orb": "dynamic_orb_breakout",
            "dynamic_orb": "dynamic_orb_breakout",
            "dynamic_orb_breakout": "dynamic_orb_breakout",
            "buy the dip": "buy_the_dip",
            "buythedip": "buy_the_dip",
            "buy_the_dip": "buy_the_dip",
        }
        resolved = aliases.get(token)
        if resolved:
            return resolved
        normalized = token.replace("-", "_").replace(" ", "_")
        if normalized in {
            "mean_reversion",
            "orb_fvg",
            "brr",
            "momentum",
            "dynamic_orb_breakout",
            "buy_the_dip",
        }:
            return normalized
        raise ValueError(f"Unsupported strategy for replay: {strategy_name}")

    async def _load_persisted_strategy_parameters(
        self,
        *,
        strategy_type: str,
        symbol: str | None,
    ) -> dict[str, Any]:
        selected = await self._select_persisted_strategy_record(
            strategy_type=strategy_type,
            symbol=symbol,
        )
        if selected is None:
            return {}
        return dict(getattr(selected, "parameters", {}) or {})

    async def _resolve_persisted_strategy_id(
        self,
        *,
        strategy_id: int | None,
        strategy_type: str,
        symbol: str | None,
    ) -> int | None:
        if strategy_id is not None:
            return int(strategy_id)
        selected = await self._select_persisted_strategy_record(
            strategy_type=strategy_type,
            symbol=symbol,
        )
        if selected is None:
            return None
        try:
            return int(getattr(selected, "id", 0) or 0) or None
        except (TypeError, ValueError):
            return None

    async def _select_persisted_strategy_record(
        self,
        *,
        strategy_type: str,
        symbol: str | None,
    ) -> Any | None:
        dsn = self._settings.mariadb_url
        target_type = str(strategy_type or "").strip()
        if not dsn or not target_type:
            return None
        aliases = {target_type}
        if target_type == "momentum":
            aliases.add("five_minute_momentum")
        elif target_type == "five_minute_momentum":
            aliases.add("momentum")
        symbol_token = (str(symbol).strip().upper() if symbol else None)
        engine = None
        try:
            engine = create_async_engine(DatabaseSettings(dsn=dsn))
            repository = StrategyRepository(create_session_factory(engine))
            records = await repository.list()
        except Exception:
            return None
        try:
            candidates = [
                record
                for record in records
                if (getattr(record, "strategy_type", "") or "").strip() in aliases
            ]
            if not candidates:
                return None

            def _candidate_score(record: Any) -> tuple[int, int, float, int]:
                parameters = dict(getattr(record, "parameters", {}) or {})
                primary_symbol = (
                    getattr(record, "primary_symbol", None)
                    or parameters.get("symbol")
                    or parameters.get("primary_symbol")
                )
                primary_token = str(primary_symbol).strip().upper() if primary_symbol else None
                if symbol_token and primary_token == symbol_token:
                    symbol_score = 2
                elif primary_token is None:
                    symbol_score = 1
                else:
                    symbol_score = 0
                enabled_score = 1 if bool(getattr(record, "enabled", False)) else 0
                updated_at = getattr(record, "updated_at", None)
                updated_score = updated_at.timestamp() if isinstance(updated_at, datetime) else 0.0
                record_id = int(getattr(record, "id", 0) or 0)
                return enabled_score, symbol_score, updated_score, record_id

            return max(candidates, key=_candidate_score)
        finally:
            if engine is not None:
                with contextlib.suppress(Exception):
                    await engine.dispose()

    async def _load_persisted_strategy_risk_settings(
        self,
        *,
        strategy_id: int | None,
    ) -> dict[str, Any]:
        dsn = self._settings.mariadb_url
        if not dsn or strategy_id is None:
            return {}
        engine = None
        try:
            engine = create_async_engine(DatabaseSettings(dsn=dsn))
            repository = StrategyRiskSettingsRepository(create_session_factory(engine))
            settings = await repository.get(strategy_id)
        except Exception:
            return {}
        try:
            if settings is None:
                return {}
            return {
                "max_position": getattr(settings, "max_position", None),
                "forbid_pyramiding": getattr(settings, "forbid_pyramiding", None),
                "loss_threshold": getattr(settings, "loss_threshold", None),
                "loss_duration_minutes": getattr(settings, "loss_duration_minutes", None),
                "notify_on_breach": getattr(settings, "notify_on_breach", None),
            }
        finally:
            if engine is not None:
                with contextlib.suppress(Exception):
                    await engine.dispose()

    @classmethod
    def _normalize_trade_quantity_parameters(
        cls,
        parameters: Mapping[str, Any],
    ) -> dict[str, Any]:
        merged = dict(parameters)
        trade_quantity = merged.get("trade_quantity")
        if trade_quantity is None:
            return merged
        numeric = cls._safe_float(trade_quantity)
        if numeric is None or numeric <= 0:
            return merged
        quantity = max(1.0, numeric)
        merged["trade_quantity"] = quantity
        merged["default_quantity"] = quantity
        merged["max_quantity"] = quantity
        merged["max_trade_quantity"] = quantity
        return merged

    @classmethod
    def _resolve_max_position_limit(
        cls,
        *,
        parameters: Mapping[str, Any],
        persisted_risk_settings: Mapping[str, Any] | None = None,
    ) -> float | None:
        candidates: list[Any] = [
            parameters.get("max_position"),
            parameters.get("maxPosition"),
        ]
        position_limit = parameters.get("position_limit")
        if isinstance(position_limit, Mapping):
            candidates.extend(
                [
                    position_limit.get("max_net"),
                    position_limit.get("maxNet"),
                    position_limit.get("max_long"),
                    position_limit.get("maxLong"),
                    position_limit.get("max_short"),
                    position_limit.get("maxShort"),
                ]
            )
        if isinstance(persisted_risk_settings, Mapping):
            candidates.append(persisted_risk_settings.get("max_position"))

        for candidate in candidates:
            try:
                value = float(candidate)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                return abs(value)
        return None

    @classmethod
    def _resolve_allow_add_ons(
        cls,
        *,
        parameters: Mapping[str, Any] | None,
        persisted_risk_settings: Mapping[str, Any] | None,
        max_position: float | None,
    ) -> bool:
        explicit = cls._coerce_bool(
            parameters.get("allow_add_ons") if isinstance(parameters, Mapping) else None
        )
        if explicit is not None:
            return explicit
        if isinstance(persisted_risk_settings, Mapping):
            persisted = cls._coerce_bool(persisted_risk_settings.get("allow_add_ons"))
            if persisted is not None:
                return persisted
            forbid = cls._coerce_bool(persisted_risk_settings.get("forbid_pyramiding"))
            if forbid is not None:
                return not forbid
        return bool(max_position is None or max_position > 1.0)

    @classmethod
    def _resolve_max_trade_quantity(
        cls,
        *,
        parameters: Mapping[str, Any] | None,
        persisted_risk_settings: Mapping[str, Any] | None,
        max_position: float | None,
    ) -> float | None:
        candidates: list[Any] = []
        if isinstance(parameters, Mapping):
            candidates.extend(
                [
                    parameters.get("max_trade_quantity"),
                    parameters.get("trade_quantity"),
                    parameters.get("default_quantity"),
                    parameters.get("max_quantity"),
                ]
            )
        if isinstance(persisted_risk_settings, Mapping):
            candidates.append(persisted_risk_settings.get("max_trade_quantity"))
        if max_position is not None:
            candidates.append(max_position)
        for candidate in candidates:
            try:
                value = float(candidate)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                return abs(value)
        return None

    @staticmethod
    def _coerce_bool(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        token = str(value or "").strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
        return None

    @staticmethod
    def _format_cli_timestamp(value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")

    def _set_simulated_time(self, value: datetime | None) -> None:
        self._thread_context.simulated_now = value

    def _simulated_now(self) -> datetime | None:
        value = getattr(self._thread_context, "simulated_now", None)
        return value if isinstance(value, datetime) else None

    @staticmethod
    def _extend_command_with_exit_args(
        command: list[str],
        *,
        exit_profile: str | None,
        parameters: dict[str, Any],
    ) -> None:
        profile = (exit_profile or "fixed").strip().lower()
        command.extend(["--exit-type", profile])
        rr_ratio = parameters.get("rr_ratio")
        risk_amount = parameters.get("risk_amount")
        atr_period = parameters.get("atr_period")
        atr_mult = parameters.get("atr_mult")
        if rr_ratio is not None:
            command.extend(["--rr-ratio", str(rr_ratio)])
        if risk_amount is not None:
            command.extend(["--risk-amount", str(risk_amount)])
        if atr_period is not None:
            command.extend(["--atr-period", str(int(atr_period))])
        if atr_mult is not None:
            command.extend(["--atr-mult", str(atr_mult)])

    def _append_process_output(self, log_path: Path, *, symbol: str, output: str) -> None:
        for raw_line in output.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            lower = line.lower()
            level = "info"
            if "error" in lower or "traceback" in lower:
                level = "error"
            elif "warning" in lower or "warn" in lower:
                level = "warning"
            self._append_log(
                log_path,
                level=level,
                message=line,
                context={"symbol": symbol, "source": "simulate_strategies.py"},
            )

    def _load_generated_report(self, workdir: Path) -> dict[str, Any]:
        reports_dir = workdir / "reports"
        candidates = sorted(reports_dir.glob("*.json"))
        if not candidates:
            raise ValueError("Replay script did not produce a report JSON file.")
        report_path = candidates[-1]
        with report_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError("Replay report payload is invalid.")
        return payload

    def _trades_from_script_report(self, report: dict[str, Any]) -> list[_SyntheticTrade]:
        items = report.get("trades")
        if not isinstance(items, list):
            return []
        trades: list[_SyntheticTrade] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                entry_time = datetime.fromisoformat(str(item.get("entry_time")).replace("Z", "+00:00"))
                exit_time = datetime.fromisoformat(str(item.get("exit_time")).replace("Z", "+00:00"))
            except Exception:
                continue
            if entry_time.tzinfo is None:
                entry_time = entry_time.replace(tzinfo=UTC)
            if exit_time.tzinfo is None:
                exit_time = exit_time.replace(tzinfo=UTC)
            trades.append(
                _SyntheticTrade(
                    entry_time=entry_time,
                    exit_time=exit_time,
                    entry_price=round(self._safe_float(item.get("entry_price")), 4),
                    exit_price=round(self._safe_float(item.get("exit_price")), 4),
                    side=str(item.get("side") or "LONG"),
                    position=self._safe_float(item.get("position"), self._safe_float(item.get("quantity"), 1.0)),
                    quantity=self._safe_float(item.get("quantity"), 1.0),
                    pnl=round(self._safe_float(item.get("pnl")), 2),
                    exit_reason=str(item.get("exit_reason") or "unknown"),
                    mae=self._safe_float(item.get("mae")) if item.get("mae") is not None else None,
                    mfe=self._safe_float(item.get("mfe")) if item.get("mfe") is not None else None,
                )
            )
        trades.sort(key=lambda item: item.exit_time)
        return trades

    def _simulate_symbol_trades(
        self,
        *,
        symbol: str,
        bars: list[dict[str, Any]],
        exit_profile: str | None,
        parameters: dict[str, Any],
    ) -> tuple[list[_SyntheticTrade], int, int]:
        if len(bars) < 8:
            return [], 0, 0
        point_value = 5.0 if symbol.endswith(("NQ", "MNQ", "ES", "MES", "RTY", "M2K")) else 1.0
        stride = max(6, len(bars) // 40)
        holding = max(2, stride // 2)
        trades: list[_SyntheticTrade] = []
        signals = 0
        blocked_by_risk = 0
        for index in range(3, len(bars) - holding, stride):
            prev = bars[index - 1]
            current = bars[index]
            future = bars[index + holding]
            momentum = current["close"] - prev["close"]
            day_range = max(current["high"] - current["low"], 0.01)
            side = "LONG" if momentum >= 0 else "SHORT"
            entry_price = current["close"]
            if abs(momentum) < day_range * 0.08:
                blocked_by_risk += 1
                signals += 1
                continue
            signals += 1
            exit_price, exit_time, exit_reason = self._resolve_exit_for_trade(
                bars=bars,
                start_index=index,
                default_exit_index=index + holding,
                side=side,
                entry_price=entry_price,
                exit_profile=exit_profile,
                parameters=parameters,
            )
            pnl_points = (exit_price - entry_price) if side == "LONG" else (entry_price - exit_price)
            pnl = round(pnl_points * point_value, 2)
            trades.append(
                _SyntheticTrade(
                    entry_time=current["timestamp"],
                    exit_time=exit_time,
                    entry_price=round(entry_price, 4),
                    exit_price=round(exit_price, 4),
                    side=side,
                    position=1.0,
                    quantity=1.0,
                    pnl=pnl,
                    exit_reason=exit_reason,
                )
            )
        return trades, signals, blocked_by_risk

    def _resolve_exit_for_trade(
        self,
        *,
        bars: list[dict[str, Any]],
        start_index: int,
        default_exit_index: int,
        side: str,
        entry_price: float,
        exit_profile: str | None,
        parameters: dict[str, Any],
    ) -> tuple[float, datetime, str]:
        profile = (exit_profile or "fixed").strip().lower()
        rr_ratio = max(0.5, self._safe_float(parameters.get("rr_ratio"), 2.0))
        risk_amount = max(0.05, self._safe_float(parameters.get("risk_amount"), 8.0))
        atr_period = max(2, int(self._safe_float(parameters.get("atr_period"), 14)))
        atr_mult = max(0.5, self._safe_float(parameters.get("atr_mult"), 2.0))

        window_start = max(1, start_index - atr_period)
        atr_values = [max(bars[idx]["high"] - bars[idx]["low"], 0.01) for idx in range(window_start, start_index + 1)]
        atr = sum(atr_values) / len(atr_values) if atr_values else risk_amount
        stop_distance = risk_amount if profile == "fixed" else max(0.05, atr * atr_mult)
        take_distance = stop_distance * rr_ratio

        if side == "LONG":
            stop_loss = entry_price - stop_distance
            take_profit = entry_price + take_distance
        else:
            stop_loss = entry_price + stop_distance
            take_profit = entry_price - take_distance

        trailing_stop = stop_loss
        max_index = min(len(bars) - 1, max(start_index + 1, default_exit_index))
        for idx in range(start_index + 1, max_index + 1):
            candle = bars[idx]
            high = candle["high"]
            low = candle["low"]
            close = candle["close"]
            timestamp = candle["timestamp"]
            if profile == "trail_atr":
                trail_distance = max(0.05, atr * atr_mult)
                if side == "LONG":
                    trailing_stop = max(trailing_stop, close - trail_distance)
                else:
                    trailing_stop = min(trailing_stop, close + trail_distance)
            active_stop = trailing_stop if profile == "trail_atr" else stop_loss
            if side == "LONG":
                if low <= active_stop:
                    return active_stop, timestamp, "stop_loss" if profile != "trail_atr" else "trail_stop"
                if high >= take_profit:
                    return take_profit, timestamp, "take_profit"
            else:
                if high >= active_stop:
                    return active_stop, timestamp, "stop_loss" if profile != "trail_atr" else "trail_stop"
                if low <= take_profit:
                    return take_profit, timestamp, "take_profit"

        fallback = bars[max_index]
        return fallback["close"], fallback["timestamp"], "time_window"

    def _build_report(
        self,
        *,
        run_id: str,
        strategy_name: str,
        symbols: list[str],
        timeframe: str,
        trades: list[_SyntheticTrade],
        total_signals: int,
        blocked_by_risk: int,
        generated_at: datetime,
    ) -> dict[str, Any]:
        initial_cash = float(self._settings.initial_cash)
        curve, max_drawdown = self._build_equity_curve(trades, initial_cash=initial_cash)
        metrics = self._summarize_trade_metrics(
            trades,
            initial_cash=initial_cash,
            max_drawdown=max_drawdown,
        )
        report = {
            "summary": {
                "initial_cash": initial_cash,
                "ending_equity": metrics["ending_equity"],
                "return_ratio": metrics["return_ratio"],
                "max_drawdown": metrics["max_drawdown_ratio"],
                "max_drawdown_amount": metrics["max_drawdown_amount"],
                "gross_profit": metrics["gross_profit"],
                "gross_loss": metrics["gross_loss"],
                "total_pnl": metrics["total_pnl"],
                "avg_pnl": metrics["avg_pnl"],
                "profit_factor": metrics["profit_factor"],
                "trade_count": metrics["trade_count"],
                "win_count": metrics["win_count"],
                "loss_count": metrics["loss_count"],
                "avg_holding_seconds": metrics["avg_holding_seconds"],
                "avg_daily_trades": metrics["avg_daily_trades"],
                "avg_position_size": metrics["avg_position_size"],
                "median_position_size": metrics["median_position_size"],
                "sharpe_ratio": metrics["sharpe_ratio"],
            },
            "order_stats": {
                "total_signals": total_signals,
                "total_orders": len(trades),
                "filled_orders": len(trades),
                "wins": metrics["win_count"],
                "losses": metrics["loss_count"],
                "win_rate": metrics["win_rate"],
            },
            "risk_stats": {
                "blocked_by_risk": blocked_by_risk,
                "avg_holding_seconds": int(metrics["avg_holding_seconds"]),
            },
            "conversion_stats": {
                "signal_to_order_conversion": round((len(trades) / total_signals), 6) if total_signals else 0.0,
            },
            "pnl_curve": curve,
            "generated_at": generated_at,
            "run_id": run_id,
            "strategy_name": strategy_name,
            "symbols": symbols,
            "timeframe": timeframe,
        }
        return report

    def _summarize_trade_metrics(
        self,
        trades: Sequence[Any],
        *,
        initial_cash: float,
        max_drawdown: float,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> dict[str, float | int]:
        total_pnl = round(sum(float(getattr(trade, "pnl", 0.0)) for trade in trades), 2)
        wins = [trade for trade in trades if float(getattr(trade, "pnl", 0.0)) > 0]
        losses = [trade for trade in trades if float(getattr(trade, "pnl", 0.0)) < 0]
        trade_count = len(trades)
        gross_profit = round(sum(float(getattr(trade, "pnl", 0.0)) for trade in wins), 2)
        gross_loss = round(abs(sum(float(getattr(trade, "pnl", 0.0)) for trade in losses)), 2)
        avg_pnl = round(total_pnl / trade_count, 2) if trade_count else 0.0
        win_rate = round(len(wins) / trade_count, 6) if trade_count else 0.0
        avg_holding_seconds = (
            sum(float(getattr(trade, "holding_seconds", 0.0)) for trade in trades) / trade_count if trade_count else 0.0
        )
        position_sizes = sorted(abs(float(getattr(trade, "quantity", 0.0))) for trade in trades)
        avg_position_size = round(sum(position_sizes) / len(position_sizes), 4) if position_sizes else 0.0
        median_position_size = 0.0
        if position_sizes:
            mid = len(position_sizes) // 2
            if len(position_sizes) % 2:
                median_position_size = round(position_sizes[mid], 4)
            else:
                median_position_size = round((position_sizes[mid - 1] + position_sizes[mid]) / 2, 4)
        if start_time is None and trades:
            start_time = min(getattr(trade, "entry_time", None) for trade in trades)
        if end_time is None and trades:
            end_time = max(getattr(trade, "exit_time", None) for trade in trades)
        avg_daily_trades = 0.0
        if isinstance(start_time, datetime) and isinstance(end_time, datetime) and end_time > start_time:
            days_span = max((end_time - start_time).total_seconds() / 86400.0, 1 / 1440)
            avg_daily_trades = round(trade_count / days_span, 4)
        pnl_values = [float(getattr(trade, "pnl", 0.0)) for trade in trades]
        sharpe_ratio = round(self._calculate_sharpe_ratio(pnl_values), 4)
        return {
            "ending_equity": round(initial_cash + total_pnl, 2),
            "return_ratio": round(total_pnl / initial_cash, 6) if initial_cash else 0.0,
            "max_drawdown_ratio": round(max_drawdown / initial_cash, 6) if initial_cash else 0.0,
            "max_drawdown_amount": round(max_drawdown, 2),
            "gross_profit": gross_profit,
            "gross_loss": gross_loss,
            "total_pnl": total_pnl,
            "avg_pnl": avg_pnl,
            "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss > 0 else (999.0 if gross_profit > 0 else 0.0),
            "trade_count": trade_count,
            "win_count": len(wins),
            "loss_count": len(losses),
            "win_rate": win_rate,
            "avg_holding_seconds": avg_holding_seconds,
            "avg_daily_trades": avg_daily_trades,
            "avg_position_size": avg_position_size,
            "median_position_size": median_position_size,
            "sharpe_ratio": sharpe_ratio,
        }

    @staticmethod
    def _calculate_sharpe_ratio(pnls: Sequence[float]) -> float:
        values = [float(item) for item in pnls if math.isfinite(float(item))]
        if len(values) < 2:
            return 0.0
        mean = sum(values) / len(values)
        variance = sum((item - mean) ** 2 for item in values) / (len(values) - 1)
        if variance <= 0:
            return 0.0
        return mean / math.sqrt(variance)

    def _build_equity_curve(
        self,
        trades: list[_SyntheticTrade],
        *,
        initial_cash: float,
    ) -> tuple[list[dict[str, Any]], float]:
        equity = initial_cash
        peak = initial_cash
        max_drawdown = 0.0
        curve: list[dict[str, Any]] = []
        for index, trade in enumerate(sorted(trades, key=lambda item: item.exit_time), start=1):
            equity = round(equity + trade.pnl, 2)
            peak = max(peak, equity)
            drawdown = round(peak - equity, 2)
            max_drawdown = max(max_drawdown, drawdown)
            curve.append(
                {
                    "step": index,
                    "timestamp": trade.exit_time.isoformat(),
                    "date": trade.exit_time.date().isoformat(),
                    "equity": equity,
                    "pnl": trade.pnl,
                    "drawdown": drawdown,
                }
            )
        return curve, max_drawdown

    def _cache_token(self, *parts: Any) -> str:
        normalized = "::".join(str(part) for part in parts)
        return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:24]

    def _cache_table_path(
        self,
        *,
        strategy_type: str,
        symbol: str,
        table_name: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        parameters: Mapping[str, Any],
    ) -> Path:
        params_payload = json.dumps(dict(parameters or {}), sort_keys=True, ensure_ascii=True)
        token = self._cache_token(
            strategy_type,
            symbol,
            table_name,
            timeframe,
            start.astimezone(UTC).isoformat(),
            end.astimezone(UTC).isoformat(),
            params_payload,
        )
        target_dir = self._feature_cache_root / strategy_type / symbol.upper()
        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir / f"{table_name}_{token}.parquet"

    def _write_parquet_rows(self, path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        columns: dict[str, list[Any]] = {}
        ordered_keys: list[str] = []
        for row in rows:
            for key in row.keys():
                if key not in columns:
                    columns[key] = []
                    ordered_keys.append(key)
        for row in rows:
            for key in ordered_keys:
                value = row.get(key)
                if isinstance(value, datetime):
                    value = value.astimezone(UTC)
                columns[key].append(value)
        table = pa.table(columns)
        pq.write_table(table, path)

    def _read_parquet_rows(self, path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        table = pq.read_table(path)
        payload = table.to_pylist()
        rows: list[dict[str, Any]] = []
        for raw in payload:
            item = dict(raw)
            for key, value in list(item.items()):
                if isinstance(value, datetime):
                    item[key] = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
            rows.append(item)
        return rows

    async def _load_or_build_strategy_precomputed(
        self,
        *,
        strategy_type: str | None,
        symbol: str,
        timeframe: str,
        warmup_start: datetime,
        end: datetime,
        parameters: Mapping[str, Any],
        log_path: Path,
        run_id: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        normalized_strategy = str(strategy_type or "").strip().lower()
        if normalized_strategy == "momentum":
            dataset = await self._load_or_build_momentum_precomputed(
                symbol=symbol,
                timeframe=timeframe,
                warmup_start=warmup_start,
                end=end,
                parameters=parameters,
                log_path=log_path,
                run_id=run_id,
            )
            return {
                "bars": list(dataset.get("bars_5m") or []),
                "features": list(dataset.get("features_5m") or []),
                "aux_hourly": list(dataset.get("bars_1h") or []),
            }
        if normalized_strategy == "buy_the_dip":
            return await self._load_or_build_buy_the_dip_precomputed(
                symbol=symbol,
                timeframe=timeframe,
                warmup_start=warmup_start,
                end=end,
                parameters=parameters,
                log_path=log_path,
            )
        raise ValueError(f"Unsupported precomputed strategy: {strategy_type}")

    async def _load_or_build_buy_the_dip_precomputed(
        self,
        *,
        symbol: str,
        timeframe: str,
        warmup_start: datetime,
        end: datetime,
        parameters: Mapping[str, Any],
        log_path: Path,
        run_id: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        bars_path = self._cache_table_path(
            strategy_type="buy_the_dip",
            symbol=symbol,
            table_name="bars",
            timeframe=timeframe,
            start=warmup_start,
            end=end,
            parameters={"mode": "bars"},
        )
        features_path = self._cache_table_path(
            strategy_type="buy_the_dip",
            symbol=symbol,
            table_name="features",
            timeframe=timeframe,
            start=warmup_start,
            end=end,
            parameters=dict(parameters or {}),
        )
        if bars_path.exists() and features_path.exists():
            self._append_log(
                log_path,
                level="info",
                message="Loaded precomputed strategy cache",
                context={
                    "strategy_type": "buy_the_dip",
                    "symbol": symbol,
                    "bars_path": str(bars_path),
                    "features_path": str(features_path),
                },
            )
            return {
                "bars": self._read_parquet_rows(bars_path),
                "features": self._read_parquet_rows(features_path),
                "aux_hourly": [],
            }

        bars_5m = await self._fetch_bars(
            symbol=symbol,
            timeframe=timeframe,
            start=warmup_start,
            end=end,
            log_path=log_path,
        )
        feature_rows = self._build_buy_the_dip_feature_rows(
            symbol=symbol,
            bars=bars_5m,
            parameters=parameters,
            log_path=log_path,
            run_id=run_id,
        )
        self._write_parquet_rows(bars_path, bars_5m)
        self._write_parquet_rows(features_path, feature_rows)
        self._append_log(
            log_path,
            level="info",
            message="Built precomputed strategy cache",
            context={
                "strategy_type": "buy_the_dip",
                "symbol": symbol,
                "bars": len(bars_5m),
                "features": len(feature_rows),
                "bars_path": str(bars_path),
                "features_path": str(features_path),
            },
        )
        return {"bars": bars_5m, "features": feature_rows, "aux_hourly": []}

    def _build_buy_the_dip_feature_rows(
        self,
        *,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
        parameters: Mapping[str, Any],
        log_path: Path | None = None,
        run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        ma_fast_period = max(2, int(parameters.get("ma_fast_period", 20) or 20))
        ma_slow_period = max(ma_fast_period + 1, int(parameters.get("ma_slow_period", 50) or 50))
        rsi_period = max(2, int(parameters.get("rsi_period", 14) or 14))
        cvd_window = max(5, int(parameters.get("cvd_window", 20) or 20))
        dip_threshold = float(parameters.get("dip_threshold", 0.001) or 0.001)
        rsi_oversold = float(parameters.get("rsi_oversold", 35.0) or 35.0)
        rsi_overbought = float(parameters.get("rsi_overbought", 65.0) or 65.0)
        cvd_z_entry = float(parameters.get("cvd_z_entry", 0.0) or 0.0)
        cvd_z_entry_short = float(parameters.get("cvd_z_entry_short", 0.0) or 0.0)
        trend_tolerance = max(0.0, float(parameters.get("trend_tolerance", 0.001) or 0.001))

        fast_sum = 0.0
        slow_sum = 0.0
        fast_window: deque[float] = deque()
        slow_window: deque[float] = deque()
        rsi_tracker = RsiTracker(rsi_period)
        cvd_value = 0.0
        cvd_window_values: deque[float] = deque()
        cvd_window_sum = 0.0
        cvd_window_sumsq = 0.0
        feature_rows: list[dict[str, Any]] = []
        total_bars = len(bars)

        for index, raw_bar in enumerate(bars, start=1):
            bar = dict(raw_bar)
            close = self._safe_float(bar.get("close"))
            open_price = self._safe_float(bar.get("open"), close)
            high = self._safe_float(bar.get("high"), close)
            low = self._safe_float(bar.get("low"), close)
            volume = self._safe_float(bar.get("volume"))
            timestamp = self._bar_timestamp(bar)
            interval = normalize_interval_token(bar.get("interval")) or "5m"

            fast_window.append(close)
            fast_sum += close
            if len(fast_window) > ma_fast_period:
                fast_sum -= fast_window.popleft()
            slow_window.append(close)
            slow_sum += close
            if len(slow_window) > ma_slow_period:
                slow_sum -= slow_window.popleft()

            ma_fast = (fast_sum / ma_fast_period) if len(fast_window) >= ma_fast_period else None
            ma_slow = (slow_sum / ma_slow_period) if len(slow_window) >= ma_slow_period else None
            rsi_value = rsi_tracker.update(close)

            direction = 1.0 if close > open_price else (-1.0 if close < open_price else 0.0)
            cvd_value += direction * volume
            cvd_window_values.append(cvd_value)
            cvd_window_sum += cvd_value
            cvd_window_sumsq += cvd_value * cvd_value
            if len(cvd_window_values) > cvd_window:
                removed = cvd_window_values.popleft()
                cvd_window_sum -= removed
                cvd_window_sumsq -= removed * removed

            z_cvd = 0.0
            if len(cvd_window_values) > 1:
                window_len = len(cvd_window_values)
                mean = cvd_window_sum / window_len
                variance = max((cvd_window_sumsq / window_len) - (mean * mean), 0.0)
                std_dev = math.sqrt(variance)
                if std_dev > 0:
                    z_cvd = (cvd_value - mean) / std_dev

            ma_gap = 0.0
            long_pass = False
            short_pass = False
            if ma_fast is not None and ma_slow is not None and ma_fast > 0 and rsi_value is not None:
                ma_gap = (close - ma_fast) / ma_fast
                dip_ok = ma_gap <= -dip_threshold
                rsi_ok = rsi_value <= rsi_oversold
                cvd_ok = z_cvd >= cvd_z_entry
                trend_ok = ma_fast >= ma_slow * (1 - trend_tolerance)
                short_gap_ok = ma_gap >= dip_threshold
                short_rsi_ok = rsi_value >= rsi_overbought
                short_cvd_ok = z_cvd <= -abs(cvd_z_entry_short)
                short_trend_ok = ma_fast <= ma_slow * (1 + trend_tolerance)
                long_pass = bool(dip_ok and rsi_ok and cvd_ok and trend_ok)
                short_pass = bool(short_gap_ok and short_rsi_ok and short_cvd_ok and short_trend_ok)

            feature_rows.append(
                {
                    "symbol": symbol,
                    "timestamp": timestamp,
                    "start": bar.get("start") or timestamp,
                    "end": bar.get("end") or self._interval_end(timestamp, interval),
                    "open": open_price,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                    "interval": interval,
                    "timeframe": interval,
                    "is_closed": True,
                    "ma_fast": ma_fast,
                    "ma_slow": ma_slow,
                    "rsi": rsi_value,
                    "z_cvd": z_cvd,
                    "ma_gap": ma_gap,
                    "long_pass": long_pass,
                    "short_pass": short_pass,
                }
            )
            if index == 1 or index % 10000 == 0 or index >= total_bars:
                if log_path is not None:
                    self._append_log(
                        log_path,
                        level="info",
                        message="Building precomputed strategy features",
                        context={
                            "strategy_type": "buy_the_dip",
                            "symbol": symbol,
                            "processed_bars": index,
                            "total_bars": total_bars,
                        },
                    )
                if run_id is not None:
                    progress = 0.055 + (index / max(total_bars, 1)) * 0.045
                    self._update_run_state(
                        run_id,
                        progress=min(0.10, progress),
                        status_message=f"预计算特征构建中 {index}/{total_bars}。",
                    )
        return feature_rows

    async def _load_or_build_momentum_precomputed(
        self,
        *,
        symbol: str,
        timeframe: str,
        warmup_start: datetime,
        end: datetime,
        parameters: Mapping[str, Any],
        log_path: Path,
    ) -> dict[str, list[dict[str, Any]]]:
        bars_path = self._cache_table_path(
            strategy_type="momentum",
            symbol=symbol,
            table_name="bars",
            timeframe=timeframe,
            start=warmup_start,
            end=end,
            parameters={"mode": "bars"},
        )
        features_path = self._cache_table_path(
            strategy_type="momentum",
            symbol=symbol,
            table_name="features",
            timeframe=timeframe,
            start=warmup_start,
            end=end,
            parameters=parameters,
        )
        hourly_path = self._cache_table_path(
            strategy_type="momentum",
            symbol=symbol,
            table_name="hourly",
            timeframe=timeframe,
            start=warmup_start,
            end=end,
            parameters=parameters,
        )
        if bars_path.exists() and features_path.exists() and hourly_path.exists():
            self._append_log(
                log_path,
                level="info",
                message="Loaded precomputed momentum cache",
                context={"symbol": symbol, "bars_path": str(bars_path), "features_path": str(features_path)},
            )
            return {
                "bars_5m": self._read_parquet_rows(bars_path),
                "features_5m": self._read_parquet_rows(features_path),
                "bars_1h": self._read_parquet_rows(hourly_path),
            }
        bars_1m = await self._fetch_bars(
            symbol=symbol,
            timeframe="1m",
            start=warmup_start,
            end=end,
        )
        bars_5m = self._aggregate_bars(bars_1m, interval="5m", symbol=symbol)
        bars_1h = self._aggregate_bars(bars_1m, interval="1h", symbol=symbol)
        features_5m, hourly_rows = self._build_momentum_feature_rows(
            symbol=symbol,
            bars_5m=bars_5m,
            bars_1h=bars_1h,
            parameters=parameters,
        )
        self._write_parquet_rows(bars_path, bars_5m)
        self._write_parquet_rows(features_path, features_5m)
        self._write_parquet_rows(hourly_path, hourly_rows)
        self._append_log(
            log_path,
            level="info",
            message="Built precomputed momentum cache",
            context={
                "symbol": symbol,
                "bars_1m": len(bars_1m),
                "bars_5m": len(bars_5m),
                "bars_1h": len(bars_1h),
                "features": len(features_5m),
            },
        )
        return {"bars_5m": bars_5m, "features_5m": features_5m, "bars_1h": hourly_rows}

    def _build_momentum_feature_rows(
        self,
        *,
        symbol: str,
        bars_5m: Sequence[Mapping[str, Any]],
        bars_1h: Sequence[Mapping[str, Any]],
        parameters: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        bias_tolerance = max(0.0, self._safe_float(parameters.get("bias_tolerance"), 0.0005))
        ema_touch_lookback = max(1, int(self._safe_float(parameters.get("ema_touch_lookback"), 12)))
        ema_touch_tolerance = max(0.0, self._safe_float(parameters.get("ema_touch_tolerance"), 0.0015))
        momentum_body_ratio = max(0.0, min(1.0, self._safe_float(parameters.get("momentum_body_ratio"), 0.1)))
        momentum_push_threshold = max(0.0, self._safe_float(parameters.get("momentum_push_threshold"), 0.0))
        rsi_period = max(2, int(self._safe_float(parameters.get("rsi_period"), 14)))
        rsi_long_threshold = self._safe_float(parameters.get("rsi_long_threshold"), 50.0)
        rsi_short_threshold = self._safe_float(parameters.get("rsi_short_threshold"), 50.0)
        stop_buffer_pct = max(0.0, self._safe_float(parameters.get("stop_buffer_pct"), 0.0008))

        ema_1h = {period: EmaTracker(period) for period in (21, 50, 200)}
        hourly_rows: list[dict[str, Any]] = []
        for bar in bars_1h:
            close = self._safe_float(bar.get("close"))
            for period, tracker in ema_1h.items():
                tracker.update(close)
            ema21 = ema_1h[21].value
            ema50 = ema_1h[50].value
            ema200 = ema_1h[200].value
            tolerance = abs(ema50 or 0.0) * bias_tolerance if ema50 is not None else 0.0
            hourly_bias = None
            if ema21 is not None and ema50 is not None:
                if ema21 - ema50 > tolerance and close > ema50 and (ema200 is None or ema50 >= ema200):
                    hourly_bias = "long"
                elif ema50 - ema21 > tolerance and close < ema50 and (ema200 is None or ema50 <= ema200):
                    hourly_bias = "short"
            row = dict(bar)
            row["timestamp"] = self._bar_timestamp(bar)
            row["ema21"] = ema21
            row["ema50"] = ema50
            row["ema200"] = ema200
            row["hourly_bias"] = hourly_bias
            row["ema_fast"] = ema21
            row["ema_mid"] = ema50
            row["ema_slow"] = ema200
            row["bias"] = hourly_bias
            hourly_rows.append(row)

        ema_5m = {period: EmaTracker(period) for period in (21, 50, 200)}
        rsi_5m = RsiTracker(rsi_period)
        atr_5m = _AtrTracker(14)
        hourly_index = 0
        latest_hourly: Mapping[str, Any] | None = None
        touch_long: int | None = None
        touch_short: int | None = None
        feature_rows: list[dict[str, Any]] = []
        for bar in bars_5m:
            candle = dict(bar)
            candle_ts = self._bar_timestamp(candle)
            while hourly_index < len(hourly_rows) and self._bar_timestamp(hourly_rows[hourly_index]) <= candle_ts:
                latest_hourly = hourly_rows[hourly_index]
                hourly_index += 1
            close = self._safe_float(candle.get("close"))
            high = self._safe_float(candle.get("high"))
            low = self._safe_float(candle.get("low"))
            open_price = self._safe_float(candle.get("open"))
            ema_values: dict[int, float | None] = {}
            for period, tracker in ema_5m.items():
                ema_values[period] = tracker.update(close)
            rsi_value = rsi_5m.update(close)
            atr_value = atr_5m.update(high, low, close)
            ema21 = ema_values.get(21)
            ema50 = ema_values.get(50)
            ema200 = ema_values.get(200)
            if ema21 is not None and ema50 is not None and ema200 is not None:
                touch_long = 0 if any(low <= value * (1 + ema_touch_tolerance) for value in (ema21, ema50, ema200)) else (None if touch_long is None else touch_long + 1)
                touch_short = 0 if any(high >= value * (1 - ema_touch_tolerance) for value in (ema21, ema50, ema200)) else (None if touch_short is None else touch_short + 1)
                if touch_long is not None and touch_long > ema_touch_lookback:
                    touch_long = None
                if touch_short is not None and touch_short > ema_touch_lookback:
                    touch_short = None
            body = close - open_price
            range_size = high - low
            body_ratio_long = (body / range_size) if range_size > 0 else 0.0
            body_ratio_short = (abs(body) / range_size) if range_size > 0 else 0.0
            push_long = (close - (ema21 or 0.0)) / (ema21 or 1.0)
            push_short = ((ema21 or 0.0) - close) / (abs(ema21 or 0.0) or 1.0)
            hourly_bias = latest_hourly.get("hourly_bias") if isinstance(latest_hourly, Mapping) else None
            long_stop = None
            short_stop = None
            if ema21 is not None and ema50 is not None and ema200 is not None:
                buffer = close * stop_buffer_pct
                long_stop = min([low, ema21, ema50, ema200]) - buffer
                short_stop = max([high, ema21, ema50, ema200]) + buffer
            row = dict(candle)
            row["timestamp"] = candle_ts
            row["symbol"] = symbol
            row["ema21"] = ema21
            row["ema50"] = ema50
            row["ema200"] = ema200
            row["rsi14"] = rsi_value
            row["atr14"] = atr_value
            row["body_ratio"] = body_ratio_short if body < 0 else body_ratio_long
            row["push_long"] = push_long
            row["push_short"] = push_short
            row["hourly_bias"] = hourly_bias
            row["candles_since_touch_long"] = touch_long
            row["candles_since_touch_short"] = touch_short
            row["ema_fast"] = ema21
            row["ema_mid"] = ema50
            row["ema_slow"] = ema200
            row["rsi"] = rsi_value
            row["atr"] = atr_value
            row["bias"] = hourly_bias
            row["touch_count_long"] = touch_long
            row["touch_count_short"] = touch_short
            row["cond_touch_long"] = touch_long is not None
            row["cond_touch_short"] = touch_short is not None
            row["cond_rsi_long"] = rsi_value is not None and rsi_value >= rsi_long_threshold
            row["cond_rsi_short"] = rsi_value is not None and rsi_value <= rsi_short_threshold
            row["cond_ema_long"] = bool(ema21 is not None and ema50 is not None and ema21 > ema50)
            row["cond_ema_short"] = bool(ema21 is not None and ema50 is not None and ema21 < ema50)
            row["cond_body_ratio_long"] = body_ratio_long >= momentum_body_ratio
            row["cond_body_ratio_short"] = body_ratio_short >= momentum_body_ratio
            row["cond_push_long"] = push_long >= momentum_push_threshold
            row["cond_push_short"] = push_short >= momentum_push_threshold
            row["cond_stop_ok_long"] = long_stop is not None and (close - long_stop) > 0
            row["cond_stop_ok_short"] = short_stop is not None and (short_stop - close) > 0
            feature_rows.append(row)
        return feature_rows, hourly_rows

    async def _replay_precomputed_momentum(
        self,
        *,
        session: Mapping[str, Any],
        run_id: str,
        symbol: str,
        dataset: Mapping[str, Sequence[Mapping[str, Any]]],
        start_time: datetime | None,
        log_path: Path,
        processed: int,
        total: int,
    ) -> int:
        runner = session["runner"]
        strategy_name = session["strategy_name"]
        risk_service: RiskService = session["risk_service"]
        state_store: RiskStateStore = session["state_store"]
        session_clock: dict[str, float] | None = session.get("session_clock")
        strategy = runner._manager.get(strategy_name)
        if not isinstance(strategy, FiveMinuteMomentumStrategy):
            return processed
        if not getattr(strategy, "active", False):
            runner._manager.start(strategy_name, ignore_schedule=True)
        history_5m = strategy._history.setdefault("5m", strategy._history.get("5m") or [])
        history_1h = strategy._history.setdefault("1h", strategy._history.get("1h") or [])
        candles_5m = strategy.get_candles("5m")
        candles_1h = strategy.get_candles("1h")
        atr_buffer: list[dict[str, Any]] = session["atr_buffer"][symbol]
        hourly_iter = iter(dataset.get("bars_1h") or [])
        next_hourly = next(hourly_iter, None)
        strategy._suppress_order_queue = True
        try:
            for feature_row in dataset.get("features_5m") or []:
                self._assert_run_not_cancelled(run_id)
                candle = self._normalize_precomputed_momentum_candle(feature_row)
                candle_ts = self._bar_timestamp(candle)
                if session_clock is not None:
                    session_clock["timestamp"] = candle_ts.timestamp()
                self._set_simulated_time(candle_ts)
                while next_hourly is not None and self._bar_timestamp(next_hourly) <= candle_ts:
                    hour_candle = dict(next_hourly)
                    hour_ts = self._bar_timestamp(hour_candle)
                    if session_clock is not None:
                        session_clock["timestamp"] = hour_ts.timestamp()
                    history_1h.append(hour_candle)
                    candles_1h.append(hour_candle)
                    strategy._hourly_ema_values[21] = next_hourly.get("ema_fast", next_hourly.get("ema21"))
                    strategy._hourly_ema_values[50] = next_hourly.get("ema_mid", next_hourly.get("ema50"))
                    strategy._hourly_ema_values[200] = next_hourly.get("ema_slow", next_hourly.get("ema200"))
                    strategy._hourly_bias_value = next_hourly.get("bias", next_hourly.get("hourly_bias"))
                    next_hourly = next(hourly_iter, None)
                history_5m.append(candle)
                candles_5m.append(candle)
                if candle_ts < (start_time or candle_ts):
                    continue
                strategy._suppress_order_queue = False
                self._update_market_snapshot(symbol, candle)
                await state_store.update_price(
                    {
                        "symbol": symbol,
                        "last": candle.get("close"),
                        "close": candle.get("close"),
                        "bid": candle.get("close"),
                        "ask": candle.get("close"),
                        "timestamp": candle_ts,
                    }
                )
                manual_exit_submitted = await self._maybe_submit_backtest_exit(
                    session=session,
                    strategy=strategy,
                    symbol=symbol,
                    candle=candle,
                    run_id=run_id,
                    log_path=log_path,
                )
                atr_value = None
                if bool(session.get("requires_atr")):
                    atr_buffer.append(dict(candle))
                    if len(atr_buffer) > 256:
                        del atr_buffer[:-256]
                    atr_value = await state_store.update_atr_from_bars(
                        symbol,
                        atr_buffer[-64:],
                        source_timeframe="5m",
                        target_timeframe=session["timeframe"],
                        lookback=14,
                    )
                strategy._five_ema_values[21] = candle.get("ema_fast", candle.get("ema21"))
                strategy._five_ema_values[50] = candle.get("ema_mid", candle.get("ema50"))
                strategy._five_ema_values[200] = candle.get("ema_slow", candle.get("ema200"))
                strategy._candles_since_touch_long = candle.get("touch_count_long", candle.get("candles_since_touch_long"))
                strategy._candles_since_touch_short = candle.get("touch_count_short", candle.get("candles_since_touch_short"))
                bias = candle.get("bias", candle.get("hourly_bias"))
                strategy._hourly_bias_value = bias or strategy._hourly_bias_value
                if not manual_exit_submitted:
                    strategy._maybe_execute_base_exit(candle)
                ema21 = self._safe_float(candle.get("ema_fast", candle.get("ema21")))
                ema50 = self._safe_float(candle.get("ema_mid", candle.get("ema50")))
                ema200 = self._safe_float(candle.get("ema_slow", candle.get("ema200")))
                rsi_value = candle.get("rsi", candle.get("rsi14"))
                if bias == "long":
                    strategy._evaluate_long(candle, ema21, ema50, ema200, rsi_value, allow_order=True)
                    strategy._evaluate_short(candle, ema21, ema50, ema200, rsi_value, allow_order=False)
                elif bias == "short":
                    strategy._evaluate_short(candle, ema21, ema50, ema200, rsi_value, allow_order=True)
                    strategy._evaluate_long(candle, ema21, ema50, ema200, rsi_value, allow_order=False)
                orders = await strategy.generate_orders()
                if orders:
                    for handler in list(getattr(runner, "_order_handlers", [])):
                        await handler(strategy, list(orders))
                    self._sync_strategy_position_state(strategy, symbol)
                await self._update_risk_position_state(risk_service, state_store, symbol, atr_value=atr_value)
                self._sync_strategy_position_state(strategy, symbol)
                processed += 1
                if processed == 1 or processed % 250 == 0 or processed >= total:
                    progress = 0.12 + (processed / max(total, 1)) * 0.76
                    self._update_run_state(
                        run_id,
                        progress=min(0.88, progress),
                        processed_bars=processed,
                        total_bars=total,
                        current_bar_time=candle_ts,
                        status_message=f"已回放 {processed}/{total} 根缓存 K 线。",
                    )
                self._capture_memory_profile(run_id, log_path, processed=processed, total=total)
        finally:
            self._set_simulated_time(None)
            strategy._suppress_order_queue = False
        self._append_log(
            log_path,
            level="info",
            message="Precomputed momentum replay finished",
            context={"symbol": symbol, "processed": processed, "total": total},
        )
        return processed

    async def _replay_precomputed_strategy(
        self,
        *,
        strategy_type: str,
        session: Mapping[str, Any],
        run_id: str,
        symbol: str,
        dataset: Mapping[str, Sequence[Mapping[str, Any]]],
        start_time: datetime | None,
        log_path: Path,
        processed: int,
        total: int,
    ) -> int:
        normalized_strategy = str(strategy_type or "").strip().lower()
        if normalized_strategy == "momentum":
            momentum_dataset = {
                "bars_5m": list(dataset.get("bars") or []),
                "features_5m": list(dataset.get("features") or []),
                "bars_1h": list(dataset.get("aux_hourly") or []),
            }
            return await self._replay_precomputed_momentum(
                session=session,
                run_id=run_id,
                symbol=symbol,
                dataset=momentum_dataset,
                start_time=start_time,
                log_path=log_path,
                processed=processed,
                total=total,
            )
        if normalized_strategy == "buy_the_dip":
            return await self._replay_precomputed_buy_the_dip(
                session=session,
                run_id=run_id,
                symbol=symbol,
                dataset=dataset,
                start_time=start_time,
                log_path=log_path,
                processed=processed,
                total=total,
            )
        raise ValueError(f"Unsupported precomputed strategy replay: {strategy_type}")

    async def _replay_precomputed_buy_the_dip(
        self,
        *,
        session: Mapping[str, Any],
        run_id: str,
        symbol: str,
        dataset: Mapping[str, Sequence[Mapping[str, Any]]],
        start_time: datetime | None,
        log_path: Path,
        processed: int,
        total: int,
    ) -> int:
        runner = session["runner"]
        strategy_name = session["strategy_name"]
        risk_service: RiskService = session["risk_service"]
        state_store: RiskStateStore = session["state_store"]
        session_clock: dict[str, float] | None = session.get("session_clock")
        strategy = runner._manager.get(strategy_name)
        if not isinstance(strategy, BuyTheDipStrategy):
            return processed
        if not getattr(strategy, "active", False):
            runner._manager.start(strategy_name, ignore_schedule=True)
        candles = strategy.get_candles(strategy.interval)
        history_limit = max(60, int(getattr(strategy, "history_limit", 240) or 240))
        strategy._suppress_order_queue = True
        try:
            for feature_row in dataset.get("features") or []:
                self._assert_run_not_cancelled(run_id)
                candle = dict(feature_row)
                candle_ts = self._bar_timestamp(candle)
                if session_clock is not None:
                    session_clock["timestamp"] = candle_ts.timestamp()
                self._set_simulated_time(candle_ts)
                candles.append(candle)
                if len(candles) > history_limit:
                    del candles[:-history_limit]
                if candle_ts < (start_time or candle_ts):
                    continue
                self._update_market_snapshot(symbol, candle)
                await state_store.update_price(
                    {
                        "symbol": symbol,
                        "last": candle.get("close"),
                        "close": candle.get("close"),
                        "bid": candle.get("close"),
                        "ask": candle.get("close"),
                        "timestamp": candle_ts,
                    }
                )
                manual_exit_submitted = await self._maybe_submit_backtest_exit(
                    session=session,
                    strategy=strategy,
                    symbol=symbol,
                    candle=candle,
                    run_id=run_id,
                    log_path=log_path,
                )
                if not manual_exit_submitted:
                    strategy._maybe_execute_base_exit(candle)
                strategy._suppress_order_queue = False
                metrics = {
                    "close": self._safe_float(candle.get("close")),
                    "ma_fast": self._safe_float(candle.get("ma_fast")),
                    "ma_slow": self._safe_float(candle.get("ma_slow")),
                    "rsi": self._safe_float(candle.get("rsi")),
                    "z_cvd": self._safe_float(candle.get("z_cvd")),
                    "ma_gap": self._safe_float(candle.get("ma_gap")),
                }
                if bool(candle.get("long_pass")):
                    strategy._trigger_entry(metrics["close"], metrics, candle)
                elif bool(candle.get("short_pass")):
                    strategy._trigger_entry_short(metrics["close"], metrics, candle)
                orders = await strategy.generate_orders()
                if orders:
                    for handler in list(getattr(runner, "_order_handlers", [])):
                        await handler(strategy, list(orders))
                    self._sync_strategy_position_state(strategy, symbol)
                await self._update_risk_position_state(risk_service, state_store, symbol, atr_value=None)
                self._sync_strategy_position_state(strategy, symbol)
                processed += 1
                if processed == 1 or processed % 250 == 0 or processed >= total:
                    progress = 0.12 + (processed / max(total, 1)) * 0.76
                    self._update_run_state(
                        run_id,
                        progress=min(0.88, progress),
                        processed_bars=processed,
                        total_bars=total,
                        current_bar_time=candle_ts,
                        status_message=f"已回放 {processed}/{total} 根缓存 K 线。",
                    )
                self._capture_memory_profile(run_id, log_path, processed=processed, total=total)
        finally:
            self._set_simulated_time(None)
            strategy._suppress_order_queue = False
        self._append_log(
            log_path,
            level="info",
            message="Precomputed BuyTheDip replay finished",
            context={"symbol": symbol, "processed": processed, "total": total},
        )
        return processed

    async def _maybe_submit_backtest_exit(
        self,
        *,
        session: Mapping[str, Any],
        strategy: Any,
        symbol: str,
        candle: Mapping[str, Any],
        run_id: str,
        log_path: Path,
    ) -> bool:
        state = self._positions.get(str(symbol).strip().upper())
        if state is None or abs(float(state.quantity)) <= 1e-9:
            return False
        exit_config = getattr(strategy, "exit_config", None)
        exit_mode = getattr(exit_config, "mode", None)
        if exit_mode in {None, ExitMode.NONE}:
            return False
        if not callable(getattr(strategy, "evaluate_exit_signal", None)):
            return False
        entry_price = float(state.avg_cost)
        position = float(state.quantity)
        exit_targets = strategy.evaluate_exit_signal(
            position=position,
            entry_price=entry_price,
            account_equity=getattr(strategy, "account_equity", None),
            bar=candle,
            is_dom=False,
        )
        if exit_targets is None:
            return False
        stop_loss = getattr(exit_targets, "stop_loss", None)
        take_profit = getattr(exit_targets, "take_profit", None)
        if stop_loss is None and take_profit is None:
            return False
        triggered_sl, triggered_tp, _ = strategy.check_exit_conditions(
            candle,
            position,
            stop_loss,
            take_profit,
        )
        if not (triggered_sl or triggered_tp):
            return False
        order_builder = getattr(strategy, "_build_exit_order_payload", None)
        if callable(order_builder):
            order_payload, exit_label = order_builder(
                position=position,
                entry_price=entry_price,
                exit_targets=exit_targets,
                triggered_tp=triggered_tp,
                triggered_sl=triggered_sl,
            )
        else:
            reason = "strategy_exit_tp" if triggered_tp else "strategy_exit_sl"
            order_payload = {
                "symbol": symbol,
                "side": "SELL" if position > 0 else "BUY",
                "quantity": abs(position),
                "order_type": "MARKET",
                "reason": reason,
                "metadata": {
                    "symbol": symbol,
                    "entry_price": entry_price,
                    "close_position": True,
                    "exit_intent": "close_position",
                    "exit_mode": getattr(exit_mode, "value", exit_mode),
                    "evaluated_stop_loss": stop_loss,
                    "evaluated_take_profit": take_profit,
                },
            }
            exit_label = str(getattr(exit_mode, "value", exit_mode) or "exit")
        orders_adapter = session.get("orders_adapter")
        risk_adapter = session.get("risk_adapter")
        if orders_adapter is None and risk_adapter is None:
            return False
        payload = dict(order_payload)
        payload["symbol"] = payload.get("symbol") or symbol
        payload["side"] = payload.get("side") or ("SELL" if position > 0 else "BUY")
        payload["quantity"] = abs(float(payload.get("quantity") or abs(position)))
        payload["order_type"] = payload.get("order_type") or "MARKET"
        payload["strategy_name"] = payload.get("strategy_name") or getattr(strategy, "name", None) or session.get("strategy_name")
        payload["reason"] = payload.get("reason") or ("strategy_exit_tp" if triggered_tp else "strategy_exit_sl")
        metadata = dict(payload.get("metadata") or {})
        metadata.setdefault("symbol", symbol)
        metadata.setdefault("entry_price", entry_price)
        metadata.setdefault("close_position", True)
        metadata.setdefault("exit_intent", "close_position")
        metadata.setdefault("exit_mode", getattr(exit_mode, "value", exit_mode))
        metadata.setdefault("evaluated_stop_loss", stop_loss)
        metadata.setdefault("evaluated_take_profit", take_profit)
        metadata.setdefault("exit_label", exit_label)
        metadata.setdefault("interval", candle.get("interval") or candle.get("timeframe") or "5m")
        metadata.setdefault("notes", f"{payload['reason']} | strategy_exit")
        payload["metadata"] = metadata
        payload["notes"] = payload.get("notes") or metadata["notes"]
        if risk_adapter is not None:
            await risk_adapter.create_exit_intent(
                {
                    "symbol": symbol,
                    "strategy_id": getattr(strategy, "identifier", None) or getattr(strategy, "name", None),
                    "action": metadata.get("exit_intent") or "close_position",
                    "side": payload["side"],
                    "quantity": payload["quantity"],
                    "reason": payload["reason"],
                    "metadata": metadata,
                }
            )
        else:
            await orders_adapter.submit_order(payload)
        self._sync_strategy_position_state(strategy, symbol)
        clear_levels = getattr(strategy, "_clear_active_exit_levels", None)
        if callable(clear_levels):
            with contextlib.suppress(Exception):
                clear_levels()
        if hasattr(strategy, "_base_exit_dispatched"):
            with contextlib.suppress(Exception):
                setattr(strategy, "_base_exit_dispatched", True)
        self._append_run_event(
            run_id,
            stage="risk",
            event_name="backtest.exit_fallback.submitted",
            message=f"{symbol} {getattr(exit_mode, 'value', exit_mode)} exit fallback submitted",
            payload={
                "symbol": symbol,
                "side": payload["side"],
                "quantity": abs(position),
                "reason": payload["reason"],
                "entry_price": entry_price,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "candle_end": candle.get("end"),
                "exit_mode": getattr(exit_mode, "value", exit_mode),
                "execution_path": "backtest_exit_fallback",
            },
        )
        self._append_log(
            log_path,
            level="info",
            message="Backtest exit fallback submitted",
            context={
                "symbol": symbol,
                "side": payload["side"],
                "quantity": abs(position),
                "reason": payload["reason"],
                "entry_price": entry_price,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "candle_end": candle.get("end"),
                "exit_mode": getattr(exit_mode, "value", exit_mode),
                "execution_path": "backtest_exit_fallback",
            },
        )
        return True

    @staticmethod
    def _normalize_precomputed_momentum_candle(feature_row: Mapping[str, Any]) -> dict[str, Any]:
        candle = dict(feature_row)
        if candle.get("ema21") is None:
            candle["ema21"] = candle.get("ema_fast")
        if candle.get("ema50") is None:
            candle["ema50"] = candle.get("ema_mid")
        if candle.get("ema200") is None:
            candle["ema200"] = candle.get("ema_slow")
        if candle.get("rsi14") is None:
            candle["rsi14"] = candle.get("rsi")
        if candle.get("atr14") is None:
            candle["atr14"] = candle.get("atr")
        if candle.get("hourly_bias") is None:
            candle["hourly_bias"] = candle.get("bias")
        if candle.get("candles_since_touch_long") is None:
            candle["candles_since_touch_long"] = candle.get("touch_count_long")
        if candle.get("candles_since_touch_short") is None:
            candle["candles_since_touch_short"] = candle.get("touch_count_short")
        candle.setdefault("interval", "5m")
        candle.setdefault("timeframe", "5m")
        candle.setdefault("is_closed", True)
        timestamp = candle.get("timestamp")
        start = candle.get("start")
        end = candle.get("end")
        if start is None and timestamp is not None:
            candle["start"] = timestamp
        if end is None and timestamp is not None:
            candle["end"] = timestamp
        return candle

    def _append_log(
        self,
        path: Path,
        *,
        level: str,
        message: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": level,
            "message": message,
            "context": context or {},
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=True, default=str) + "\n")

    def _purge_expired_logs(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(days=self._settings.log_retention_days)
        for path in self._log_dir.glob("*.jsonl"):
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            except OSError:
                continue
            if modified < cutoff:
                try:
                    path.unlink()
                except OSError:
                    continue

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def resolve_source_timeframe(timeframe: str) -> str:
        normalized = normalize_interval_token(timeframe) or "1m"
        base = normalized if normalized in {"1m", "1h", "1d", "1w", "1mo", "1y"} else "1m"
        return f"bar_{base}"

    def launch_backfill(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        root_dir = Path(__file__).resolve().parents[2]
        script_path = root_dir / "scripts" / "data" / "run_backfill.py"
        source_timeframe = self.resolve_source_timeframe(timeframe)
        command = [
            sys.executable,
            str(script_path),
            "--direct-ib",
            "--symbol",
            symbol.strip().upper(),
            "--timeframe",
            source_timeframe,
            "--start",
            start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "--end",
            end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "--output-dir",
            self._settings.market_data_root,
            "--skip-if-cached",
            "--max-span-days",
            "7",
        ]
        process = subprocess.Popen(
            command,
            cwd=root_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            text=True,
        )
        return {
            "started": True,
            "pid": process.pid,
            "command": shlex.join(command),
            "source_timeframe": source_timeframe,
            "output_dir": self._settings.market_data_root,
        }

    def _resolve_subscription(
        self, subscription_id: str | None, symbol: str | None
    ) -> _SubscriptionState | None:
        if subscription_id:
            state = self._subscriptions.get(subscription_id)
            if state is not None:
                return state
        if symbol:
            token = symbol.strip().upper()
            for state in self._subscriptions.values():
                if state.symbol.upper() == token:
                    return state
        if len(self._subscriptions) == 1:
            return next(iter(self._subscriptions.values()))
        return None

    def _subscribers_for(self, state: _SubscriptionState) -> list[MarketSubscriptionSubscriber]:
        subscribers: list[MarketSubscriptionSubscriber] = []
        now = datetime.now(UTC)
        if state.enable_dom:
            subscribers.append(
                MarketSubscriptionSubscriber(owner_id=state.owner_id, source=state.source, stream="dom", subscribed_at=now)
            )
        if state.enable_ticker:
            subscribers.append(
                MarketSubscriptionSubscriber(owner_id=state.owner_id, source=state.source, stream="ticker", subscribed_at=now)
            )
        if state.enable_bars:
            subscribers.append(
                MarketSubscriptionSubscriber(owner_id=state.owner_id, source=state.source, stream="bars", subscribed_at=now)
            )
        return subscribers

    def _append_run_event(
        self,
        run_id: str,
        *,
        stage: str,
        event_name: str,
        message: str | None = None,
        level: str = "info",
        payload: dict[str, Any] | None = None,
    ) -> None:
        event = BacktestRunEvent(
            run_id=run_id,
            timestamp=datetime.now(UTC),
            stage=stage,
            event_name=event_name,
            level=level,
            message=message,
            payload=payload or {},
        )
        bucket = self._run_events.setdefault(run_id, [])
        bucket.append(event)

    def _update_run_state(
        self,
        run_id: str,
        *,
        progress: float | None = None,
        status: str | None = None,
        status_message: str | None = None,
        processed_bars: int | None = None,
        total_bars: int | None = None,
        current_bar_time: datetime | None = None,
        live_trade_count: int | None = None,
    ) -> None:
        state = self._runs.get(run_id)
        if state is None:
            return
        if progress is not None:
            state.progress = max(0.0, min(1.0, float(progress)))
        if status is not None:
            state.status = status
        if status_message is not None:
            state.status_message = status_message
            state.progress_messages.append(
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "message": status_message,
                    "progress": state.progress,
                }
            )
            if len(state.progress_messages) > 40:
                state.progress_messages = state.progress_messages[-40:]
        if processed_bars is not None:
            state.processed_bars = max(0, int(processed_bars))
        if total_bars is not None:
            state.total_bars = max(0, int(total_bars))
        if current_bar_time is not None:
            state.current_bar_time = current_bar_time
        if live_trade_count is not None:
            state.live_trade_count = max(0, int(live_trade_count))
        state.updated_at = datetime.now(UTC)
        with state.stream_condition:
            state.stream_version += 1
            state.stream_condition.notify_all()

    @staticmethod
    def _to_run_summary(state: _BacktestRunState) -> BacktestRunSummary:
        report_summary = state.report.get("summary") if isinstance(state.report, Mapping) else {}
        order_stats = state.report.get("order_stats") if isinstance(state.report, Mapping) else {}
        return BacktestRunSummary(
            run_id=state.run_id,
            strategy_id=state.strategy_id,
            strategy_name=state.strategy_name,
            symbols=list(state.symbols),
            timeframe=state.timeframe,
            exit_profile=state.exit_profile,
            parameters=dict(state.parameters),
            status=state.status,
            progress=state.progress,
            start_time=state.start_time,
            end_time=state.end_time,
            started_at=state.started_at,
            finished_at=state.finished_at,
            created_at=state.created_at,
            updated_at=state.updated_at,
            status_message=state.status_message,
            processed_bars=state.processed_bars,
            total_bars=state.total_bars,
            current_bar_time=state.current_bar_time,
            live_trade_count=state.live_trade_count,
            total_pnl=BacktestRepository._safe_float(
                report_summary.get("total_pnl") if isinstance(report_summary, Mapping) else None
            ),
            win_rate=BacktestRepository._safe_float(
                order_stats.get("win_rate") if isinstance(order_stats, Mapping) else None
            ),
        )

    async def _restore_persisted_runs(self) -> None:
        repository = self._persistence_repository
        if repository is None:
            return
        await repository.execute(
            """
            CREATE TABLE IF NOT EXISTS backtest_runs (
                run_id VARCHAR(64) PRIMARY KEY,
                strategy_id BIGINT NULL,
                strategy_name VARCHAR(191) NOT NULL,
                symbols_json LONGTEXT NULL,
                timeframe VARCHAR(32) NOT NULL,
                status VARCHAR(32) NOT NULL,
                progress DOUBLE NOT NULL DEFAULT 0,
                start_time DATETIME NULL,
                end_time DATETIME NULL,
                started_at DATETIME NOT NULL,
                finished_at DATETIME NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                status_message TEXT NULL,
                processed_bars INT NOT NULL DEFAULT 0,
                total_bars INT NOT NULL DEFAULT 0,
                current_bar_time DATETIME NULL,
                live_trade_count INT NOT NULL DEFAULT 0,
                order_start_index INT NOT NULL DEFAULT 0,
                report_json LONGTEXT NULL,
                trades_json LONGTEXT NULL,
                events_json LONGTEXT NULL,
                progress_messages_json LONGTEXT NULL,
                log_path TEXT NULL,
                request_json LONGTEXT NULL
            )
            """.strip()
        )
        columns = await self._get_backtest_run_columns(repository)
        alters: list[str] = []
        if "strategy_id" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN strategy_id BIGINT NULL")
        if "strategy_name" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN strategy_name VARCHAR(191) NOT NULL DEFAULT 'strategy'")
        if "symbols_json" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN symbols_json LONGTEXT NULL")
        if "timeframe" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN timeframe VARCHAR(32) NOT NULL DEFAULT '1m'")
        if "status" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN status VARCHAR(32) NOT NULL DEFAULT 'running'")
        if "progress" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN progress DOUBLE NOT NULL DEFAULT 0")
        if "start_time" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN start_time DATETIME NULL")
        if "end_time" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN end_time DATETIME NULL")
        if "started_at" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN started_at DATETIME NULL")
        if "finished_at" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN finished_at DATETIME NULL")
        if "created_at" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN created_at DATETIME NULL")
        if "updated_at" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN updated_at DATETIME NULL")
        if "status_message" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN status_message TEXT NULL")
        if "processed_bars" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN processed_bars INT NOT NULL DEFAULT 0")
        if "total_bars" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN total_bars INT NOT NULL DEFAULT 0")
        if "current_bar_time" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN current_bar_time DATETIME NULL")
        if "live_trade_count" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN live_trade_count INT NOT NULL DEFAULT 0")
        if "order_start_index" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN order_start_index INT NOT NULL DEFAULT 0")
        if "report_json" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN report_json LONGTEXT NULL")
        if "trades_json" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN trades_json LONGTEXT NULL")
        if "events_json" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN events_json LONGTEXT NULL")
        if "progress_messages_json" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN progress_messages_json LONGTEXT NULL")
        if "log_path" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN log_path TEXT NULL")
        if "request_json" not in columns:
            alters.append("ALTER TABLE backtest_runs ADD COLUMN request_json LONGTEXT NULL")
        for sql in alters:
            with contextlib.suppress(Exception):
                await repository.execute(sql)
        rows = await repository.fetch_all(
            """
            SELECT
                run_id, strategy_id, strategy_name, symbols_json, timeframe, status, progress,
                start_time, end_time, started_at, finished_at, created_at, updated_at,
                status_message, processed_bars, total_bars, current_bar_time, live_trade_count,
                order_start_index, report_json, log_path, request_json
            FROM backtest_runs
            ORDER BY created_at DESC
            """
        )
        for row in rows:
            state = self._row_to_run_state(row, include_details=False)
            if state is None:
                continue
            if state.status == "running":
                state.status = "failed"
                state.finished_at = datetime.now(UTC)
                state.updated_at = state.finished_at
                state.progress = 1.0
                state.status_message = "服务重启导致回测中断。"
            self._runs[state.run_id] = state
            if state.status == "failed" and row.get("status") == "running":
                await self._persist_run_state(state, include_details=True)

    async def _persist_run_state(
        self,
        state: _BacktestRunState,
        *,
        request: BacktestRunRequest | None = None,
        include_details: bool,
    ) -> None:
        report_json = self._dump_json(state.report if include_details else None)
        trades_json = self._dump_json(
            [item.model_dump(mode="json") for item in state.trades] if include_details else None
        )
        events_json = self._dump_json(
            [item.model_dump(mode="json") for item in self._run_events.get(state.run_id, [])]
            if include_details
            else None
        )
        progress_messages_json = self._dump_json(
            list(state.progress_messages) if include_details else None
        )
        request_json = self._dump_json(request.model_dump(mode="json")) if request is not None else None
        async with self._temporary_repository() as repository:
            if repository is None:
                return
            await repository.execute(
                """
                INSERT INTO backtest_runs (
                    run_id, strategy_id, strategy_name, symbols_json, timeframe, status, progress,
                    start_time, end_time, started_at, finished_at, created_at, updated_at,
                    status_message, processed_bars, total_bars, current_bar_time, live_trade_count,
                    order_start_index, report_json, trades_json, events_json, progress_messages_json,
                    log_path, request_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    strategy_id = VALUES(strategy_id),
                    strategy_name = VALUES(strategy_name),
                    symbols_json = VALUES(symbols_json),
                    timeframe = VALUES(timeframe),
                    status = VALUES(status),
                    progress = VALUES(progress),
                    start_time = VALUES(start_time),
                    end_time = VALUES(end_time),
                    started_at = VALUES(started_at),
                    finished_at = VALUES(finished_at),
                    created_at = VALUES(created_at),
                    updated_at = VALUES(updated_at),
                    status_message = VALUES(status_message),
                    processed_bars = VALUES(processed_bars),
                    total_bars = VALUES(total_bars),
                    current_bar_time = VALUES(current_bar_time),
                    live_trade_count = VALUES(live_trade_count),
                    order_start_index = VALUES(order_start_index),
                    report_json = COALESCE(VALUES(report_json), report_json),
                    trades_json = COALESCE(VALUES(trades_json), trades_json),
                    events_json = COALESCE(VALUES(events_json), events_json),
                    progress_messages_json = COALESCE(VALUES(progress_messages_json), progress_messages_json),
                    log_path = VALUES(log_path),
                    request_json = COALESCE(VALUES(request_json), request_json)
                """,
                (
                    state.run_id,
                    state.strategy_id,
                    state.strategy_name,
                    self._dump_json(list(state.symbols)),
                    state.timeframe,
                    state.status,
                    float(state.progress),
                    state.start_time,
                    state.end_time,
                    state.started_at,
                    state.finished_at,
                    state.created_at,
                    state.updated_at,
                    state.status_message,
                    int(state.processed_bars),
                    int(state.total_bars),
                    state.current_bar_time,
                    int(state.live_trade_count),
                    int(state.order_start_index),
                    report_json,
                    trades_json,
                    events_json,
                    progress_messages_json,
                    state.log_path,
                    request_json,
                ),
            )

    async def _delete_persisted_run(self, run_id: str) -> None:
        async with self._temporary_repository() as repository:
            if repository is None:
                return
            await repository.execute("DELETE FROM backtest_runs WHERE run_id = ?", (run_id,))

    def _row_to_run_state(
        self,
        row: Mapping[str, Any],
        *,
        include_details: bool = True,
    ) -> _BacktestRunState | None:
        run_id = str(row.get("run_id") or "").strip()
        if not run_id:
            return None
        request_payload = self._decode_json(row.get("request_json"), default={})
        parameters = {}
        if isinstance(request_payload, Mapping):
            raw_parameters = request_payload.get("parameters")
            if isinstance(raw_parameters, Mapping):
                parameters = dict(raw_parameters)
        exit_profile = None
        if isinstance(request_payload, Mapping):
            raw_exit_profile = request_payload.get("exit_profile")
            if isinstance(raw_exit_profile, str) and raw_exit_profile.strip():
                exit_profile = raw_exit_profile.strip().lower()
        trades: list[BacktestTradeRecord] = []
        if include_details:
            for item in self._decode_json(row.get("trades_json"), default=[]):
                with contextlib.suppress(Exception):
                    trades.append(BacktestTradeRecord.model_validate(item))
        report = self._decode_json(row.get("report_json"), default={})
        if not include_details and isinstance(report, Mapping):
            report = {
                "generated_at": report.get("generated_at"),
                "summary": dict(report.get("summary") or {}),
                "order_stats": dict(report.get("order_stats") or {}),
                "risk_stats": dict(report.get("risk_stats") or {}),
                "conversion_stats": dict(report.get("conversion_stats") or {}),
            }
        return _BacktestRunState(
            run_id=run_id,
            strategy_id=self._coerce_optional_int(row.get("strategy_id")),
            strategy_name=str(row.get("strategy_name") or "strategy"),
            symbols=list(self._decode_json(row.get("symbols_json"), default=[])),
            timeframe=str(row.get("timeframe") or "1m"),
            exit_profile=exit_profile,
            parameters=parameters,
            status=str(row.get("status") or "failed"),
            progress=self._safe_float(row.get("progress"), 0.0),
            start_time=self._coerce_datetime(row.get("start_time")),
            end_time=self._coerce_datetime(row.get("end_time")),
            started_at=self._coerce_datetime(row.get("started_at")) or datetime.now(UTC),
            finished_at=self._coerce_datetime(row.get("finished_at")),
            created_at=self._coerce_datetime(row.get("created_at")) or datetime.now(UTC),
            updated_at=self._coerce_datetime(row.get("updated_at")) or datetime.now(UTC),
            status_message=self._coerce_optional_text(row.get("status_message")),
            processed_bars=max(0, int(self._safe_float(row.get("processed_bars"), 0))),
            total_bars=max(0, int(self._safe_float(row.get("total_bars"), 0))),
            current_bar_time=self._coerce_datetime(row.get("current_bar_time")),
            live_trade_count=max(0, int(self._safe_float(row.get("live_trade_count"), 0))),
            order_start_index=max(0, int(self._safe_float(row.get("order_start_index"), 0))),
            report=dict(report) if isinstance(report, Mapping) else {},
            trades=trades,
            log_path=self._coerce_optional_text(row.get("log_path")),
            progress_messages=(
                list(self._decode_json(row.get("progress_messages_json"), default=[]))
                if include_details
                else []
            ),
            details_loaded=include_details,
        )

    def _decode_run_events(self, payload: Any) -> list[BacktestRunEvent]:
        events: list[BacktestRunEvent] = []
        for item in self._decode_json(payload, default=[]):
            with contextlib.suppress(Exception):
                events.append(BacktestRunEvent.model_validate(item))
        return events

    @staticmethod
    def _dump_json(value: Any) -> str | None:
        if value is None:
            return None
        return json.dumps(value, ensure_ascii=True, default=BacktestRepository._json_default)

    @staticmethod
    def _json_default(value: Any) -> Any:
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if hasattr(value, "model_dump"):
            try:
                return value.model_dump(mode="json")
            except Exception:
                return value.model_dump()
        if hasattr(value, "__dict__"):
            return dict(value.__dict__)
        raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")

    @staticmethod
    def _decode_json(value: Any, *, default: Any) -> Any:
        if value in (None, ""):
            return default
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(str(value))
        except Exception:
            return default

    @staticmethod
    def _coerce_datetime(value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        with contextlib.suppress(Exception):
            parsed = datetime.fromisoformat(str(value))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        return None

    @staticmethod
    def _coerce_optional_text(value: Any) -> str | None:
        if value is None:
            return None
        token = str(value).strip()
        return token or None

    @staticmethod
    def _coerce_optional_int(value: Any) -> int | None:
        if value in (None, ""):
            return None
        with contextlib.suppress(TypeError, ValueError):
            return int(value)
        return None

    @staticmethod
    async def _get_backtest_run_columns(repository: BaseRepository) -> set[str]:
        rows = await repository.fetch_all("SHOW COLUMNS FROM backtest_runs")
        columns: set[str] = set()
        for row in rows:
            field = row.get("Field") or row.get("field")
            if field:
                columns.add(str(field))
        return columns

    @staticmethod
    def _run_background_coro(coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(coro)
            return
        loop.create_task(coro)

    def _apply_fill(self, *, symbol: str, side: str, quantity: float, price: float) -> None:
        signed_qty = quantity if side.strip().upper() in {"BUY", "BOT", "LONG"} else -quantity
        state = self._positions.setdefault(symbol, _PositionState())

        old_qty = state.quantity
        new_qty = old_qty + signed_qty
        point_value = self._point_value(symbol)

        if abs(new_qty) < 1e-12:
            closed_qty = min(abs(old_qty), abs(signed_qty))
            if closed_qty > 0 and abs(old_qty) > 0:
                self._realized_pnl += (
                    (price - state.avg_cost)
                    * closed_qty
                    * point_value
                    * (1.0 if old_qty > 0 else -1.0)
                )
            state.quantity = 0.0
            state.avg_cost = 0.0
            return

        same_direction = old_qty == 0.0 or (old_qty > 0 and signed_qty > 0) or (old_qty < 0 and signed_qty < 0)
        if same_direction:
            gross_cost = abs(old_qty) * state.avg_cost + abs(signed_qty) * price
            state.quantity = new_qty
            state.avg_cost = gross_cost / abs(new_qty)
            return

        # Position reduction or reversal.
        closed_qty = min(abs(old_qty), abs(signed_qty))
        if closed_qty > 0 and abs(old_qty) > 0:
            self._realized_pnl += (
                (price - state.avg_cost)
                * closed_qty
                * point_value
                * (1.0 if old_qty > 0 else -1.0)
            )
        if abs(signed_qty) < abs(old_qty):
            state.quantity = new_qty
            return

        state.quantity = new_qty
        state.avg_cost = price

    def _current_market_price(self, symbol: str) -> float:
        key = symbol.strip().upper()
        price = self._market_prices.get(key)
        if price is not None:
            return float(price)
        price = self._replay.current_price(key)
        self._market_prices[key] = price
        return float(price)

    def _update_market_snapshot(self, symbol: str, bar: Mapping[str, Any]) -> None:
        key = symbol.strip().upper()
        close = self._safe_float(bar.get("close"), self._replay.current_price(key))
        self._market_prices[key] = close
        self._latest_bars[key] = {
            "timestamp": bar.get("timestamp"),
            "open": self._safe_float(bar.get("open"), close),
            "high": self._safe_float(bar.get("high"), close),
            "low": self._safe_float(bar.get("low"), close),
            "close": close,
            "volume": self._safe_float(bar.get("volume"), 0.0),
        }

    @staticmethod
    def _extract_request_extra(request: OrderSubmissionRequest, key: str) -> Any:
        extra = getattr(request, "model_extra", None) or {}
        return extra.get(key)

    @staticmethod
    def _point_value(symbol: str) -> float:
        point_value = resolve_index_future_point_value(symbol)
        if point_value is None:
            return 1.0
        return float(point_value)


__all__ = ["BacktestRepository"]
