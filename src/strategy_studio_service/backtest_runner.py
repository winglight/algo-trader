"""In-process runner for Strategy Studio workflow backtests."""

from __future__ import annotations

import asyncio
import copy
import contextlib
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.common.ee_engine import (
    EEContext,
    EEMarketSnapshot,
    EEPosition,
    ee_signal_context_from_action,
    estimate_ee_atr,
    estimate_ee_atr_series,
    evaluate_ee,
    extract_ee_atr_period,
)
from src.common.node_semantics_registry import BUSINESS_NODE_SEMANTICS
from src.common.market_hours import is_us_equity_trading_day
from src.common.pricing_defaults import extract_index_future_root, resolve_index_future_point_value
from src.common.risk_runtime import market_close_protection_state, order_quantity
from src.common.runtime_baseline import build_backtest_runtime_baseline_artifact
from src.common.schemas.strategy_spec import ExitEngineSpec
from src.common.order_runner import ExecutionQuote, ExitExecutionIntent, build_exit_execution_plan
from src.common.strategy_semantics import (
    compute_trend_bias_series as _shared_compute_trend_bias_series,
    latest_trend_at_or_before as _shared_latest_trend_at_or_before,
)
from src.common.strategy_semantics.signal_rule_engine_dsl import SignalRuleEngineDslError
from src.common.strategy_semantics.indicators import atr_series as _shared_atr_series
from src.risk.pre_entry import evaluate_pre_entry_trend_risk

from .notification_channels import STUDIO_NOTIFICATIONS_REDIS_CHANNEL
from .market_data_query_client import StudioMarketDataQueryClient
from .backtest_schemas import (
    StudioBacktestBatchCreateRequest,
    StudioBacktestBatchPreviewRequest,
    StudioBacktestBatchPreviewResponse,
    StudioBacktestBatchResponse,
    StudioBacktestCompareEntry,
    StudioBacktestCompareResponse,
    StudioBacktestCompareRequest,
    StudioBacktestDataSource,
    StudioBacktestExecutionConfig,
    StudioBacktestLogEntry,
    StudioBacktestReportResponse,
    StudioBacktestReportSummaryResponse,
    StudioBacktestRunCreateRequest,
    StudioBacktestRunSummary,
    StudioBacktestTradeRecord,
)
from .backtest_repository import StudioBacktestRepository
from .schemas import StrategyStudioWorkflowValidateRequest
from .workflow_engine import (
    _adx_series as _engine_adx_series,
    _atr_series as _engine_atr_series,
    _extract_signal_rows as _engine_extract_signal_rows,
    _hma_series as _engine_hma_series,
    _percentile_linear as _engine_percentile_linear,
    _rsi_series as _engine_rsi_series,
)

BACKTEST_MARKET_TIMEZONE = "America/New_York"
_BACKTEST_MARKET_ZONE = ZoneInfo(BACKTEST_MARKET_TIMEZONE)
BACKTEST_PASS_MIN_TRADES = 30
BACKTEST_PASS_MIN_PROFIT_FACTOR = 1.05
BACKTEST_PASS_MAX_DRAWDOWN_PCT = 0.15
BACKTEST_PASS_MAX_FIRST_TRADE_DELAY_DAYS = 90
BACKTEST_COMPLETED_STATUSES = {"completed", "passed"}
BACKTEST_MAX_REPORT_SERIES_POINTS = 5000
BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS_ENV = "STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS"
BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS_DEFAULT = 5000
_FAST_SIGNAL_WORKFLOW_NODE_TYPES = frozenset(
    {
        "decision.signal_rule_engine",
        "execution.trade_signal_batch",
        "feature.indicator_pack",
        "input.market_bars",
        "risk.signal_guardrails",
        "risk.trend_guardrails",
        "risk.volatility_range_gate",
        "source.market_bars",
    }
)
IBKR_DEFAULT_FUTURES_COMMISSION = 0.85
IBKR_DEFAULT_MICRO_FUTURES_COMMISSION = 0.62
IBKR_DEFAULT_US_STOCK_PER_SHARE_COMMISSION = 0.005
IBKR_DEFAULT_US_STOCK_MIN_PER_ORDER = 1.0
IBKR_DEFAULT_US_STOCK_MAX_ORDER_PCT = 0.01
MICRO_FUTURES_ROOTS = {"MES", "MNQ", "MYM", "M2K"}
_BASIC_SIGNAL_RULE_FAST_STRATEGY_TYPES = frozenset(
    {
        "mnq_5m_buy_the_dip_mean_reversion",
        "stock_swing_trend_breakout_research",
    }
)

_TRADE_SORT_ACCESSORS = {
    "index": lambda trade: _trade_sequence_number(trade),
    "trade_id": lambda trade: trade.trade_id,
    "side": lambda trade: trade.side,
    "position": lambda trade: trade.quantity,
    "quantity": lambda trade: trade.quantity,
    "entry_time": lambda trade: trade.entry_time,
    "entry_price": lambda trade: trade.entry_price,
    "exit_time": lambda trade: trade.exit_time,
    "exit_price": lambda trade: trade.exit_price,
    "holding": lambda trade: trade.holding_seconds,
    "holding_seconds": lambda trade: trade.holding_seconds,
    "pnl": lambda trade: trade.pnl,
    "mae": lambda trade: trade.mae,
    "mfe": lambda trade: trade.mfe,
    "reason": lambda trade: trade.exit_reason,
    "exit_reason": lambda trade: trade.exit_reason,
}


def _trade_sequence_number(trade: "StudioBacktestTradeRecord") -> int:
    match = re.search(r"(\d+)$", str(trade.trade_id or ""))
    return int(match.group(1)) if match else 0


def _worker_context_value(context: Mapping[str, Any], *keys: str, default: str) -> str:
    for key in keys:
        value = context.get(key)
        if value not in (None, ""):
            return str(value)
    return default


def _trade_sort_value(value: Any) -> tuple[int, Any]:
    if value is None:
        return (1, "")
    if isinstance(value, str):
        return (0, value.lower())
    return (0, value)


@dataclass
class _OpenPosition:
    symbol: str
    side: str
    quantity: float
    entry_time: datetime
    entry_price: float
    ee_context: EEContext | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    entry_bar_index: int = 0
    mae: float = 0.0
    mfe: float = 0.0


@dataclass(frozen=True)
class _BarSubscription:
    node_id: str | None
    symbol: str
    timeframe: str
    history_lookback: str | None = None


@dataclass
class _BacktestMarketData:
    primary_symbol: str
    primary_timeframe: str
    primary_bars: list[dict[str, Any]]
    bars_by_subscription: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    subscriptions: list[_BarSubscription] = field(default_factory=list)
    coverage_warnings: list[str] = field(default_factory=list)


@dataclass
class _ReplaySession:
    cash: float
    point_value: float
    equity_peak: float
    position: _OpenPosition | None = None
    pending_signal: Mapping[str, Any] | None = None
    processed_bars: int = 0


@dataclass
class _RunState:
    request: StudioBacktestRunCreateRequest
    summary: StudioBacktestRunSummary
    logs: list[StudioBacktestLogEntry] = field(default_factory=list)
    trades: list[StudioBacktestTradeRecord] = field(default_factory=list)
    report: StudioBacktestReportResponse | None = None
    bars: list[dict[str, Any]] = field(default_factory=list)
    report_bars: list[dict[str, Any]] = field(default_factory=list)
    markers: list[dict[str, Any]] = field(default_factory=list)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    drawdown_curve: list[dict[str, Any]] = field(default_factory=list)
    buy_and_hold_curve: list[dict[str, Any]] = field(default_factory=list)
    daily_pnl: list[dict[str, Any]] = field(default_factory=list)
    daily_equity: dict[str, float] = field(default_factory=dict)
    max_drawdown: float = 0.0
    max_drawdown_pct: float = 0.0
    stream_version: int = 0
    next_log_index: int = 0
    persisted_trade_count: int = 0
    virtual_chunk_index: int = 0
    virtual_chunk_total: int = 0
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: asyncio.Task[None] | None = None


class StudioBacktestRunner:
    """Runs Studio workflow backtests and persists run artifacts to MariaDB."""

    def __init__(
        self,
        studio_service: Any,
        repository: StudioBacktestRepository | None = None,
        *,
        notification_manager: Any | None = None,
        publisher: Any | None = None,
        market_data_query_client: StudioMarketDataQueryClient | None = None,
    ) -> None:
        self._studio_service = studio_service
        self._repository = repository
        self._notification_manager = notification_manager
        self._publisher = publisher
        self._market_data_query_client = market_data_query_client
        self._runs: dict[str, _RunState] = {}
        self._run_semaphore = asyncio.Semaphore(self._configured_concurrency())
        self._bars_cache: dict[str, list[dict[str, Any]]] = {}
        self._signal_cache: dict[str, list[Mapping[str, Any] | None]] = {}
        self._signal_locks: dict[str, asyncio.Lock] = {}
        self._persist_tasks: set[asyncio.Task[None]] = set()
        self._completion_callback: Callable[[str, StudioBacktestRunCreateRequest], Awaitable[None]] | None = None
        self._credit_terminal_callback: Callable[[str, StudioBacktestRunCreateRequest, str, str | None], Awaitable[None]] | None = None

    @staticmethod
    def _configured_concurrency() -> int:
        raw = os.getenv("STRATEGY_STUDIO_BACKTEST_CONCURRENCY", "1")
        try:
            value = int(raw)
        except ValueError:
            return 1
        return min(max(value, 1), 8)

    def set_completion_callback(
        self,
        callback: Callable[[str, StudioBacktestRunCreateRequest], Awaitable[None]] | None,
    ) -> None:
        self._completion_callback = callback

    def update_market_data_query_client(
        self,
        client: StudioMarketDataQueryClient | None,
    ) -> None:
        self._market_data_query_client = client

    def set_credit_terminal_callback(
        self,
        callback: Callable[[str, StudioBacktestRunCreateRequest, str, str | None], Awaitable[None]] | None,
    ) -> None:
        self._credit_terminal_callback = callback

    async def initialize(self) -> None:
        if self._repository is None:
            return
        if str(os.getenv("STUDIO_BACKTEST_SKIP_INTERRUPTED_MARK") or "").strip().lower() in {"1", "true", "yes", "on"}:
            return
        await self._load_persisted_runs()

    async def aclose(self) -> None:
        if not self._persist_tasks:
            return
        await asyncio.gather(*list(self._persist_tasks), return_exceptions=True)

    def list_runs(
        self,
        workflow_id: str | None = None,
        *,
        status: str | None = None,
        symbol: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> list[StudioBacktestRunSummary]:
        items, _total = self.list_runs_page(
            workflow_id=workflow_id,
            status=status,
            symbol=symbol,
            tenant_id=tenant_id,
            user_id=user_id,
            page=page,
            page_size=page_size,
        )
        return items

    def list_runs_page(
        self,
        workflow_id: str | None = None,
        *,
        status: str | None = None,
        symbol: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> tuple[list[StudioBacktestRunSummary], int]:
        for state in self._runs.values():
            if not state.summary.timeframes:
                state.summary.timeframes = state.request.timeframes or [state.request.timeframe]
        items = [state.summary for state in self._runs.values()]
        if workflow_id:
            items = [item for item in items if item.workflow_id == workflow_id]
        if tenant_id or user_id:
            scoped_items = []
            for state in self._runs.values():
                context = state.request.worker_context or {}
                if tenant_id and _worker_context_value(context, "__cloudTenantId__", "cloudTenantId", default="") != tenant_id:
                    continue
                if user_id and _worker_context_value(context, "__cloudUserId__", "cloudUserId", default="") != user_id:
                    continue
                scoped_items.append(state.summary)
            scoped_ids = {item.run_id for item in scoped_items}
            items = [item for item in items if item.run_id in scoped_ids]
        normalized_status = str(status or "").strip().lower()
        if normalized_status:
            items = [item for item in items if item.status == normalized_status]
        normalized_symbol = str(symbol or "").strip().upper()
        if normalized_symbol:
            items = [
                item for item in items
                if normalized_symbol in {str(candidate).strip().upper() for candidate in item.symbols}
            ]
        sorted_items = sorted(items, key=lambda item: item.created_at, reverse=True)
        total = len(sorted_items)
        if page is None and page_size is None:
            return sorted_items, total
        normalized_page = max(int(page or 1), 1)
        normalized_page_size = min(max(int(page_size or 10), 1), 100)
        start = (normalized_page - 1) * normalized_page_size
        return sorted_items[start:start + normalized_page_size], total

    async def list_runs_page_async(
        self,
        workflow_id: str | None = None,
        *,
        status: str | None = None,
        symbol: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> tuple[list[StudioBacktestRunSummary], int]:
        if self._repository is not None:
            return await self._repository.list_runs_page(
                workflow_id=workflow_id,
                status=status,
                symbol=symbol,
                tenant_id=tenant_id,
                user_id=user_id,
                page=max(int(page or 1), 1),
                page_size=min(max(int(page_size or 10), 1), 100),
            )
        return self.list_runs_page(
            workflow_id=workflow_id,
            status=status,
            symbol=symbol,
            tenant_id=tenant_id,
            user_id=user_id,
            page=page,
            page_size=page_size,
        )

    def get_run(self, run_id: str) -> StudioBacktestRunSummary:
        return self._state(run_id).summary

    async def get_run_async(self, run_id: str) -> StudioBacktestRunSummary:
        if getattr(self, "_repository", None) is not None:
            await self._refresh_persisted_run_summary(run_id)
        return self.get_run(run_id)

    def get_run_request_payload(self, run_id: str) -> dict[str, Any]:
        return self._state(run_id).request.model_dump(mode="json", by_alias=True)

    async def get_run_request_payload_async(self, run_id: str) -> dict[str, Any]:
        if getattr(self, "_repository", None) is not None:
            await self._refresh_persisted_run_summary(run_id)
        return self.get_run_request_payload(run_id)

    def get_logs(self, run_id: str) -> list[StudioBacktestLogEntry]:
        state = self._state(run_id)
        if state.logs:
            return list(state.logs)
        return []

    async def get_logs_async(self, run_id: str) -> list[StudioBacktestLogEntry]:
        state = self._state(run_id)
        if state.logs:
            return list(state.logs)
        if self._repository is not None:
            return await self._repository.get_logs(run_id)
        return []

    def get_trades(self, run_id: str) -> list[StudioBacktestTradeRecord]:
        state = self._state(run_id)
        if state.trades:
            return list(state.trades)
        return []

    async def get_trades_async(self, run_id: str) -> list[StudioBacktestTradeRecord]:
        state = self._state(run_id)
        if state.trades:
            return list(state.trades)
        if self._repository is not None:
            return await self._repository.get_trades(run_id)
        return []

    async def get_trades_page_async(
        self,
        run_id: str,
        *,
        offset: int = 0,
        limit: int = 200,
        sort_by: str = "index",
        sort_order: str = "asc",
    ) -> tuple[list[StudioBacktestTradeRecord], int]:
        state = self._state(run_id)
        items = list(state.trades)
        if not items and self._repository is not None:
            page = await self._repository.get_trades_page(
                run_id,
                offset=offset,
                limit=limit,
                sort_by=sort_by,
                sort_order=sort_order,
            )
            if page is not None:
                return page
            items = await self._repository.get_trades(run_id)
        return self._slice_sorted_trades(items, offset=offset, limit=limit, sort_by=sort_by, sort_order=sort_order)

    def get_trades_page(
        self,
        run_id: str,
        *,
        offset: int = 0,
        limit: int = 200,
        sort_by: str = "index",
        sort_order: str = "asc",
    ) -> tuple[list[StudioBacktestTradeRecord], int]:
        items = self.get_trades(run_id)
        return self._slice_sorted_trades(items, offset=offset, limit=limit, sort_by=sort_by, sort_order=sort_order)

    @staticmethod
    def _slice_sorted_trades(
        items: list[StudioBacktestTradeRecord],
        *,
        offset: int = 0,
        limit: int = 200,
        sort_by: str = "index",
        sort_order: str = "asc",
    ) -> tuple[list[StudioBacktestTradeRecord], int]:
        normalized_sort = str(sort_by or "index").strip().lower()
        accessor = _TRADE_SORT_ACCESSORS.get(normalized_sort)
        if accessor is None:
            raise ValueError("unsupported_trade_sort")
        reverse = str(sort_order or "asc").strip().lower() == "desc"
        items.sort(key=_trade_sequence_number)
        items.sort(key=lambda trade: _trade_sort_value(accessor(trade)), reverse=reverse)
        total = len(items)
        start = max(int(offset or 0), 0)
        size = min(max(int(limit or 200), 1), 1000)
        return items[start : start + size], total

    def get_report(self, run_id: str) -> StudioBacktestReportResponse:
        state = self._state(run_id)
        if state.report is not None:
            return state.report
        raise KeyError("report_not_ready")

    async def get_report_async(self, run_id: str) -> StudioBacktestReportResponse:
        state = self._state(run_id)
        if state.report is not None:
            return state.report
        if self._repository is None:
            raise KeyError("report_not_ready")
        report = await self._repository.get_report(run_id)
        if report is None:
            raise KeyError("report_not_ready")
        return report

    def get_report_summary(self, run_id: str) -> StudioBacktestReportSummaryResponse:
        state = self._state(run_id)
        if state.report is not None:
            return self._report_summary_from_report(state.report)
        return self._report_summary_from_report(self.get_report(run_id))

    async def get_report_summary_async(self, run_id: str) -> StudioBacktestReportSummaryResponse:
        state = self._state(run_id)
        if state.report is not None:
            return self._report_summary_from_report(state.report)
        if self._repository is not None:
            summary = await self._repository.get_report_summary(run_id)
            if summary is not None:
                return summary
        return self._report_summary_from_report(await self.get_report_async(run_id))

    def get_curves(self, run_id: str) -> dict[str, list[dict[str, Any]]]:
        state = self._state(run_id)
        if state.report is not None:
            return self._compact_curves(self._curves_with_buy_and_hold(run_id, dict(state.report.curves)))
        legacy_path = self._legacy_run_file(run_id, "curves.json")
        if legacy_path is not None and legacy_path.exists():
            payload = json.loads(legacy_path.read_text(encoding="utf-8"))
            curves = dict(payload if isinstance(payload, dict) else {})
            return self._compact_curves(self._curves_with_buy_and_hold(run_id, curves))
        return self._compact_curves(self._curves_with_buy_and_hold(run_id, dict(self.get_report(run_id).curves)))

    async def get_curves_async(self, run_id: str) -> dict[str, list[dict[str, Any]]]:
        state = self._state(run_id)
        if state.report is not None:
            return await self._compact_curves_async(run_id, dict(state.report.curves))
        legacy_path = self._legacy_run_file(run_id, "curves.json")
        if legacy_path is not None and legacy_path.exists():
            payload = json.loads(legacy_path.read_text(encoding="utf-8"))
            curves = dict(payload if isinstance(payload, dict) else {})
            return await self._compact_curves_async(run_id, curves)
        if self._repository is not None:
            curves = await self._repository.get_curves(run_id, compact=True)
            if curves:
                return await self._compact_curves_async(run_id, curves)
        report = await self.get_report_async(run_id)
        return await self._compact_curves_async(run_id, dict(report.curves))

    def get_chart(self, run_id: str, *, offset: int = 0, limit: int = 500) -> dict[str, Any]:
        state = self._state(run_id)
        if state.report is not None:
            return self._slice_chart(dict(state.report.chart), offset=offset, limit=limit)
        legacy_path = self._legacy_run_file(run_id, "chart.json")
        if legacy_path is not None and legacy_path.exists():
            payload = json.loads(legacy_path.read_text(encoding="utf-8"))
            return self._slice_chart(dict(payload if isinstance(payload, dict) else {}), offset=offset, limit=limit)
        return self._slice_chart(dict(self.get_report(run_id).chart), offset=offset, limit=limit)

    async def get_chart_async(self, run_id: str, *, offset: int = 0, limit: int = 500) -> dict[str, Any]:
        state = self._state(run_id)
        if state.report is not None:
            return self._slice_chart(dict(state.report.chart), offset=offset, limit=limit)
        legacy_path = self._legacy_run_file(run_id, "chart.json")
        if legacy_path is not None and legacy_path.exists():
            payload = json.loads(legacy_path.read_text(encoding="utf-8"))
            return self._slice_chart(dict(payload if isinstance(payload, dict) else {}), offset=offset, limit=limit)
        if self._repository is not None:
            chart = await self._repository.get_chart_page(run_id, offset=offset, limit=limit)
            if chart is not None:
                return chart
        report = await self.get_report_async(run_id)
        return self._slice_chart(dict(report.chart), offset=offset, limit=limit)

    @staticmethod
    def _compact_curves(curves: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
        def compact_day(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            by_day: dict[str, float] = {}
            for row in rows:
                raw_time = row.get("time") or row.get("timestamp")
                day = str(raw_time or "")[:10]
                try:
                    value = float(row.get("value"))
                except (TypeError, ValueError):
                    continue
                if day and value == value:
                    by_day[day] = value
            return [{"time": day, "value": by_day[day]} for day in sorted(by_day)]

        return {
            "equity": compact_day(list(curves.get("equity") or [])),
            "buyAndHold": compact_day(list(curves.get("buyAndHold") or [])),
        }

    @staticmethod
    def _slice_chart(chart: dict[str, Any], *, offset: int = 0, limit: int = 500) -> dict[str, Any]:
        bars = [item for item in list(chart.get("bars") or []) if isinstance(item, Mapping)]
        markers = [item for item in list(chart.get("markers") or []) if isinstance(item, Mapping)]
        total = len(bars)
        start = max(int(offset or 0), 0)
        size = min(max(int(limit or 500), 1), 20000)
        selected = bars[start : start + size]
        selected_times = {
            str(item.get("timestamp") or item.get("time") or "")
            for item in selected
            if item.get("timestamp") or item.get("time")
        }
        selected_markers = [
            dict(item)
            for item in markers
            if not selected_times or str(item.get("time") or item.get("timestamp") or "") in selected_times
        ]
        return {
            "bars": [dict(item) for item in selected],
            "markers": selected_markers,
            "offset": start,
            "limit": size,
            "total": total,
        }

    def _curves_with_buy_and_hold(
        self,
        run_id: str,
        curves: dict[str, list[dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        if curves.get("buyAndHold"):
            return curves
        state = self._state(run_id)
        bars = state.bars or self._load_persisted_chart_bars(run_id)
        buy_and_hold = self._build_buy_and_hold_curve_from_inputs(
            bars,
            state.trades or self.get_trades(run_id),
            state.request,
        )
        if buy_and_hold:
            curves["buyAndHold"] = buy_and_hold
        return curves

    async def _compact_curves_async(
        self,
        run_id: str,
        curves: dict[str, list[dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        return self._compact_curves(await self._curves_with_buy_and_hold_async(run_id, curves))

    async def _curves_with_buy_and_hold_async(
        self,
        run_id: str,
        curves: dict[str, list[dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        if curves.get("buyAndHold"):
            return curves
        state = self._state(run_id)
        bars = state.bars or await self._load_persisted_chart_bars_async(run_id)
        trades = state.trades or await self.get_trades_async(run_id)
        buy_and_hold = self._build_buy_and_hold_curve_from_inputs(bars, trades, state.request)
        if buy_and_hold:
            curves["buyAndHold"] = buy_and_hold
        return curves

    def _load_persisted_chart_bars(self, run_id: str) -> list[dict[str, Any]]:
        state = self._state(run_id)
        if state.report is not None:
            bars = state.report.chart.get("bars") if isinstance(state.report.chart, Mapping) else None
            return [dict(item) for item in list(bars or []) if isinstance(item, Mapping)]
        legacy_path = self._legacy_run_file(run_id, "chart.json")
        if legacy_path is not None and legacy_path.exists():
            payload = json.loads(legacy_path.read_text(encoding="utf-8"))
            chart = payload if isinstance(payload, Mapping) else {}
            bars = chart.get("bars")
            return [dict(item) for item in list(bars or []) if isinstance(item, Mapping)]
        try:
            report = self.get_report(run_id)
        except KeyError:
            return []
        bars = report.chart.get("bars") if isinstance(report.chart, Mapping) else None
        return [dict(item) for item in list(bars or []) if isinstance(item, Mapping)]

    async def _load_persisted_chart_bars_async(self, run_id: str) -> list[dict[str, Any]]:
        state = self._state(run_id)
        if state.report is not None:
            bars = state.report.chart.get("bars") if isinstance(state.report.chart, Mapping) else None
            return [dict(item) for item in list(bars or []) if isinstance(item, Mapping)]
        legacy_path = self._legacy_run_file(run_id, "chart.json")
        if legacy_path is not None and legacy_path.exists():
            payload = json.loads(legacy_path.read_text(encoding="utf-8"))
            chart = payload if isinstance(payload, Mapping) else {}
            bars = chart.get("bars")
            return [dict(item) for item in list(bars or []) if isinstance(item, Mapping)]
        if self._repository is not None:
            return await self._repository.get_chart_bars(run_id)
        try:
            report = self.get_report(run_id)
        except KeyError:
            return []
        bars = report.chart.get("bars") if isinstance(report.chart, Mapping) else None
        return [dict(item) for item in list(bars or []) if isinstance(item, Mapping)]

    @staticmethod
    def _report_summary_from_report(report: StudioBacktestReportResponse) -> StudioBacktestReportSummaryResponse:
        return StudioBacktestReportSummaryResponse(
            runId=report.run_id,
            batchId=report.batch_id,
            workflow=report.workflow,
            window=report.window,
            universe=report.universe,
            execution=report.execution,
            orders=report.orders,
            trades=report.trades,
            exitEngine=report.exit_engine,
            request=report.request,
            notes=report.notes,
            generatedAt=report.generated_at,
        )

    async def create_run(self, request: StudioBacktestRunCreateRequest) -> StudioBacktestRunSummary:
        if not self._studio_service.are_user_workers_enabled():
            raise ValueError("Strategy Studio workers are disabled")
        workflow = await self._resolve_backtest_workflow(request)
        workflow = self._apply_node_overrides(workflow, request.parameters.node_overrides)
        workflow = self._require_valid_workflow(workflow)
        request.workflow_snapshot = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
        run_id = f"sbt_{uuid4().hex[:12]}"
        workflow_version = request.workflow_version
        if workflow_version is None:
            with contextlib.suppress(Exception):
                workflow_detail = await self._studio_service.get_workflow_detail(workflow.workflow_id)
                workflow_version = getattr(workflow_detail, "version_number", None)
                request.workflow_version = workflow_version
        inferred_timeframes = [item.timeframe for item in self._derive_bar_subscriptions(workflow, request)]
        request.timeframes = list(dict.fromkeys([request.timeframe, *request.timeframes, *inferred_timeframes]))
        spec_hash = request.spec_hash or self._fingerprint(
            {
                "workflow": workflow.model_dump(mode="json", by_alias=True),
                "symbols": request.symbols,
                "timeframe": request.timeframe,
                "timeframes": request.timeframes,
                "start": request.start_time.isoformat(),
                "end": request.end_time.isoformat(),
                "exitEngine": request.exit_engine.model_dump(mode="json", by_alias=True),
                "execution": request.execution.model_dump(mode="json", by_alias=True),
                "parameters": request.parameters.model_dump(mode="json", by_alias=True),
            }
        )
        now = datetime.now(UTC)
        summary = StudioBacktestRunSummary(
            runId=run_id,
            batchId=request.batch_id,
            workflowId=request.workflow_id or workflow.workflow_id,
            workflowVersion=workflow_version,
            strategyName=request.name or workflow.name,
            symbols=request.symbols,
            timeframe=request.timeframe,
            timeframes=request.timeframes or [request.timeframe],
            startTime=request.start_time,
            endTime=request.end_time,
            eeVariantId=request.exit_engine.override_id or request.exit_engine.source,
            status="queued",
            progress=0.0,
            processedBars=0,
            totalBars=0,
            currentBarTime=None,
            liveTradeCount=0,
            statusMessage="Backtest queued.",
            totalPnl=None,
            winRate=None,
            specHash=spec_hash,
            createdAt=now,
            startedAt=None,
            finishedAt=None,
            updatedAt=now,
            error=None,
        )
        state = _RunState(request=request, summary=summary)
        self._runs[run_id] = state
        await self._persist_run_now(run_id)
        state.task = self._create_run_task(run_id)
        return summary

    def _require_valid_workflow(self, workflow: Any) -> Any:
        response = self._studio_service.validate_workflow(
            StrategyStudioWorkflowValidateRequest(workflow=workflow)
        )
        blocking = [item for item in response.issues if item.severity == "error"]
        if blocking:
            detail = "; ".join(f"{item.path}: {item.message}" for item in blocking)
            raise ValueError(f"Workflow validation failed before backtest submission: {detail}")
        normalized = response.normalized_workflow
        return normalized.model_copy(deep=True) if hasattr(normalized, "model_copy") else copy.deepcopy(normalized)

    async def _resolve_backtest_workflow(self, request: StudioBacktestRunCreateRequest) -> Any:
        if request.workflow_snapshot is None and request.workflow_version is not None:
            get_version_detail = getattr(self._studio_service, "get_workflow_version_detail", None)
            if callable(get_version_detail):
                detail = await get_version_detail(request.workflow_id, int(request.workflow_version))
                workflow = detail.workflow
                if hasattr(workflow, "model_copy"):
                    return workflow.model_copy(deep=True)
                return copy.deepcopy(workflow)
        return self._studio_service._resolve_workflow_definition(
            context=None,
            workflow_id=request.workflow_id,
            inline_workflow=request.workflow_snapshot,
        )

    async def _run_via_user_worker_queue(self, run_id: str) -> None:
        state = self._state(run_id)
        user_key = self._studio_service.resolve_worker_user_key(worker_context=state.request.worker_context)

        async def _run() -> None:
            if self._studio_service.is_worker_pool_enabled():
                await self._studio_service.dispatch_backtest_to_worker_pool(run_id)
                await self._refresh_persisted_run_summary(run_id)
            else:
                await self._run(run_id)

        await self._studio_service.enqueue_user_worker_job(
            user_key=user_key,
            job_id=run_id,
            job_type="backtest_run",
            run=_run,
            context=state.request.worker_context,
        )

    def _create_run_task(self, run_id: str) -> asyncio.Task[None]:
        task = asyncio.create_task(
            self._run_via_user_worker_queue(run_id),
            name=f"studio-backtest-run:{run_id}",
        )

        def _log_task_result(done: asyncio.Task[None]) -> None:
            try:
                done.result()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                state = self._runs.get(run_id)
                if state is not None and state.summary.status in {"queued", "running"}:
                    now = datetime.now(UTC)
                    state.summary.status = "failed"
                    state.summary.status_message = f"Backtest scheduler failed: {exc}"
                    state.summary.error = str(exc)
                    state.summary.finished_at = now
                    state.summary.updated_at = now
                    state.logs.append(
                        StudioBacktestLogEntry(
                            timestamp=now,
                            level="error",
                            message=f"Backtest scheduler failed: {exc}",
                            context={},
                        )
                    )
                    self._persist_state(run_id)

        task.add_done_callback(_log_task_result)
        return task

    async def _refresh_persisted_run_summary(self, run_id: str) -> None:
        if self._repository is None:
            return
        request, summary = await self._repository.get_state(run_id)
        state = self._runs.get(run_id)
        if state is None:
            self._runs[run_id] = _RunState(request=request, summary=summary)
        else:
            previous = state.summary.model_dump(mode="json", by_alias=True)
            current = summary.model_dump(mode="json", by_alias=True)
            state.request = request
            state.summary = summary
            if current != previous:
                state.stream_version += 1

    async def rerun(self, run_id: str) -> StudioBacktestRunSummary:
        request = self._state(run_id).request.model_copy(deep=True)
        request.batch_id = None
        return await self.create_run(request)

    async def cancel_run(self, run_id: str) -> StudioBacktestRunSummary:
        state = self._state(run_id)
        if state.summary.status in {"queued", "running"} and self._studio_service.is_worker_pool_enabled():
            await self._studio_service.cancel_worker_pool_job("backtests", run_id)
        task = state.task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if state.summary.status not in {"completed", "passed", "failed", "cancelled"}:
            state.summary.status = "cancelled"
            state.summary.status_message = "Backtest cancelled."
            state.summary.finished_at = datetime.now(UTC)
            state.summary.updated_at = state.summary.finished_at
            await self._persist_run_now(run_id)
            await self._notify(run_id)
        return state.summary

    async def delete_run(self, run_id: str) -> bool:
        return bool(await self.delete_runs([run_id]))

    async def delete_runs(
        self,
        run_ids: list[str],
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[str]:
        normalized = [run_id for run_id in dict.fromkeys(str(item).strip() for item in run_ids if str(item).strip())]
        if not normalized:
            return []
        if tenant_id or user_id:
            allowed: list[str] = []
            for run_id in normalized:
                state = self._runs.get(run_id)
                if state is None and self._repository is not None:
                    try:
                        request, summary = await self._repository.get_state(run_id)
                    except KeyError:
                        continue
                    state = self._runs.get(run_id) or _RunState(request=request, summary=summary)
                if state is None:
                    continue
                context = state.request.worker_context or {}
                if tenant_id and _worker_context_value(context, "__cloudTenantId__", "cloudTenantId", default="") != tenant_id:
                    continue
                if user_id and _worker_context_value(context, "__cloudUserId__", "cloudUserId", default="") != user_id:
                    continue
                allowed.append(run_id)
            normalized = allowed
            if not normalized:
                return []
        for run_id in normalized:
            state = self._runs.get(run_id)
            if state is not None and state.summary.status in {"queued", "running"}:
                await self.cancel_run(run_id)
            self._runs.pop(run_id, None)
        if self._repository is not None:
            return await self._repository.delete_runs(normalized, tenant_id=tenant_id, user_id=user_id)
        return normalized

    def progress_payload(self, run_id: str) -> dict[str, Any]:
        state = self._state(run_id)
        return {
            "run": state.summary.model_dump(mode="json", by_alias=True),
            "messages": [item.model_dump(mode="json") for item in state.logs[-12:]],
            "recentLogs": [item.model_dump(mode="json") for item in state.logs[-12:]],
            "streamVersion": state.stream_version,
        }

    async def progress_payload_async(self, run_id: str) -> dict[str, Any]:
        if not hasattr(self, "_runs"):
            return self.progress_payload(run_id)
        repository = getattr(self, "_repository", None)
        if repository is not None:
            await self._refresh_persisted_run_summary(run_id)
        state = self._state(run_id)
        logs = state.logs[-12:]
        if repository is not None:
            persisted_logs = await repository.get_logs(run_id)
            if persisted_logs:
                logs = persisted_logs[-12:]
        return {
            "run": state.summary.model_dump(mode="json", by_alias=True),
            "messages": [item.model_dump(mode="json") for item in logs],
            "recentLogs": [item.model_dump(mode="json") for item in logs],
            "streamVersion": state.stream_version,
        }

    @staticmethod
    def _report_duration_days(report: StudioBacktestReportSummaryResponse) -> float:
        start_raw = str(report.window.get("startTime") or "").strip()
        end_raw = str(report.window.get("endTime") or "").strip()
        if not start_raw or not end_raw:
            return 0.0
        try:
            start_at = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
            end_at = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        return max((end_at - start_at).total_seconds(), 0.0) / 86400.0

    @staticmethod
    def _annualized_return(
        *,
        initial_cash: float,
        ending_equity: float,
        total_return: float,
        duration_days: float,
    ) -> float:
        if initial_cash <= 0 or ending_equity <= 0 or duration_days < 1.0:
            return total_return
        return (ending_equity / initial_cash) ** (365.25 / duration_days) - 1.0

    @staticmethod
    def _commission_to_pnl_ratio(total_commission: float, total_pnl: float) -> float:
        denominator = abs(total_pnl)
        if denominator <= 1e-9:
            return 0.0
        return total_commission / denominator

    @staticmethod
    def _calmar_ratio(annualized_return: float, max_drawdown_pct: float) -> float:
        if max_drawdown_pct <= 1e-9:
            return 0.0
        return annualized_return / max_drawdown_pct

    @staticmethod
    def _daily_returns_from_equity_curve(
        equity_curve: list[dict[str, Any]],
        *,
        initial_cash: float,
    ) -> list[float]:
        if initial_cash <= 0:
            return []
        daily_equity: dict[str, float] = {}
        for point in equity_curve:
            raw_time = point.get("time") or point.get("timestamp")
            day = str(raw_time or "")[:10]
            equity_value = float(point.get("value") or 0.0)
            if day:
                daily_equity[day] = equity_value
        if not daily_equity:
            return []
        returns: list[float] = []
        prior_equity = initial_cash
        for day in sorted(daily_equity):
            equity_value = daily_equity[day]
            if prior_equity > 0:
                returns.append((equity_value - prior_equity) / prior_equity)
            prior_equity = equity_value
        return returns

    @staticmethod
    def _daily_returns_from_daily_equity(
        daily_equity: Mapping[str, float],
        *,
        initial_cash: float,
    ) -> list[float]:
        if initial_cash <= 0 or not daily_equity:
            return []
        returns: list[float] = []
        prior_equity = initial_cash
        for day in sorted(daily_equity):
            equity_value = float(daily_equity[day])
            if prior_equity > 0:
                returns.append((equity_value - prior_equity) / prior_equity)
            prior_equity = equity_value
        return returns

    @staticmethod
    def _risk_adjusted_metrics_from_daily_returns(daily_returns: list[float]) -> tuple[float, float]:
        if len(daily_returns) < 2:
            return 0.0, 0.0
        mean_return = sum(daily_returns) / len(daily_returns)
        variance = sum((value - mean_return) ** 2 for value in daily_returns) / (len(daily_returns) - 1)
        std_dev = math.sqrt(max(variance, 0.0))
        sharpe_ratio = (mean_return / std_dev) * math.sqrt(252.0) if std_dev > 1e-12 else 0.0
        downside = [value for value in daily_returns if value < 0]
        if len(downside) >= 2:
            downside_mean = sum(downside) / len(downside)
            downside_variance = sum((value - downside_mean) ** 2 for value in downside) / (len(downside) - 1)
            downside_dev = math.sqrt(max(downside_variance, 0.0))
        else:
            downside_dev = 0.0
        sortino_ratio = (mean_return / downside_dev) * math.sqrt(252.0) if downside_dev > 1e-12 else 0.0
        return sharpe_ratio, sortino_ratio

    async def wait_for_update(self, run_id: str, last_version: int, timeout: float = 15.0) -> dict[str, Any]:
        state = self._state(run_id)
        deadline = datetime.now(UTC) + timedelta(seconds=max(timeout, 0.1))
        while state.stream_version <= last_version and datetime.now(UTC) < deadline:
            wait_timeout = min(1.0, max((deadline - datetime.now(UTC)).total_seconds(), 0.1))
            async with state.condition:
                if state.stream_version <= last_version:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(state.condition.wait(), timeout=wait_timeout)
            if self._repository is not None and state.stream_version <= last_version:
                await self._refresh_persisted_run_summary(run_id)
                state = self._state(run_id)
        return await self.progress_payload_async(run_id)

    def compare(self, request: StudioBacktestCompareRequest) -> StudioBacktestCompareResponse:
        return self._compare_from_reports(request, self.get_report_summary)

    async def compare_async(self, request: StudioBacktestCompareRequest) -> StudioBacktestCompareResponse:
        async def load_report(run_id: str) -> StudioBacktestReportSummaryResponse:
            return await self.get_report_summary_async(run_id)

        return await self._compare_from_reports_async(request, load_report)

    def _compare_from_reports(
        self,
        request: StudioBacktestCompareRequest,
        load_report: Callable[[str], StudioBacktestReportSummaryResponse],
    ) -> StudioBacktestCompareResponse:
        entries: list[StudioBacktestCompareEntry] = []
        for run_id in request.run_ids:
            run = self.get_run(run_id)
            if run.status not in BACKTEST_COMPLETED_STATUSES:
                raise ValueError(f"Backtest run {run_id} is not completed and cannot be compared")
            report = load_report(run_id)
            entries.append(self._compare_entry(run_id, run, report))
        best = max(entries, key=lambda item: item.annualized_return, default=None)
        return StudioBacktestCompareResponse(items=entries, bestRunId=best.run_id if best else None)

    async def _compare_from_reports_async(
        self,
        request: StudioBacktestCompareRequest,
        load_report: Callable[[str], Awaitable[StudioBacktestReportSummaryResponse]],
    ) -> StudioBacktestCompareResponse:
        entries: list[StudioBacktestCompareEntry] = []
        for run_id in request.run_ids:
            run = self.get_run(run_id)
            if run.status not in BACKTEST_COMPLETED_STATUSES:
                raise ValueError(f"Backtest run {run_id} is not completed and cannot be compared")
            report = await load_report(run_id)
            entries.append(self._compare_entry(run_id, run, report))
        best = max(entries, key=lambda item: item.annualized_return, default=None)
        return StudioBacktestCompareResponse(items=entries, bestRunId=best.run_id if best else None)

    def _compare_entry(
        self,
        run_id: str,
        run: StudioBacktestRunSummary,
        report: StudioBacktestReportSummaryResponse,
    ) -> StudioBacktestCompareEntry:
        execution = report.execution
        trades = report.trades
        initial_cash = float(execution.get("initialCash") or 0.0)
        ending_equity = float(execution.get("endingEquity") or 0.0)
        total_return = float(execution.get("totalReturn") or 0.0)
        duration_days = max(self._report_duration_days(report), 0.0)
        annualized_return = execution.get("annualizedReturn")
        if annualized_return is None:
            annualized_return = self._annualized_return(
                initial_cash=initial_cash,
                ending_equity=ending_equity,
                total_return=total_return,
                duration_days=duration_days,
            )
        max_drawdown_pct = execution.get("maxDrawdownPct")
        if max_drawdown_pct is None:
            max_drawdown_pct = (
                float(execution.get("maxDrawdown") or 0.0) / initial_cash
                if initial_cash > 0
                else 0.0
            )
        calmar_ratio = execution.get("calmarRatio")
        if calmar_ratio is None:
            calmar_ratio = self._calmar_ratio(float(annualized_return or 0.0), float(max_drawdown_pct or 0.0))
        sharpe_ratio = float(execution.get("sharpeRatio") or 0.0)
        sortino_ratio = float(execution.get("sortinoRatio") or 0.0)
        commission_to_pnl_ratio = execution.get("commissionToPnlRatio")
        if commission_to_pnl_ratio is None:
            commission_to_pnl_ratio = self._commission_to_pnl_ratio(
                float(execution.get("commission") or 0.0),
                float(execution.get("totalPnl") or 0.0),
            )
        trades_per_year = trades.get("tradesPerYear")
        if trades_per_year is None:
            trades_per_year = int(trades.get("total") or 0) * 365.25 / duration_days if duration_days > 0 else 0.0
        expectancy_per_trade = trades.get("expectancyPerTrade")
        if expectancy_per_trade is None:
            total_trades = int(trades.get("total") or 0)
            expectancy_per_trade = float(execution.get("totalPnl") or 0.0) / total_trades if total_trades > 0 else 0.0
        largest_loss_pct = trades.get("largestLossPct")
        if largest_loss_pct is None:
            largest_loss_pct = (
                float(trades.get("largestLoss") or 0.0) / initial_cash
                if initial_cash > 0
                else 0.0
            )
        return StudioBacktestCompareEntry(
            runId=run_id,
            workflowId=str(report.workflow.get("workflowId") or ""),
            workflowVersion=(
                report.workflow.get("workflowVersion")
                or getattr(run, "workflow_version", None)
                or report.request.get("workflowVersion")
            ),
            strategyName=str(report.workflow.get("name") or ""),
            symbols=list(report.universe.get("symbols") or []),
            timeframe=str(report.universe.get("timeframe") or ""),
            eeVariantId=report.exit_engine.get("variantId"),
            annualizedReturn=float(annualized_return or 0.0),
            calmarRatio=float(calmar_ratio or 0.0),
            sharpeRatio=sharpe_ratio,
            sortinoRatio=sortino_ratio,
            totalPnl=float(execution.get("totalPnl") or 0),
            commissionToPnlRatio=float(commission_to_pnl_ratio or 0.0),
            maxDrawdownPct=float(max_drawdown_pct or 0.0),
            winRate=float(trades.get("winRate") or 0),
            profitFactor=float(trades.get("profitFactor") or 0),
            tradesPerYear=float(trades_per_year or 0.0),
            expectancyPerTrade=float(expectancy_per_trade or 0.0),
            avgHoldingSeconds=float(trades.get("avgHoldingSeconds") or 0),
            largestWin=float(trades.get("largestWin") or 0),
            largestLossPct=float(largest_loss_pct or 0.0),
            eeTriggerCounts=dict(report.exit_engine.get("triggerCounts") or {}),
        )

    def preview_batch(self, request: StudioBacktestBatchPreviewRequest) -> StudioBacktestBatchPreviewResponse:
        symbols = [item.strip().upper() for item in request.symbols if item.strip()]
        timeframes = [item.strip() for item in request.timeframes if item.strip()] or ["1m"]
        variants = request.exit_engine_variants or [{"id": "spec", "source": "spec"}]
        grid_keys = list(request.parameter_grid.keys())
        grid_values = [request.parameter_grid[key] or [None] for key in grid_keys]
        candidates: list[dict[str, Any]] = []
        for symbol, timeframe, window, variant, values in product(
            symbols,
            timeframes,
            request.windows,
            variants,
            product(*grid_values) if grid_values else [()],
        ):
            parameter_values = {
                key: value for key, value in zip(grid_keys, values, strict=False) if value is not None
            }
            candidates.append(
                {
                    "candidateId": f"cand_{len(candidates) + 1:04d}",
                    "workflowId": request.workflow_id,
                    "symbols": [symbol],
                    "timeframe": timeframe,
                    "startTime": window.get("startTime"),
                    "endTime": window.get("endTime"),
                    "exitEngine": variant,
                    "parameters": {"workflowVariables": parameter_values},
                }
            )
        return StudioBacktestBatchPreviewResponse(candidates=candidates, total=len(candidates))

    async def create_batch(self, request: StudioBacktestBatchCreateRequest) -> StudioBacktestBatchResponse:
        if not request.start_immediately:
            raise ValueError(
                "Deferred backtest batch start is not supported; set startImmediately=true."
            )
        batch_id = f"sbtb_{uuid4().hex[:10]}"
        run_ids: list[str] = []
        for item in request.items:
            payload = {
                **item,
                "workflowId": item.get("workflowId") or request.workflow_id,
                "batchId": batch_id,
            }
            run_request = StudioBacktestRunCreateRequest.model_validate(payload)
            run = await self.create_run(run_request)
            run_ids.append(run.run_id)
        return StudioBacktestBatchResponse(
            batchId=batch_id,
            runIds=run_ids,
            status="running" if request.start_immediately else "queued",
            total=len(run_ids),
        )

    async def _run(self, run_id: str) -> None:
        state = self._state(run_id)
        request = state.request
        async with self._run_semaphore:
            await self._run_locked(run_id, state, request)

    async def _run_locked(
        self,
        run_id: str,
        state: _RunState,
        request: StudioBacktestRunCreateRequest,
    ) -> None:
        try:
            await self._set_status(run_id, "running", 0.02, "Loading workflow and bars.")
            loading_done = asyncio.Event()
            loading_heartbeat = asyncio.create_task(
                self._heartbeat_status(
                    run_id,
                    loading_done,
                    "Loading workflow and bars",
                    start_progress=0.02,
                    end_progress=0.08,
                )
            )
            workflow = await self._resolve_backtest_workflow(request)
            workflow = self._apply_node_overrides(workflow, request.parameters.node_overrides)
            workflow = self._project_workflow_symbols_for_backtest(workflow, request)
            interval_seconds = max(self._timeframe_seconds(request.timeframe), 1)
            estimated_bars = int(math.ceil((request.end_time - request.start_time).total_seconds() / interval_seconds)) + 1
            if estimated_bars > self._configured_full_workflow_signal_max_bars() > 0:
                # Virtual chunks load their own bars and publish their own progress.  Do
                # not leave the initial loading heartbeat running: it would otherwise
                # overwrite the completed result with a stale loading message.
                loading_done.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await loading_heartbeat
                state.summary.total_bars = estimated_bars
                state.summary.status_message = "Planning internal backtest batches."
                await self._persist_run_now(run_id)
                ee_spec = self._resolve_ee_spec(workflow, request)
                await self._replay_virtual_chunks(run_id, workflow, request, ee_spec, total_bars=estimated_bars)
                report = self._build_report(run_id, workflow)
                state.report = report
                state.summary.progress = 1.0
                state.summary.finished_at = datetime.now(UTC)
                state.summary.updated_at = state.summary.finished_at
                state.summary.live_trade_count = len(state.trades)
                state.summary.total_pnl = float(report.execution.get("totalPnl") or 0)
                state.summary.win_rate = float(report.trades.get("winRate") or 0)
                state.summary.evaluation = self._evaluate_backtest_result(report)
                state.summary.status = "passed" if bool(state.summary.evaluation.get("passed")) else "completed"
                state.summary.status_message = "Backtest completed."
                await self._persist_pending_trades(run_id)
                if self._repository is not None:
                    await self._repository.save_report(run_id, report)
                    await self._repository.save_run(request=state.request, summary=state.summary)
                await self._notify(run_id)
                await self._push_result_notification(run_id)
                return
            try:
                market_data = await self._load_market_data(workflow, request)
                bars = market_data.primary_bars
            finally:
                loading_done.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await loading_heartbeat
            if not bars:
                raise ValueError(
                    "No historical bars are available from studio-market-data for the requested symbol/timeframe/date range."
                )
            state.bars = bars
            state.summary.total_bars = len(bars)
            state.summary.status_message = f"Loaded {len(bars)} bars."
            state.summary.progress = 0.08
            state.summary.updated_at = datetime.now(UTC)
            await self._persist_run_now(run_id)
            await self._notify(run_id)
            ee_spec = self._resolve_ee_spec(workflow, request)
            await self._append_log(
                run_id,
                "info",
                "Backtest replay started",
                {
                    "bars": len(bars),
                    "subscriptions": [
                        {
                            "nodeId": item.node_id,
                            "symbol": item.symbol,
                            "timeframe": item.timeframe,
                        }
                        for item in market_data.subscriptions
                    ],
                },
            )
            for warning in market_data.coverage_warnings:
                await self._append_log(run_id, "warning", warning, {})
            if len(bars) > self._configured_full_workflow_signal_max_bars() > 0:
                await self._replay_virtual_chunks(run_id, workflow, request, ee_spec, total_bars=len(bars))
            else:
                await self._replay(run_id, workflow, market_data, ee_spec)
            report = self._build_report(run_id, workflow)
            state.report = report
            state.summary.progress = 1.0
            state.summary.finished_at = datetime.now(UTC)
            state.summary.updated_at = state.summary.finished_at
            state.summary.live_trade_count = len(state.trades)
            state.summary.total_pnl = float(report.execution.get("totalPnl") or 0)
            state.summary.win_rate = float(report.trades.get("winRate") or 0)
            evaluation = self._evaluate_backtest_result(report)
            state.summary.evaluation = evaluation
            state.summary.status = "passed" if bool(evaluation.get("passed")) else "completed"
            state.summary.status_message = "Backtest passed." if state.summary.status == "passed" else "Backtest completed."
            baseline_artifact = build_backtest_runtime_baseline_artifact(report, run_id=run_id)
            await self._persist_pending_trades(run_id)
            if self._repository is not None:
                await self._repository.save_report(run_id, report)
                await self._repository.save_run(request=state.request, summary=state.summary)
            with contextlib.suppress(Exception):
                await self._append_log(run_id, "info", "Backtest completed", {"trades": len(state.trades)})
            with contextlib.suppress(Exception):
                await self._studio_service.update_workflow_runtime_baseline(
                    request.workflow_id,
                    baseline_artifact,
                )
            await self._run_completion_callback(run_id, request)
            state.report = None
            await self._notify(run_id)
            await self._push_result_notification(run_id)
        except asyncio.CancelledError:
            state.summary.status = "cancelled"
            state.summary.finished_at = datetime.now(UTC)
            state.summary.updated_at = state.summary.finished_at
            state.summary.status_message = "Backtest cancelled."
            await self._persist_run_now(run_id)
            await self._notify(run_id)
            await self._credit_terminal_report(run_id, request, "cancelled", None)
            await self._push_result_notification(run_id)
        except Exception as exc:
            state.summary.status = "failed"
            state.summary.progress = 1.0
            state.summary.finished_at = datetime.now(UTC)
            state.summary.updated_at = state.summary.finished_at
            state.summary.status_message = "Backtest failed."
            state.summary.error = str(exc)
            await self._append_log(run_id, "error", str(exc), {})
            await self._persist_run_now(run_id)
            await self._notify(run_id)
            await self._credit_terminal_report(run_id, request, "failed", str(exc))
            await self._push_result_notification(run_id, error=str(exc))

    async def _credit_terminal_report(
        self,
        run_id: str,
        request: StudioBacktestRunCreateRequest,
        status: str,
        error: str | None,
    ) -> None:
        if self._credit_terminal_callback is None:
            return
        try:
            await self._credit_terminal_callback(run_id, request, status, error)
        except Exception as exc:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await self._append_log(
                    run_id,
                    "warning",
                    "Cloud credit terminal refund report failed",
                    {"error": str(exc)},
                )

    async def _run_completion_callback(self, run_id: str, request: StudioBacktestRunCreateRequest) -> None:
        if self._completion_callback is None:
            return
        try:
            await self._completion_callback(run_id, request)
        except Exception as exc:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await self._append_log(
                    run_id,
                    "warning",
                    "Post-run analysis scheduling failed",
                    {"error": str(exc), "analysis": "monte_carlo"},
                )

    async def _replay_virtual_chunks(
        self,
        run_id: str,
        workflow: Any,
        request: StudioBacktestRunCreateRequest,
        ee_spec: ExitEngineSpec | None,
        *,
        total_bars: int,
    ) -> None:
        """Replay a long request in private windows without creating child runs."""
        limit = self._configured_full_workflow_signal_max_bars()
        subscriptions = self._derive_bar_subscriptions(workflow, request)
        windows = self._virtual_chunk_windows(request, subscriptions, limit=limit)
        subscription_keys = {(item.symbol, item.timeframe) for item in subscriptions}
        needs_higher_timeframe_context = len(subscription_keys) > 1
        state = self._state(run_id)
        session: _ReplaySession | None = None
        completed_chunks = 0
        last_bar: dict[str, Any] | None = None
        for index, (start, end) in enumerate(windows, start=1):
            chunk_request = request.model_copy(deep=True)
            chunk_request.start_time = start
            chunk_request.end_time = end
            try:
                market_data = await self._load_market_data(
                    workflow,
                    chunk_request,
                    higher_timeframe_context_start=(request.start_time if needs_higher_timeframe_context else None),
                )
            except Exception as exc:
                if not self._is_empty_historical_window_error(exc):
                    raise
                await self._append_log(run_id, "warning", "Skipping internal backtest batch with no cached bars", {
                    "chunkIndex": index, "chunkTotal": len(windows),
                    "start": start.isoformat(), "end": end.isoformat(), "reason": str(exc),
                })
                continue
            bars = market_data.primary_bars
            if not bars:
                await self._append_log(run_id, "warning", "Skipping internal backtest batch with no cached bars", {
                    "chunkIndex": index, "chunkTotal": len(windows),
                    "start": start.isoformat(), "end": end.isoformat(),
                })
                continue
            completed_chunks += 1
            last_bar = bars[-1]
            state.bars = bars
            state.virtual_chunk_index = index
            state.virtual_chunk_total = len(windows)
            state.summary.status_message = f"Internal batch {index}/{len(windows)} · processing {len(bars):,} bars."
            await self._append_log(run_id, "info", "Processing internal backtest batch", {
                "chunkIndex": index, "chunkTotal": len(windows), "bars": len(bars),
                "start": start.isoformat(), "end": end.isoformat(),
            })
            await self._persist_run_now(run_id)
            await self._notify(run_id)
            session = await self._replay(
                run_id, workflow, market_data, ee_spec, session,
                total_bars=total_bars, final_chunk=index == len(windows),
            )
            state.report_bars.extend(
                self._sample_sequence_by_index(
                    bars,
                    max(2, math.ceil(self._max_report_series_points() / max(len(windows), 1))),
                )
            )
        if completed_chunks == 0:
            raise ValueError("No cached bars are available in any internal backtest batch for the requested range.")
        if session is not None and session.position is not None and request.execution.flatten_at_end and last_bar is not None:
            _, session.cash = self._close_position(
                state=state,
                position=session.position,
                bar=last_bar,
                price=float(last_bar["close"]),
                cash=session.cash,
                point_value=session.point_value,
                reason="flatten_at_end",
                ee_rule_id=None,
            )
            session.position = None
            await self._persist_pending_trades(run_id)
        if session is not None:
            # The initial total is a wall-clock estimate used to plan chunks.  It
            # includes weekends and market-closed intervals, so publish the actual
            # replay count once every loaded chunk has finished.
            state.summary.processed_bars = session.processed_bars
            state.summary.total_bars = session.processed_bars

    def _virtual_chunk_windows(
        self,
        request: StudioBacktestRunCreateRequest,
        subscriptions: list[_BarSubscription],
        *,
        limit: int,
    ) -> list[tuple[datetime, datetime]]:
        """Plan long backtest windows without splitting a multi-timeframe bar boundary."""

        interval = timedelta(seconds=max(self._timeframe_seconds(request.timeframe), 1))
        span = interval * max(limit - 1, 1)
        timeframe_keys = {(item.symbol, item.timeframe) for item in subscriptions}
        largest_timeframe = max(
            (item.timeframe for item in subscriptions),
            key=self._timeframe_seconds,
            default=request.timeframe,
        )
        align_multi_timeframe = len(timeframe_keys) > 1
        windows: list[tuple[datetime, datetime]] = []
        start = request.start_time
        while start < request.end_time:
            end = min(start + span, request.end_time)
            if align_multi_timeframe and end < request.end_time:
                boundary = self._floor_timeframe_boundary(end, largest_timeframe)
                aligned_end = boundary - interval
                if aligned_end > start:
                    end = aligned_end
            windows.append((start, end))
            start = end + interval
        return windows

    @staticmethod
    def _floor_timeframe_boundary(value: datetime, timeframe: str) -> datetime:
        text = str(timeframe or "").strip().lower().removeprefix("bar_")
        match = re.fullmatch(r"(\d+)(s|m|h|d)", text)
        if not match:
            return value
        amount = max(int(match.group(1)), 1)
        unit = match.group(2)
        if unit == "d":
            local = value.astimezone(_BACKTEST_MARKET_ZONE)
            anchor = local.replace(hour=0, minute=0, second=0, microsecond=0)
            epoch = datetime(1970, 1, 1, tzinfo=_BACKTEST_MARKET_ZONE)
            days = max((anchor.date() - epoch.date()).days, 0)
            return (anchor - timedelta(days=days % amount)).astimezone(UTC)
        seconds = amount * {"s": 1, "m": 60, "h": 3600}[unit]
        moment = value.astimezone(UTC)
        epoch_seconds = int(moment.timestamp())
        return datetime.fromtimestamp(epoch_seconds - (epoch_seconds % seconds), tz=UTC)

    @staticmethod
    def _is_empty_historical_window_error(error: Exception) -> bool:
        message = str(error).lower()
        return "no cached bars" in message or "no historical bars available" in message

    async def _replay(
        self,
        run_id: str,
        workflow: Any,
        market_data: _BacktestMarketData,
        ee_spec: ExitEngineSpec | None,
        session: _ReplaySession | None = None,
        *,
        total_bars: int | None = None,
        final_chunk: bool = True,
    ) -> _ReplaySession:
        state = self._state(run_id)
        request = state.request
        bars = market_data.primary_bars
        if session is None:
            state.trades.clear(); state.markers.clear(); state.equity_curve.clear(); state.drawdown_curve.clear()
            state.buy_and_hold_curve.clear(); state.daily_pnl.clear(); state.daily_equity.clear(); state.report_bars.clear()
            state.max_drawdown = 0.0; state.max_drawdown_pct = 0.0; state.persisted_trade_count = 0
            cash = request.execution.initial_cash
            point_value = self._point_value(request.symbols[0])
            equity_peak = cash
            position: _OpenPosition | None = None
            pending_signal: Mapping[str, Any] | None = None
            session = _ReplaySession(cash=cash, point_value=point_value, equity_peak=equity_peak)
        else:
            cash, point_value, equity_peak = session.cash, session.point_value, session.equity_peak
            position, pending_signal = session.position, session.pending_signal
        ee_atr_values = self._estimate_atr_series(bars, ee_spec) if ee_spec is not None else None
        order_spec = self._resolve_order_spec(workflow)
        risk_spec = self._resolve_risk_spec(workflow)
        market_close_rule = self._market_close_protection_rule(risk_spec)
        notify_interval = max(100, len(bars) // 200)
        curve_interval = self._report_series_interval(total_bars or len(bars))
        signal_key = self._signal_cache_key(workflow, request)
        cached_signals = self._signal_cache.get(signal_key)
        signals: list[Mapping[str, Any] | None] | None = None
        if cached_signals is not None and len(cached_signals) == len(bars):
            signals = cached_signals
            await self._append_log(
                run_id,
                "info",
                "Using cached workflow signals.",
                {"source": "memory", **self._signal_log_context(signals)},
            )
        else:
            signal_lock = self._signal_locks.setdefault(signal_key, asyncio.Lock())
            async with signal_lock:
                cached_signals = self._signal_cache.get(signal_key)
                if cached_signals is not None and len(cached_signals) == len(bars):
                    signals = cached_signals
                    await self._append_log(
                        run_id,
                        "info",
                        "Using cached workflow signals.",
                        {"source": "memory", **self._signal_log_context(signals)},
                    )
                if signals is None and self._repository is not None:
                    persisted_signals = await self._repository.get_cached_signals(signal_key)
                    if persisted_signals is not None and len(persisted_signals) == len(bars):
                        signals = persisted_signals
                        self._signal_cache[signal_key] = persisted_signals
                        await self._append_log(
                            run_id,
                            "info",
                            "Using cached workflow signals.",
                            {"source": "database", **self._signal_log_context(signals)},
                        )
                if signals is None:
                    signal_done = asyncio.Event()
                    signal_heartbeat = asyncio.create_task(
                        self._heartbeat_status(
                            run_id,
                            signal_done,
                            "Computing workflow signals",
                            start_progress=0.08,
                            end_progress=0.15,
                            include_bars=False,
                        )
                    )
                    try:
                        signals = await asyncio.to_thread(
                            self._try_compute_fast_signals,
                            workflow,
                            bars,
                            request,
                            market_data,
                        )
                    finally:
                        signal_done.set()
                        with contextlib.suppress(asyncio.CancelledError):
                            await signal_heartbeat
                    if signals is not None:
                        self._signal_cache[signal_key] = signals
                        if self._repository is not None:
                            await self._repository.save_cached_signals(signal_key, signals)
        if signals is not None:
            await self._append_log(
                run_id,
                "info",
                "Using optimized workflow signals for matching symbol/timeframe/date range.",
                self._signal_log_context(signals),
            )
        for index, bar in enumerate(bars):
            current_time = bar["timestamp"]
            if signals is not None:
                raw_signal = signals[index]
            else:
                raise ValueError("Workflow did not produce vectorized signal rows for the requested backtest.")
            if pending_signal is not None:
                if self._market_close_entry_blocked(
                    market_close_rule,
                    pending_signal.get("timestamp") or current_time,
                    symbol=str(pending_signal.get("symbol") or request.symbols[0]).strip().upper(),
                ):
                    pending_signal = None
                else:
                    fill_price = self._fill_price(bar, request.execution)
                    position, cash = self._apply_signal(
                        state=state,
                        signal=pending_signal,
                        bar=bar,
                        bar_index=index,
                        fill_price=fill_price,
                        cash=cash,
                        position=position,
                        ee_spec=ee_spec,
                        ee_atr=ee_atr_values[index] if ee_atr_values is not None else None,
                        point_value=point_value,
                    )
                    pending_signal = None
            signal = self._select_backtest_signal(raw_signal, position=position)
            if position is not None:
                self._update_excursion(position, float(bar["close"]))
                if self._market_close_force_close_due(market_close_rule, current_time, symbol=position.symbol):
                    position, cash = self._close_position(
                        state=state,
                        position=position,
                        bar=bar,
                        price=float(bar["close"]),
                        cash=cash,
                        point_value=point_value,
                        reason="market_close_protection",
                        ee_rule_id="market_close_protection.default",
                    )
                    pending_signal = None
                else:
                    position, cash = self._close_if_stop_or_target_hit(
                        state=state,
                        position=position,
                        bar=bar,
                        cash=cash,
                        point_value=point_value,
                    )
            if position is not None:
                if ee_spec is not None and position.ee_context is not None:
                    signal_action, signal_side = ee_signal_context_from_action(
                        signal.get("action") if isinstance(signal, Mapping) else None,
                        signal.get("side") if isinstance(signal, Mapping) else None,
                    )
                    position.ee_context.state_metrics.holding_bars += 1
                    position.ee_context.state_metrics.holding_seconds = int(
                        max((current_time - position.entry_time).total_seconds(), 0.0)
                    )
                    ee_timeframe = (
                        ee_spec.strategy_ee_spec.runtime.timeframe
                        if ee_spec.strategy_ee_spec is not None
                        else None
                    )
                    decision = evaluate_ee(
                        ee_spec,
                        position.ee_context,
                        EEMarketSnapshot(
                            price=float(bar["close"]),
                            timestamp=current_time.isoformat(),
                            timeframe=ee_timeframe,
                            atr=ee_atr_values[index] if ee_atr_values is not None else None,
                            barIndex=index,
                            isBarClose=True,
                            confirmedTimeframes=[ee_timeframe] if ee_timeframe else [],
                            signalAction=signal_action,
                            signalSide=signal_side,
                        ),
                    )
                    action = decision.action.type
                    if action in {"EXIT_POSITION", "PARTIAL_EXIT"}:
                        target_price = float(decision.action.target_price or bar["close"])
                        order_runner_fill_price, order_runner_plan = self._resolve_order_runner_backtest_fill(
                            order_spec=order_spec,
                            signal={
                                **dict(signal or {}),
                                "symbol": position.symbol,
                                "action": "SELL" if position.side == "LONG" else "BUY",
                                "positionSide": position.side,
                                "quantity": position.quantity,
                                "targetStopPrice": target_price,
                                "triggerPrice": float(bar["close"]),
                                "reason": decision.action.reason,
                            },
                            quantity=position.quantity,
                            price=float(bar["close"]),
                            bar=bar,
                        )
                        close_price = target_price
                        can_close_position = True
                        if order_runner_plan is not None:
                            if order_runner_fill_price is not None:
                                close_price = order_runner_fill_price
                            else:
                                # A rejected protective exit must not skip the remainder of this bar.
                                # Doing so strands the position and corrupts chart/progress/PnL state.
                                can_close_position = False
                        if can_close_position:
                            position, cash = self._close_position(
                                state=state,
                                position=position,
                                bar=bar,
                                price=close_price,
                                cash=cash,
                                point_value=point_value,
                                reason=decision.action.reason,
                                ee_rule_id=decision.source.rule_id,
                                order_runner_plan=order_runner_plan,
                            )
                    elif action in {"PLACE_STOP", "MOVE_STOP", "PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
                        if decision.action.target_price is not None:
                            if action in {"PLACE_STOP", "MOVE_STOP"}:
                                position.stop_loss = float(decision.action.target_price)
                            elif action in {"PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
                                position.take_profit = float(decision.action.target_price)
            if signal is not None and not self._market_close_entry_blocked(
                market_close_rule,
                signal.get("timestamp") or current_time,
                symbol=str(signal.get("symbol") or request.symbols[0]).strip().upper(),
            ):
                pending_signal = signal
            open_value = 0.0
            if position is not None:
                multiplier = 1 if position.side == "LONG" else -1
                open_value = (float(bar["close"]) - position.entry_price) * position.quantity * multiplier * point_value
            equity = cash + open_value
            equity_peak = max(equity_peak, equity)
            drawdown = equity_peak - equity
            state.max_drawdown = max(state.max_drawdown, drawdown)
            if equity_peak > 0:
                state.max_drawdown_pct = max(state.max_drawdown_pct, drawdown / equity_peak)
            state.daily_equity[current_time.date().isoformat()] = equity
            if index == 0 or index == len(bars) - 1 or index % curve_interval == 0:
                state.equity_curve.append({"time": current_time.isoformat(), "value": equity})
                state.drawdown_curve.append({"time": current_time.isoformat(), "value": drawdown})
            state.summary.processed_bars = session.processed_bars + index + 1
            state.summary.current_bar_time = current_time
            state.summary.progress = max(
                state.summary.progress,
                min(0.96, 0.08 + ((session.processed_bars + index + 1) / max(total_bars or len(bars), 1)) * 0.88),
            )
            state.summary.live_trade_count = len(state.trades)
            if index % notify_interval == 0 or index == len(bars) - 1:
                state.summary.status_message = (
                    f"{self._virtual_chunk_status_prefix(state)}"
                    f"Replayed {session.processed_bars + index + 1}/{total_bars or len(bars)} bars."
                )
                state.summary.updated_at = datetime.now(UTC)
                await self._persist_pending_trades(run_id)
                await self._persist_run_now(run_id)
                await self._notify(run_id)
        if position is not None and request.execution.flatten_at_end and final_chunk:
            position, cash = self._close_position(
                state=state,
                position=position,
                bar=bars[-1],
                price=float(bars[-1]["close"]),
                cash=cash,
                point_value=point_value,
                reason="flatten_at_end",
                ee_rule_id=None,
            )
            await self._persist_pending_trades(run_id)
        session.cash = cash
        session.point_value = point_value
        session.equity_peak = equity_peak
        session.position = position
        session.pending_signal = pending_signal
        session.processed_bars += len(bars)
        return session

    def _build_buy_and_hold_curve(self, state: _RunState) -> list[dict[str, Any]]:
        return self._build_buy_and_hold_curve_from_inputs(state.report_bars or state.bars, state.trades, state.request)

    @staticmethod
    def _resolve_risk_spec(workflow: Any) -> dict[str, Any]:
        runtime_specs = getattr(workflow, "runtime_specs", None)
        raw = getattr(runtime_specs, "risk_spec", None) if runtime_specs is not None else None
        return dict(raw) if isinstance(raw, Mapping) else {}

    @staticmethod
    def _market_close_protection_rule(risk_spec: Mapping[str, Any]) -> Mapping[str, Any] | None:
        rules = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        for scope in ("preEntry", "position"):
            items = rules.get(scope)
            if not isinstance(items, list):
                continue
            for rule in items:
                if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                    continue
                rule_type = str(rule.get("type") or rule.get("ruleType") or rule.get("ruleId") or "").strip()
                if rule_type == "market_close_protection":
                    return rule
        return None

    @staticmethod
    def _market_close_force_close_due(rule: Mapping[str, Any] | None, timestamp: Any, *, symbol: str | None = None) -> bool:
        if rule is None:
            return False
        params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
        state = market_close_protection_state(timestamp, params, symbol=symbol)
        return bool(state.get("evaluated") and state.get("forceCloseDue"))

    @staticmethod
    def _market_close_entry_blocked(rule: Mapping[str, Any] | None, timestamp: Any, *, symbol: str | None = None) -> bool:
        if rule is None:
            return False
        params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
        state = market_close_protection_state(timestamp, params, symbol=symbol)
        return bool(state.get("evaluated") and state.get("entryBlocked"))

    def _build_buy_and_hold_curve_from_inputs(
        self,
        bars: list[dict[str, Any]],
        trades: list[StudioBacktestTradeRecord],
        request: StudioBacktestRunCreateRequest,
    ) -> list[dict[str, Any]]:
        if not bars:
            return []
        initial_close = self._coerce_bar_close(bars[0])
        if initial_close is None:
            return []
        quantity = next((trade.quantity for trade in trades if trade.quantity > 0), request.execution.default_quantity)
        if quantity <= 0:
            return []
        point_value = self._point_value(request.symbols[0])
        initial_cash = request.execution.initial_cash
        curve: list[dict[str, Any]] = []
        for bar in self._sample_sequence_by_index(bars, self._max_report_series_points()):
            close = self._coerce_bar_close(bar)
            timestamp = self._coerce_bar_timestamp(bar.get("timestamp") or bar.get("time"))
            if close is None or timestamp is None:
                continue
            value = initial_cash + ((close - initial_close) * quantity * point_value)
            curve.append({"time": timestamp.isoformat(), "value": value})
        return curve

    @staticmethod
    def _max_report_series_points() -> int:
        raw = os.getenv("STUDIO_BACKTEST_MAX_REPORT_SERIES_POINTS", str(BACKTEST_MAX_REPORT_SERIES_POINTS))
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return BACKTEST_MAX_REPORT_SERIES_POINTS
        return max(100, min(value, 50000))

    @classmethod
    def _report_series_interval(cls, total_points: int) -> int:
        if total_points <= 0:
            return 1
        return max(1, math.ceil(total_points / cls._max_report_series_points()))

    @staticmethod
    def _sample_sequence_by_index(items: list[Any], max_points: int) -> list[Any]:
        if max_points <= 0 or len(items) <= max_points:
            return list(items)
        if max_points == 1:
            return [items[-1]]
        step = (len(items) - 1) / float(max_points - 1)
        indices = sorted({0, len(items) - 1, *(round(index * step) for index in range(max_points))})
        return [items[index] for index in indices]

    @staticmethod
    def _apply_node_overrides(workflow: Any, node_overrides: Mapping[str, Any]) -> Any:
        if not node_overrides:
            return workflow
        patched = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
        for node in getattr(patched, "nodes", []) or []:
            node_id = str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or "")
            override = node_overrides.get(node_id)
            if not isinstance(override, Mapping):
                continue
            config_patch = override.get("config") if isinstance(override.get("config"), Mapping) else override
            current_config = dict(getattr(node, "config", {}) or {})
            node.config = {**current_config, **dict(config_patch)}
        return patched

    @staticmethod
    def _coerce_bar_close(bar: Mapping[str, Any]) -> float | None:
        try:
            close = float(bar.get("close"))
        except (TypeError, ValueError):
            return None
        return close if close == close else None

    @staticmethod
    def _coerce_bar_timestamp(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    async def _run_workflow_bar(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        bar: dict[str, Any],
        request: StudioBacktestRunCreateRequest,
    ) -> Any:
        inputs = {
            "bars": bars,
            "bar": bar,
            "symbol": request.symbols[0],
            **request.parameters.strategy_inputs,
        }
        variables = {
            **request.parameters.workflow_variables,
            "runtimeMode": "backtest",
            "symbol": request.symbols[0],
            "timeframe": request.timeframe,
            "timezone": BACKTEST_MARKET_TIMEZONE,
        }
        run = await asyncio.to_thread(self._run_workflow_bar_sync, workflow, inputs, variables)
        return run.output

    def _run_workflow_bar_sync(
        self,
        workflow: Any,
        inputs: dict[str, Any],
        variables: dict[str, Any],
    ) -> Any:
        return asyncio.run(
            self._studio_service._workflow_engine.run(
                workflow,
                inputs=inputs,
                variables=variables,
            )
        )

    def _apply_signal(
        self,
        *,
        state: _RunState,
        signal: Mapping[str, Any],
        bar: dict[str, Any],
        bar_index: int,
        fill_price: float,
        cash: float,
        position: _OpenPosition | None,
        ee_spec: ExitEngineSpec | None,
        ee_atr: float | None,
        point_value: float,
    ) -> tuple[_OpenPosition | None, float]:
        intent = str(signal.get("intent") or signal.get("action") or "").upper()
        if intent == "EXIT_LONG":
            if position is None or position.side != "LONG":
                return position, cash
            intent = "EXIT"
        elif intent == "EXIT_SHORT":
            if position is None or position.side != "SHORT":
                return position, cash
            intent = "EXIT"
        side = str(signal.get("side") or signal.get("action") or "").upper()
        quantity = order_quantity(signal, default_quantity=float(state.request.execution.default_quantity or 1))
        if side in {"BUY", "LONG"}:
            normalized_side = "LONG"
        elif side in {"SELL", "SHORT"}:
            normalized_side = "SHORT"
        else:
            return position, cash
        if intent in {"CLOSE", "EXIT"} and position is not None:
            return self._close_position(
                state=state,
                position=position,
                bar=bar,
                price=fill_price,
                cash=cash,
                point_value=point_value,
                reason=str(signal.get("reason") or "strategy_close"),
                ee_rule_id=None,
            )
        if intent in {"REVERSE"} and position is not None:
            position, cash = self._close_position(
                state=state,
                position=position,
                bar=bar,
                price=fill_price,
                cash=cash,
                point_value=point_value,
                reason=str(signal.get("reason") or "strategy_reverse"),
                ee_rule_id=None,
            )
        if intent not in {"OPEN", "ENTRY", "BUY", "SELL", "REVERSE"}:
            return position, cash
        if position is not None and not state.request.execution.allow_pyramiding:
            return position, cash
        entry_time = bar["timestamp"]
        ee_context = None
        if ee_spec is not None:
            ee_context = EEContext(
                position=EEPosition(
                    symbol=state.request.symbols[0],
                    side="long" if normalized_side == "LONG" else "short",
                    quantity=quantity,
                    entryPrice=fill_price,
                    entryTime=entry_time.isoformat(),
                )
            )
        state.markers.append(
            {
                "time": entry_time.isoformat(),
                "position": "belowBar" if normalized_side == "LONG" else "aboveBar",
                "color": "#16a34a" if normalized_side == "LONG" else "#dc2626",
                "shape": "arrowUp" if normalized_side == "LONG" else "arrowDown",
                "text": f"{normalized_side} entry",
                "price": fill_price,
            }
        )
        new_position = _OpenPosition(
            symbol=state.request.symbols[0],
            side=normalized_side,
            quantity=quantity,
            entry_time=entry_time,
            entry_price=fill_price,
            ee_context=ee_context,
            entry_bar_index=bar_index,
        )
        self._initialize_exit_targets(new_position, ee_spec, state.bars, bar_index, ee_atr)
        return new_position, cash

    def _close_position(
        self,
        *,
        state: _RunState,
        position: _OpenPosition,
        bar: dict[str, Any],
        price: float,
        cash: float,
        point_value: float,
        reason: str,
        ee_rule_id: str | None,
        order_runner_plan: Mapping[str, Any] | None = None,
    ) -> tuple[None, float]:
        exit_time = bar["timestamp"]
        multiplier = 1 if position.side == "LONG" else -1
        gross_pnl = (price - position.entry_price) * position.quantity * multiplier * point_value
        commission_kind, commission_rate = self._commission_rate(state.request.execution, position.symbol)
        commission = self._round_trip_commission(
            state.request.execution,
            position.symbol,
            position.quantity,
            entry_price=position.entry_price,
            exit_price=price,
        )
        pnl = gross_pnl - commission
        trade = StudioBacktestTradeRecord(
            tradeId=f"trade_{len(state.trades) + 1:04d}",
            symbol=position.symbol,
            side=position.side,
            quantity=position.quantity,
            entryTime=position.entry_time,
            entryPrice=position.entry_price,
            exitTime=exit_time,
            exitPrice=price,
            pnl=pnl,
            exitReason=reason,
            holdingSeconds=max((exit_time - position.entry_time).total_seconds(), 0.0),
            mae=position.mae,
            mfe=position.mfe,
            eeRuleId=ee_rule_id,
            grossPnl=gross_pnl,
            commission=commission,
            orderRunnerPlan=dict(order_runner_plan) if order_runner_plan is not None else None,
        )
        state.trades.append(trade)
        state.markers.append(
            {
                "time": exit_time.isoformat(),
                "position": "aboveBar" if position.side == "LONG" else "belowBar",
                "color": "#2563eb",
                "shape": "arrowDown" if position.side == "LONG" else "arrowUp",
                "text": f"exit {pnl:.2f}",
                "price": price,
                "tradeId": trade.trade_id,
            }
        )
        return None, cash + pnl

    def _round_trip_commission(
        self,
        execution: StudioBacktestExecutionConfig,
        symbol: str,
        quantity: float,
        *,
        entry_price: float | None = None,
        exit_price: float | None = None,
    ) -> float:
        if quantity <= 0:
            return 0.0
        commission_kind, rate = self._commission_rate(execution, symbol)
        if rate <= 0:
            return 0.0
        if commission_kind == "per_share":
            return self._stock_round_trip_commission(
                quantity=quantity,
                per_share=rate,
                entry_price=entry_price,
                exit_price=exit_price,
            )
        return abs(quantity) * rate * 2.0

    @staticmethod
    def _commission_rate(execution: StudioBacktestExecutionConfig, symbol: str) -> tuple[str, float]:
        if execution.commission_per_contract is not None:
            return "per_contract", max(float(execution.commission_per_contract), 0.0)
        model = str(execution.commission_model or "none").strip().lower()
        if model in {"", "none", "zero", "no_commission"}:
            return "per_contract", 0.0
        if model in {"ibkr_default", "ibkr", "interactive_brokers"}:
            root = extract_index_future_root(symbol)
            if resolve_index_future_point_value(symbol) is not None:
                rate = IBKR_DEFAULT_MICRO_FUTURES_COMMISSION if root in MICRO_FUTURES_ROOTS else IBKR_DEFAULT_FUTURES_COMMISSION
                return "per_contract", rate
            return "per_share", IBKR_DEFAULT_US_STOCK_PER_SHARE_COMMISSION
        if model.startswith("fixed:"):
            try:
                return "per_contract", max(float(model.split(":", 1)[1]), 0.0)
            except (TypeError, ValueError):
                return "per_contract", 0.0
        return "per_contract", 0.0

    @staticmethod
    def _stock_round_trip_commission(
        *,
        quantity: float,
        per_share: float,
        entry_price: float | None,
        exit_price: float | None,
    ) -> float:
        shares = abs(quantity)
        if shares <= 0 or per_share <= 0:
            return 0.0
        return StudioBacktestRunner._stock_order_commission(shares, per_share, entry_price) + StudioBacktestRunner._stock_order_commission(
            shares,
            per_share,
            exit_price,
        )

    @staticmethod
    def _stock_order_commission(quantity: float, per_share: float, fill_price: float | None) -> float:
        base = quantity * per_share
        commission = max(base, IBKR_DEFAULT_US_STOCK_MIN_PER_ORDER)
        if fill_price is None or fill_price <= 0:
            return commission
        return min(commission, quantity * fill_price * IBKR_DEFAULT_US_STOCK_MAX_ORDER_PCT)

    def _close_if_stop_or_target_hit(
        self,
        *,
        state: _RunState,
        position: _OpenPosition,
        bar: dict[str, Any],
        cash: float,
        point_value: float,
    ) -> tuple[_OpenPosition | None, float]:
        if position.stop_loss is None and position.take_profit is None:
            return position, cash
        high = float(bar.get("high") or 0.0)
        low = float(bar.get("low") or 0.0)
        open_price = float(bar.get("open") or 0.0)
        if high < low:
            high, low = low, high
        stop_loss = position.stop_loss
        take_profit = position.take_profit
        if position.side == "LONG":
            if stop_loss is not None and low <= stop_loss:
                fill = max(low, min(high, min(stop_loss, open_price)))
                return self._close_position(
                    state=state,
                    position=position,
                    bar=bar,
                    price=float(fill),
                    cash=cash,
                    point_value=point_value,
                    reason="stop_loss",
                    ee_rule_id="stop_loss",
                )
            if take_profit is not None and high >= take_profit:
                fill = max(low, min(high, max(take_profit, open_price)))
                return self._close_position(
                    state=state,
                    position=position,
                    bar=bar,
                    price=float(fill),
                    cash=cash,
                    point_value=point_value,
                    reason="take_profit",
                    ee_rule_id="take_profit",
                )
        else:
            if stop_loss is not None and high >= stop_loss:
                fill = max(low, min(high, max(stop_loss, open_price)))
                return self._close_position(
                    state=state,
                    position=position,
                    bar=bar,
                    price=float(fill),
                    cash=cash,
                    point_value=point_value,
                    reason="stop_loss",
                    ee_rule_id="stop_loss",
                )
            if take_profit is not None and low <= take_profit:
                fill = max(low, min(high, min(take_profit, open_price)))
                return self._close_position(
                    state=state,
                    position=position,
                    bar=bar,
                    price=float(fill),
                    cash=cash,
                    point_value=point_value,
                    reason="take_profit",
                    ee_rule_id="take_profit",
                )
        return position, cash

    def _initialize_exit_targets(
        self,
        position: _OpenPosition,
        ee_spec: ExitEngineSpec | None,
        bars: list[dict[str, Any]],
        index: int,
        ee_atr: float | None,
    ) -> None:
        if ee_spec is None or ee_spec.strategy_ee_spec is None or position.ee_context is None:
            return
        initial_risk: float | None = None
        for rule in ee_spec.strategy_ee_spec.layers.risk:
            if not rule.enabled:
                continue
            params = dict(rule.params or {})
            rule_id = str(rule.rule_id or "")
            mode = str(params.get("mode") or "").strip()
            unit = str(params.get("unit") or "").strip()
            if rule_id == "hard_stop.atr_multiple" or mode in {"atr", "atr_multiple"} or unit == "atr":
                atr = ee_atr
                multiplier = float(params.get("atrMultiplier") or params.get("atrMultiple") or params.get("multiplier") or params.get("value") or 0)
                if atr is not None and multiplier > 0:
                    initial_risk = atr * multiplier
                    break
            elif rule_id == "hard_stop.percent" or mode in {"percent", "pct"} or unit in {"percent", "pct"}:
                percent = float(params.get("percent") or params.get("pct") or params.get("value") or 0)
                if percent > 0:
                    initial_risk = abs(position.entry_price * percent)
                    break
            elif rule_id == "hard_stop.fixed_points":
                value = float(rule.params.get("value") or rule.params.get("points") or 0)
                if value > 0:
                    initial_risk = value
                    break
        if initial_risk is None or initial_risk <= 0:
            return
        if position.side == "LONG":
            position.stop_loss = position.entry_price - initial_risk
        else:
            position.stop_loss = position.entry_price + initial_risk
        position.ee_context.risk.initial_stop_price = position.stop_loss
        position.ee_context.risk.initial_risk_points = abs(initial_risk)
        position.ee_context.risk.current_stop_price = position.stop_loss
        for rule in ee_spec.strategy_ee_spec.layers.profit:
            if not rule.enabled or rule.rule_id != "take_profit.rr":
                continue
            rr = float(rule.params.get("rr") or 0)
            if rr <= 0:
                continue
            if position.side == "LONG":
                position.take_profit = position.entry_price + initial_risk * rr
            else:
                position.take_profit = position.entry_price - initial_risk * rr
            break

    @staticmethod
    def _point_value(symbol: str) -> float:
        return float(resolve_index_future_point_value(symbol) or 1.0)

    def _estimate_atr(self, bars: list[dict[str, Any]], index: int, ee_spec: ExitEngineSpec) -> float | None:
        return estimate_ee_atr(bars, index, ee_spec)

    def _extract_atr_period(self, ee_spec: ExitEngineSpec) -> int:
        return extract_ee_atr_period(ee_spec)

    def _estimate_atr_series(self, bars: list[dict[str, Any]], ee_spec: ExitEngineSpec) -> list[float | None]:
        return estimate_ee_atr_series(bars, ee_spec)

    def _build_report(self, run_id: str, workflow: Any) -> StudioBacktestReportResponse:
        state = self._state(run_id)
        request = state.request
        total_pnl = sum(trade.pnl for trade in state.trades)
        wins = [trade.pnl for trade in state.trades if trade.pnl > 0]
        losses = [trade.pnl for trade in state.trades if trade.pnl <= 0]
        total_commission = sum(float(getattr(trade, "commission", 0.0) or 0.0) for trade in state.trades)
        ending_equity = request.execution.initial_cash + total_pnl
        max_drawdown = state.max_drawdown
        max_drawdown_pct = state.max_drawdown_pct
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        total_return = (
            total_pnl / request.execution.initial_cash
            if request.execution.initial_cash
            else 0.0
        )
        duration_seconds = max((request.end_time - request.start_time).total_seconds(), 0.0)
        duration_days = duration_seconds / 86400.0 if duration_seconds > 0 else 0.0
        annualized_return = self._annualized_return(
            initial_cash=request.execution.initial_cash,
            ending_equity=ending_equity,
            total_return=total_return,
            duration_days=duration_days,
        )
        daily_returns = self._daily_returns_from_daily_equity(
            state.daily_equity,
            initial_cash=request.execution.initial_cash,
        )
        sharpe_ratio, sortino_ratio = self._risk_adjusted_metrics_from_daily_returns(daily_returns)
        calmar_ratio = self._calmar_ratio(annualized_return, max_drawdown_pct)
        commission_to_pnl_ratio = self._commission_to_pnl_ratio(total_commission, total_pnl)
        trades_per_year = len(state.trades) * 365.25 / duration_days if duration_days > 0 else 0.0
        expectancy_per_trade = total_pnl / len(state.trades) if state.trades else 0.0
        largest_loss = min(losses, default=0.0)
        largest_loss_pct = (
            largest_loss / request.execution.initial_cash
            if request.execution.initial_cash
            else 0.0
        )
        avg_holding = (
            sum(trade.holding_seconds for trade in state.trades) / len(state.trades)
            if state.trades
            else 0.0
        )
        trigger_counts: dict[str, int] = {}
        for trade in state.trades:
            if trade.ee_rule_id:
                trigger_counts[trade.ee_rule_id] = trigger_counts.get(trade.ee_rule_id, 0) + 1
        order_runner_plans = [
            plan
            for trade in state.trades
            for plan in [getattr(trade, "orderRunnerPlan", None)]
            if isinstance(plan, Mapping)
        ]
        order_runner_filled = [plan for plan in order_runner_plans if bool(plan.get("filled"))]
        order_runner_slippage = [
            float(plan.get("realizedSlippageTicks"))
            for plan in order_runner_filled
            if plan.get("realizedSlippageTicks") is not None
        ]
        order_runner_attempts = [
            float(plan.get("attempts"))
            for plan in order_runner_plans
            if plan.get("attempts") is not None
        ]
        generated_at = datetime.now(UTC)
        state.buy_and_hold_curve = self._build_buy_and_hold_curve(state)
        return StudioBacktestReportResponse(
            runId=run_id,
            batchId=state.summary.batch_id,
            workflow={
                "workflowId": workflow.workflow_id,
                "workflowVersion": state.summary.workflow_version,
                "name": workflow.name,
                "specHash": state.summary.spec_hash,
            },
            window={
                "startTime": request.start_time.isoformat(),
                "endTime": request.end_time.isoformat(),
                "timezone": BACKTEST_MARKET_TIMEZONE,
            },
            universe={
                "symbols": request.symbols,
                "timeframe": request.timeframe,
                "timeframes": state.summary.timeframes or [request.timeframe],
            },
            execution={
                "initialCash": request.execution.initial_cash,
                "endingEquity": ending_equity,
                "totalReturn": total_return,
                "annualizedReturn": annualized_return,
                "calmarRatio": calmar_ratio,
                "sharpeRatio": sharpe_ratio,
                "sortinoRatio": sortino_ratio,
                "totalPnl": total_pnl,
                "commissionToPnlRatio": commission_to_pnl_ratio,
                "maxDrawdown": max_drawdown,
                "maxDrawdownPct": max_drawdown_pct,
                "commission": total_commission,
                "commissionModel": request.execution.commission_model,
                "slippage": request.execution.slippage_model.ticks,
            },
            orders={"total": len(state.trades) * 2, "filled": len(state.trades) * 2, "rejected": 0},
            trades={
                "total": len(state.trades),
                "tradesPerYear": trades_per_year,
                "expectancyPerTrade": expectancy_per_trade,
                "winRate": len(wins) / len(state.trades) if state.trades else 0.0,
                "winCount": len(wins),
                "lossCount": len(losses),
                "avgWin": gross_profit / len(wins) if wins else 0.0,
                "avgLoss": sum(losses) / len(losses) if losses else 0.0,
                "avgHoldingSeconds": avg_holding,
                "largestWin": max(wins, default=0.0),
                "largestLoss": largest_loss,
                "largestLossPct": largest_loss_pct,
                "profitFactor": gross_profit / gross_loss if gross_loss else (gross_profit if gross_profit else 0.0),
                "avgMae": sum((trade.mae or 0.0) for trade in state.trades) / len(state.trades) if state.trades else 0.0,
                "avgMfe": sum((trade.mfe or 0.0) for trade in state.trades) / len(state.trades) if state.trades else 0.0,
                "orderRunnerExitProtection": {
                    "planned": len(order_runner_plans),
                    "filled": len(order_runner_filled),
                    "fallbackUsed": sum(1 for plan in order_runner_plans if bool(plan.get("fallbackUsed"))),
                    "avgAttempts": sum(order_runner_attempts) / len(order_runner_attempts) if order_runner_attempts else 0.0,
                    "avgRealizedSlippageTicks": (
                        sum(order_runner_slippage) / len(order_runner_slippage)
                        if order_runner_slippage
                        else 0.0
                    ),
                },
            },
            exitEngine={
                "variantId": state.summary.ee_variant_id,
                "triggerCounts": trigger_counts,
            },
            request=request.model_dump(mode="json", by_alias=True),
            curves={
                "equity": self._sample_sequence_by_index(
                    state.equity_curve,
                    self._max_report_series_points(),
                ),
                "buyAndHold": state.buy_and_hold_curve,
                "drawdown": self._sample_sequence_by_index(
                    state.drawdown_curve,
                    self._max_report_series_points(),
                ),
                "dailyPnl": state.daily_pnl,
            },
            chart={
                "bars": self._sample_sequence_by_index(state.report_bars or state.bars, self._max_report_series_points()),
                "markers": state.markers,
            },
            tradeList=state.trades,
            logs=state.logs,
            notes=[],
            generatedAt=generated_at,
        )

    @classmethod
    def _evaluate_backtest_result(cls, report: StudioBacktestReportResponse) -> dict[str, Any]:
        execution = dict(report.execution or {})
        trades = dict(report.trades or {})
        trade_list = list(report.trade_list or [])
        window = dict(report.window or {})
        total_pnl = float(execution.get("totalPnl") or 0.0)
        max_drawdown_pct = float(execution.get("maxDrawdownPct") or 0.0)
        profit_factor = float(trades.get("profitFactor") or 0.0)
        trade_count = int(trades.get("total") or len(trade_list))
        reasons: list[str] = []
        first_trade_entry_time: str | None = None
        if trade_list:
            first_trade = min(trade_list, key=lambda item: getattr(item, "entry_time", datetime.max.replace(tzinfo=UTC)))
            first_trade_entry_time = first_trade.entry_time.isoformat()
        if trade_count < BACKTEST_PASS_MIN_TRADES:
            reasons.append(f"trades < {BACKTEST_PASS_MIN_TRADES} ({trade_count})")
        if total_pnl <= 0:
            reasons.append(f"totalPnl <= 0 ({total_pnl})")
        if profit_factor < BACKTEST_PASS_MIN_PROFIT_FACTOR:
            reasons.append(f"profitFactor < {BACKTEST_PASS_MIN_PROFIT_FACTOR} ({profit_factor})")
        if max_drawdown_pct > BACKTEST_PASS_MAX_DRAWDOWN_PCT:
            reasons.append(f"maxDrawdownPct > {BACKTEST_PASS_MAX_DRAWDOWN_PCT} ({max_drawdown_pct})")
        start_time_raw = window.get("startTime")
        if start_time_raw and first_trade_entry_time:
            try:
                start_time = datetime.fromisoformat(str(start_time_raw).replace("Z", "+00:00"))
                first_trade_time = datetime.fromisoformat(first_trade_entry_time.replace("Z", "+00:00"))
                if (first_trade_time - start_time).days > BACKTEST_PASS_MAX_FIRST_TRADE_DELAY_DAYS:
                    reasons.append(
                        "firstTradeEntryTime more than "
                        f"{BACKTEST_PASS_MAX_FIRST_TRADE_DELAY_DAYS} days after start "
                        f"({first_trade_entry_time})"
                    )
            except ValueError:
                reasons.append("firstTradeEntryTime parse failed")
        elif trade_count > 0:
            reasons.append("firstTradeEntryTime missing")
        return {
            "passed": not reasons,
            "reasons": reasons,
            "rules": {
                "minTrades": BACKTEST_PASS_MIN_TRADES,
                "minProfitFactor": BACKTEST_PASS_MIN_PROFIT_FACTOR,
                "maxDrawdownPct": BACKTEST_PASS_MAX_DRAWDOWN_PCT,
                "maxFirstTradeDelayDays": BACKTEST_PASS_MAX_FIRST_TRADE_DELAY_DAYS,
            },
            "metrics": {
                "totalPnl": total_pnl,
                "tradeCount": trade_count,
                "profitFactor": profit_factor,
                "maxDrawdownPct": max_drawdown_pct,
                "firstTradeEntryTime": first_trade_entry_time,
            },
        }

    async def _load_market_data(
        self,
        workflow: Any,
        request: StudioBacktestRunCreateRequest,
        *,
        higher_timeframe_context_start: datetime | None = None,
    ) -> _BacktestMarketData:
        primary = _BarSubscription(
            node_id=None,
            symbol=request.symbols[0],
            timeframe=request.timeframe,
            history_lookback=None,
        )
        subscriptions = self._derive_bar_subscriptions(workflow, request)
        subscription_keys = {(item.symbol, item.timeframe) for item in subscriptions}
        if (primary.symbol, primary.timeframe) not in subscription_keys:
            subscriptions.insert(0, primary)

        bars_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for subscription in subscriptions:
            key = (subscription.symbol, subscription.timeframe)
            if key not in bars_by_key:
                load_kwargs: dict[str, datetime] = {}
                if (
                    higher_timeframe_context_start is not None
                    and self._timeframe_seconds(subscription.timeframe) > self._timeframe_seconds(primary.timeframe)
                ):
                    load_kwargs["start_time"] = min(higher_timeframe_context_start, request.start_time)
                bars_by_key[key] = await self._load_bars(
                    request,
                    symbol=subscription.symbol,
                    timeframe=subscription.timeframe,
                    **load_kwargs,
                )
            if request.data_source.require_complete_coverage and not bars_by_key[key]:
                raise ValueError(
                    f"No historical bars available for {subscription.symbol} {subscription.timeframe} "
                    "in the requested date range."
                )
        coverage_warnings: list[str] = []
        if request.data_source.require_complete_coverage:
            coverage_warnings = self._validate_market_data_coverage(
                primary=primary,
                bars_by_key=bars_by_key,
            )
        primary_bars = bars_by_key.get((primary.symbol, primary.timeframe), [])
        bars_by_subscription = {
            subscription.node_id: bars_by_key[(subscription.symbol, subscription.timeframe)]
            for subscription in subscriptions
            if subscription.node_id
        }
        return _BacktestMarketData(
            primary_symbol=primary.symbol,
            primary_timeframe=primary.timeframe,
            primary_bars=primary_bars,
            bars_by_subscription=bars_by_subscription,
            subscriptions=subscriptions,
            coverage_warnings=coverage_warnings,
        )

    def _validate_market_data_coverage(
        self,
        *,
        primary: _BarSubscription,
        bars_by_key: Mapping[tuple[str, str], list[dict[str, Any]]],
    ) -> list[str]:
        primary_bars = bars_by_key.get((primary.symbol, primary.timeframe), [])
        primary_start, primary_end = self._bar_time_bounds(primary_bars)
        if primary_start is None or primary_end is None:
            return []
        primary_seconds = max(self._timeframe_seconds(primary.timeframe), 1)
        warnings: list[str] = []
        for key, bars in bars_by_key.items():
            symbol, timeframe = key
            if key == (primary.symbol, primary.timeframe):
                continue
            start, end = self._bar_time_bounds(bars)
            if start is None or end is None:
                raise ValueError(f"No historical bars available for {symbol} {timeframe} in the requested date range.")
            timeframe_seconds = max(self._timeframe_seconds(timeframe), 1)
            tolerance = timedelta(seconds=timeframe_seconds)
            if timeframe_seconds == 86400:
                try:
                    self._validate_daily_trading_day_coverage(
                        symbol=symbol,
                        timeframe=timeframe,
                        primary_start=primary_start,
                        primary_end=primary_end,
                        bars=bars,
                    )
                except ValueError as exc:
                    warnings.append(
                        f"{exc} Replay will continue with the available {timeframe} context."
                    )
            if start > primary_start + tolerance:
                message = (
                    f"Incomplete historical bars for {symbol} {timeframe}: first bar {start.isoformat()} "
                    f"is later than primary {primary.timeframe} first bar {primary_start.isoformat()}."
                )
                if timeframe_seconds > primary_seconds:
                    warnings.append(
                        f"{message} Replay will continue once higher-timeframe context is available."
                    )
                else:
                    raise ValueError(message)
            if end < primary_end - tolerance:
                if timeframe_seconds > primary_seconds:
                    warnings.append(
                        f"Trailing historical bars for {symbol} {timeframe} end at {end.isoformat()}, "
                        f"before primary {primary.timeframe} last bar {primary_end.isoformat()}; "
                        "replay will use the latest available higher-timeframe context."
                    )
                    continue
                raise ValueError(
                    f"Incomplete historical bars for {symbol} {timeframe}: last bar {end.isoformat()} "
                    f"is earlier than primary {primary.timeframe} last bar {primary_end.isoformat()}."
                )
        return warnings

    @staticmethod
    def _validate_daily_trading_day_coverage(
        *,
        symbol: str,
        timeframe: str,
        primary_start: datetime,
        primary_end: datetime,
        bars: list[dict[str, Any]],
    ) -> None:
        actual = {
            timestamp.astimezone(UTC)
            for item in bars
            for timestamp in [StudioBacktestRunner._coerce_timestamp(item.get("timestamp") or item.get("time"))]
            if timestamp is not None
        }
        day = primary_start.astimezone(_BACKTEST_MARKET_ZONE).date()
        final_day = primary_end.astimezone(_BACKTEST_MARKET_ZONE).date()
        missing: list[datetime] = []
        while day <= final_day:
            if is_us_equity_trading_day(day):
                expected = datetime.combine(day, datetime.min.time(), tzinfo=_BACKTEST_MARKET_ZONE).astimezone(UTC)
                if primary_start <= expected <= primary_end and expected not in actual:
                    missing.append(expected)
            day += timedelta(days=1)
        if missing:
            rendered = ", ".join(item.isoformat() for item in missing[:8])
            suffix = " …" if len(missing) > 8 else ""
            raise ValueError(
                f"Incomplete historical bars for {symbol} {timeframe}: missing required trading-day bars "
                f"at {rendered}{suffix}."
            )

    @classmethod
    def _bar_time_bounds(cls, bars: list[dict[str, Any]]) -> tuple[datetime | None, datetime | None]:
        timestamps = [
            timestamp
            for timestamp in (cls._coerce_timestamp(item.get("timestamp") or item.get("time")) for item in bars)
            if timestamp is not None
        ]
        if not timestamps:
            return None, None
        return min(timestamps), max(timestamps)

    @staticmethod
    def _timeframe_seconds(timeframe: str) -> int:
        text = str(timeframe or "").strip().lower()
        if text.startswith("bar_"):
            text = text[4:]
        match = re.fullmatch(r"(\d+)(s|m|h|d)", text)
        if not match:
            return 60
        value = max(int(match.group(1)), 1)
        unit = match.group(2)
        if unit == "s":
            return value
        if unit == "m":
            return value * 60
        if unit == "h":
            return value * 3600
        return value * 86400

    def _derive_bar_subscriptions(self, workflow: Any, request: StudioBacktestRunCreateRequest) -> list[_BarSubscription]:
        subscriptions: list[_BarSubscription] = []
        seen: set[tuple[str | None, str, str]] = set()
        seen_pairs: set[tuple[str, str]] = set()
        request_symbol = str(request.symbols[0]).strip().upper()

        def append(node_id: str | None, symbol: Any, timeframe: Any, history_lookback: Any = None) -> None:
            symbol_text = request_symbol or str(symbol or request.symbols[0]).strip().upper()
            timeframe_text = str(timeframe or request.timeframe).strip()
            if not symbol_text or not timeframe_text:
                return
            pair = (symbol_text, timeframe_text)
            if node_id is None and pair in seen_pairs:
                return
            key = (node_id, symbol_text, timeframe_text)
            if key in seen:
                return
            seen.add(key)
            seen_pairs.add(pair)
            subscriptions.append(
                _BarSubscription(
                    node_id=node_id,
                    symbol=symbol_text,
                    timeframe=timeframe_text,
                    history_lookback=str(history_lookback).strip() if history_lookback else None,
                )
            )

        for node in getattr(workflow, "nodes", []) or []:
            if not getattr(node, "enabled", True):
                continue
            node_type = str(getattr(node, "type", "") or "")
            if node_type not in {"input.market_bars", "source.market_bars"}:
                continue
            config = dict(getattr(node, "config", {}) or {})
            append(
                str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or ""),
                config.get("symbol"),
                config.get("timeframe"),
                config.get("historyLookback") or config.get("duration"),
            )

        for timeframe in request.timeframes:
            append(None, request.symbols[0], timeframe)

        for target in getattr(getattr(workflow, "execution_profile", None), "subscription_targets", []) or []:
            if str(getattr(target, "stream", "") or "").strip() != "bars":
                continue
            append(
                None,
                getattr(target, "symbol", None),
                getattr(target, "timeframe", None),
                getattr(target, "history_lookback", None),
            )
        return subscriptions

    @staticmethod
    def _project_workflow_symbols_for_backtest(
        workflow: Any,
        request: StudioBacktestRunCreateRequest,
    ) -> Any:
        symbol = str(request.symbols[0]).strip().upper()
        if not symbol:
            return workflow
        projected = copy.deepcopy(workflow)
        execution_profile = getattr(projected, "execution_profile", None)
        if execution_profile is not None and hasattr(execution_profile, "symbol"):
            execution_profile.symbol = symbol
        for target in getattr(execution_profile, "subscription_targets", []) or []:
            if str(getattr(target, "stream", "") or "").strip() == "bars" and hasattr(target, "symbol"):
                target.symbol = symbol
        universe_spec = getattr(projected, "universe_spec", None)
        if universe_spec is not None and hasattr(universe_spec, "symbols"):
            universe_spec.symbols = [symbol]
        data_subscription_spec = getattr(projected, "data_subscription_spec", None)
        for subscription in getattr(data_subscription_spec, "subscriptions", []) or []:
            if str(getattr(subscription, "stream", "") or "").strip() == "bars" and hasattr(subscription, "symbol"):
                subscription.symbol = symbol
        for node in getattr(projected, "nodes", []) or []:
            if not getattr(node, "enabled", True):
                continue
            node_type = str(getattr(node, "type", "") or "")
            if node_type not in {"input.market_bars", "source.market_bars"}:
                continue
            config = dict(getattr(node, "config", {}) or {})
            config["symbol"] = symbol
            node.config = config
        return projected

    async def _load_bars(
        self,
        request: StudioBacktestRunCreateRequest,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> list[dict[str, Any]]:
        target_symbol = str(symbol or request.symbols[0]).strip().upper()
        target_timeframe = str(timeframe or request.timeframe).strip()
        load_start = start_time or request.start_time
        load_end = end_time or request.end_time
        if request.data_source.type == "uploaded_dataset":
            if target_symbol != request.symbols[0] or target_timeframe != request.timeframe:
                raise ValueError("uploaded_dataset backtests can only satisfy the primary symbol/timeframe.")
            return self._load_uploaded_bars(request.data_source, load_start, load_end)
        key = self._bars_cache_key(
            request,
            symbol=target_symbol,
            timeframe=target_timeframe,
            start_time=load_start,
            end_time=load_end,
        )
        cached = self._bars_cache.get(key)
        if cached is not None:
            return cached
        client = self._market_data_query_client
        if client is None:
            raise ValueError(
                "studio-market-data query client is unavailable; direct Parquet reads are disabled."
            )
        bars = await client.fetch_bars(
            target_symbol,
            target_timeframe,
            start=load_start,
            end=load_end,
            adjustment_view="qfq_split",
            require_complete_coverage=request.data_source.require_complete_coverage,
        )
        self._bars_cache[key] = bars
        return bars

    def _bars_cache_key(
        self,
        request: StudioBacktestRunCreateRequest,
        *,
        symbol: str | None = None,
        timeframe: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> str:
        return self._fingerprint(
            {
                "source": request.data_source.type,
                "rootPath": request.data_source.root_path,
                "symbol": str(symbol or request.symbols[0]).strip().upper(),
                "timeframe": str(timeframe or request.timeframe).strip(),
                "start": (start_time or request.start_time).isoformat(),
                "end": (end_time or request.end_time).isoformat(),
            }
        )

    def _signal_cache_key(self, workflow: Any, request: StudioBacktestRunCreateRequest) -> str:
        workflow_payload = (
            workflow.model_dump(mode="json", by_alias=True)
            if hasattr(workflow, "model_dump")
            else dict(workflow) if isinstance(workflow, Mapping) else str(workflow)
        )
        return self._fingerprint(
            {
                "workflowId": request.workflow_id,
                "workflowVersion": request.workflow_version,
                "workflowFingerprint": self._fingerprint({"workflow": workflow_payload}),
                "bars": self._bars_cache_key(request),
                "timeframes": request.timeframes,
                "parameters": request.parameters.model_dump(mode="json", by_alias=True),
                "signalCacheVersion": 11,
            }
        )

    @staticmethod
    def _signal_log_context(signals: list[Mapping[str, Any] | None]) -> dict[str, Any]:
        signal_count = 0
        replay_sources: dict[str, int] = {}
        for signal in signals:
            if not isinstance(signal, Mapping):
                continue
            signal_count += 1
            source = str(signal.get("replaySource") or signal.get("source") or "").strip()
            if source:
                replay_sources[source] = replay_sources.get(source, 0) + 1
        context: dict[str, Any] = {"bars": len(signals), "signalCount": signal_count}
        if replay_sources:
            context["replaySources"] = replay_sources
        return context

    def _resolve_workflow_lookback(self, workflow: Any) -> int:
        lookback = 720
        nodes = getattr(workflow, "nodes", []) or []
        engine = getattr(self._studio_service, "_workflow_engine", None)
        for node in nodes:
            config = dict(getattr(node, "config", {}) or {})
            node_type = str(getattr(node, "type", "") or "")
            if node_type in {"input.market_bars", "source.market_bars"}:
                lookback = max(lookback, self._coerce_positive_int(config.get("lookbackBars"), 720))
                if engine is not None and hasattr(engine, "_required_lookback_for_node"):
                    with contextlib.suppress(Exception):
                        lookback = max(lookback, int(engine._required_lookback_for_node(workflow, node.node_id)))
            elif node_type == "feature.indicator_pack":
                hma_len = self._coerce_positive_int(config.get("hmaLen"), 30)
                rsi_len = self._coerce_positive_int(config.get("rsiLen"), 14)
                adx_len = self._coerce_positive_int(config.get("adxLen"), 14)
                adx_smooth = self._coerce_positive_int(config.get("adxSmooth"), 14)
                ema_periods = [
                    self._coerce_positive_int(item, 0)
                    for item in config.get("emaPeriods", [])
                    if item is not None
                ]
                lookback = max(lookback, hma_len * 3, rsi_len + 20, adx_len + adx_smooth + 20, max(ema_periods, default=0))
            elif node_type == "strategy.trend_tracker":
                auto_len = self._coerce_positive_int(config.get("autoLen"), 600)
                hma_len = self._coerce_positive_int(config.get("hmaLen"), 30)
                slope_lookback = self._coerce_positive_int(config.get("slopeLookback"), 4)
                adx_len = self._coerce_positive_int(config.get("adxLen"), 14)
                adx_smooth = self._coerce_positive_int(config.get("adxSmooth"), 14)
                atr_len_trade = self._coerce_positive_int(config.get("atrLenTrade"), 14)
                lookback = max(
                    lookback,
                    auto_len + 20,
                    hma_len + slope_lookback + 20,
                    adx_len + adx_smooth + 20,
                    atr_len_trade + 20,
                )
        return min(max(lookback, 8), 5000)

    @staticmethod
    def _coerce_positive_int(value: Any, default: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return max(parsed, 0)

    def _try_compute_fast_signals(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
    ) -> list[Mapping[str, Any] | None] | None:
        strategy_node = None
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") == "decision.signal_rule_engine":
                strategy_node = node
                break
        if strategy_node is None:
            return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)
        if self._workflow_has_unsupported_fast_signal_business_nodes(workflow):
            return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)
        if self._find_node(workflow, "risk.signal_guardrails") is not None:
            return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)
        if (
            market_data is not None
            and self._workflow_requires_full_vector_run(workflow, market_data)
            and self._find_node(workflow, "risk.trend_guardrails") is None
        ):
            return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)
        return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)

    @staticmethod
    def _workflow_has_unsupported_fast_signal_business_nodes(workflow: Any) -> bool:
        return bool(StudioBacktestRunner._unsupported_fast_signal_business_node_types(workflow))

    @staticmethod
    def _unsupported_fast_signal_business_node_types(workflow: Any) -> list[str]:
        unsupported: list[str] = []
        for node in getattr(workflow, "nodes", []) or []:
            node_type = str(getattr(node, "type", "") or "")
            if node_type in BUSINESS_NODE_SEMANTICS and node_type not in _FAST_SIGNAL_WORKFLOW_NODE_TYPES:
                unsupported.append(node_type)
        return sorted(dict.fromkeys(unsupported))

    @staticmethod
    def _configured_full_workflow_signal_max_bars() -> int:
        raw = os.getenv(
            BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS_ENV,
            str(BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS_DEFAULT),
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS_DEFAULT
        return max(value, 0)

    @staticmethod
    def _workflow_node_types(workflow: Any) -> list[str]:
        return [
            str(getattr(node, "type", "") or "")
            for node in getattr(workflow, "nodes", []) or []
            if str(getattr(node, "type", "") or "")
        ]

    def _raise_if_full_workflow_signal_replay_too_large(self, workflow: Any, bar_count: int) -> None:
        limit = self._configured_full_workflow_signal_max_bars()
        if limit <= 0 or bar_count <= limit:
            return
        raise ValueError(
            "Backtest rejected before signal computation: the selected range contains "
            f"{bar_count:,} bars, exceeding the server safety limit "
            f"{BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS_ENV}={limit:,}. "
            "This workflow evaluates the complete bar set in memory; continuing would exhaust the "
            "Studio worker. Reduce the date range, select a larger timeframe, or split the backtest "
            "into smaller windows."
        )


    @staticmethod
    def _workflow_requires_full_vector_run(workflow: Any, market_data: _BacktestMarketData) -> bool:
        primary_key = (market_data.primary_symbol, market_data.primary_timeframe)
        subscription_keys = {(item.symbol, item.timeframe) for item in market_data.subscriptions}
        if len(subscription_keys) > 1:
            return True
        return any((item.symbol, item.timeframe) != primary_key for item in market_data.subscriptions if item.node_id)

    @staticmethod
    def _resolve_indicator_pack_config(workflow: Any) -> Mapping[str, Any]:
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") == "feature.indicator_pack":
                return dict(getattr(node, "config", {}) or {})
        return {}

    def _try_compute_workflow_signal_rows(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
    ) -> list[Mapping[str, Any] | None] | None:
        return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)

    def _try_compute_exact_signal_rule_engine_signals(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None,
    ) -> list[Mapping[str, Any] | None] | None:
        return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)

    def _require_full_workflow_signal_rows(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
    ) -> list[Mapping[str, Any] | None]:
        self._raise_if_full_workflow_signal_replay_too_large(workflow, len(bars))
        signals = self._try_compute_full_workflow_signal_rows(workflow, bars, request, market_data)
        if signals is None:
            raise ValueError(
                "Backtest workflow did not produce timestamp-matched vectorized signal rows through "
                "execution.trade_signal_batch. Per-bar signal replay is disabled; fix the workflow graph "
                "or its vectorized node execution before rerunning."
            )
        # The workflow graph runs risk nodes once against the latest vector
        # payload.  Apply their timestamp-aware rules here to every emitted
        # historical decision row before the execution ledger consumes it.
        signals = self._apply_trend_guardrails_to_signals(
            signals,
            workflow=workflow,
            market_data=market_data,
        )
        return self._apply_volatility_range_gate_to_signals(
            signals,
            bars=bars,
            workflow=workflow,
        )

    def _try_compute_full_workflow_signal_rows(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
    ) -> list[Mapping[str, Any] | None] | None:
        inputs = self._build_vector_workflow_inputs(bars, request, market_data)
        try:
            run = asyncio.run(
                self._studio_service._workflow_engine.run(
                    workflow,
                    inputs=inputs,
                    variables={
                        **request.parameters.workflow_variables,
                        "runtimeMode": "backtest",
                        "symbol": request.symbols[0],
                        "timeframe": request.timeframe,
                        "timezone": BACKTEST_MARKET_TIMEZONE,
                    },
                )
            )
        except SignalRuleEngineDslError as exc:
            raise ValueError(
                "Backtest signal computation cannot compile decision.signal_rule_engine DSL "
                f"at node {exc.node_id or '-'}, rule {exc.rule_id or '-'}, path {exc.path}: {exc}"
            ) from exc
        except Exception as exc:
            if exc.__class__.__name__ == "SignalRuleEngineDslError":
                raise ValueError(
                    "Backtest signal computation cannot compile decision.signal_rule_engine DSL "
                    f"at node {getattr(exc, 'node_id', '-') or '-'}, rule {getattr(exc, 'rule_id', '-') or '-'}, "
                    f"path {getattr(exc, 'path', '-') or '-'}: {exc}"
                ) from exc
            raise RuntimeError(
                "Backtest vectorized workflow execution failed; per-bar signal replay is disabled: "
                f"{exc.__class__.__name__}: {exc}"
            ) from exc
        if run.status != "completed":
            dsl_error = self._workflow_run_signal_dsl_error(run)
            if dsl_error:
                raise ValueError(dsl_error)
            failure_detail = self._workflow_run_failure_detail(run)
            if failure_detail:
                raise ValueError(
                    "Backtest vectorized workflow execution did not complete: "
                    f"{failure_detail}"
                )
            raise RuntimeError("Backtest vectorized workflow execution did not complete without an error detail.")
        rows = _engine_extract_signal_rows(run.output)
        if not rows and self._has_signal_rows_contract(run.output):
            # An empty trade_signal_batch is a valid all-HOLD outcome, not a
            # malformed workflow. Preserve the one-signal-per-bar replay contract
            # so the execution ledger can finish with zero trades.
            return [None] * len(bars)
        if not rows:
            raise ValueError("Backtest workflow did not emit vectorized signal rows.")
        by_timestamp: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            timestamp = self._normalize_signal_timestamp(self._signal_timestamp_value(row))
            if timestamp:
                by_timestamp.setdefault(timestamp, []).append(row)
        if not by_timestamp:
            raise ValueError("Backtest workflow signal rows do not contain usable timestamps.")
        signals: list[Mapping[str, Any] | None] = []
        matched = 0
        for bar in bars:
            timestamp = self._normalize_signal_timestamp(bar.get("timestamp") or bar.get("time"))
            raw_candidates = by_timestamp.get(timestamp) if timestamp else None
            candidates: list[Mapping[str, Any]] = []
            seen_candidates: set[str] = set()
            for candidate in raw_candidates or []:
                fingerprint = json.dumps(candidate, ensure_ascii=False, sort_keys=True, default=str)
                if fingerprint not in seen_candidates:
                    seen_candidates.add(fingerprint)
                    candidates.append(candidate)
            if candidates:
                matched += 1
                if len(candidates) == 1:
                    signal = self._signal_with_bar_timestamp(candidates[0], bar)
                else:
                    signal = {
                        "timestamp": bar.get("timestamp") or bar.get("time"),
                        "_backtestCandidates": [
                            self._signal_with_bar_timestamp(candidate, bar)
                            for candidate in candidates
                        ],
                    }
            else:
                signal = None
            signals.append(signal)
        if matched <= 0:
            raise ValueError("Backtest workflow signal rows do not match the requested historical bar timestamps.")
        return signals

    @staticmethod
    def _select_backtest_signal(
        signal: Mapping[str, Any] | None,
        *,
        position: _OpenPosition | None,
    ) -> Mapping[str, Any] | None:
        """Choose the executable row when a vectorized DSL emits entry and exit on one bar."""
        if not isinstance(signal, Mapping):
            return None
        raw_candidates = signal.get("_backtestCandidates")
        if not isinstance(raw_candidates, list):
            return signal
        candidates = [item for item in raw_candidates if isinstance(item, Mapping)]
        if position is None:
            return next(
                (
                    item
                    for item in candidates
                    if str(item.get("intent") or item.get("action") or "").upper()
                    in {"OPEN", "ENTRY", "BUY", "SELL", "REVERSE"}
                ),
                None,
            )
        expected_exit = "EXIT_LONG" if position.side == "LONG" else "EXIT_SHORT"
        return next(
            (
                item
                for item in candidates
                if str(item.get("intent") or item.get("action") or "").upper()
                in {expected_exit, "CLOSE", "EXIT", "REVERSE"}
            ),
            None,
        )

    @staticmethod
    def _has_signal_rows_contract(payload: Any) -> bool:
        if not isinstance(payload, Mapping):
            return False
        if "signals" in payload:
            return True
        data = payload.get("data")
        return isinstance(data, Mapping) and "signals" in data

    @staticmethod
    def _workflow_run_signal_dsl_error(run: Any) -> str | None:
        for node_run in getattr(run, "node_runs", []) or []:
            if str(getattr(node_run, "nodeType", "") or "") != "decision.signal_rule_engine":
                continue
            error = str(getattr(node_run, "error", "") or "").strip()
            if not error:
                continue
            return (
                "Backtest signal computation cannot compile decision.signal_rule_engine DSL "
                f"at node {getattr(node_run, 'nodeId', '-') or '-'}: {error}"
            )
        return None

    @staticmethod
    def _workflow_run_failure_detail(run: Any) -> str | None:
        """Return the engine's failed-node context for a persisted backtest error."""
        for node_run in getattr(run, "node_runs", []) or []:
            if str(getattr(node_run, "status", "") or "") != "failed":
                continue
            error = str(getattr(node_run, "error", "") or "").strip()
            node_id = str(getattr(node_run, "nodeId", "") or "-")
            node_type = str(getattr(node_run, "nodeType", "") or "-")
            if error:
                return f"node {node_id} ({node_type}) failed: {error}"
            return f"node {node_id} ({node_type}) failed without an error detail"
        error = str(getattr(run, "error", "") or "").strip()
        return error or None

    def _try_compute_per_bar_workflow_signal_rows(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
    ) -> list[Mapping[str, Any] | None] | None:
        signals: list[Mapping[str, Any] | None] = []
        matched = 0
        for index, bar in enumerate(bars):
            inputs = self._build_per_bar_workflow_inputs(bars, index, request, market_data)
            try:
                run = asyncio.run(
                    self._studio_service._workflow_engine.run(
                        workflow,
                        inputs=inputs,
                        variables={
                            **request.parameters.workflow_variables,
                            "runtimeMode": "backtest",
                            "symbol": request.symbols[0],
                            "timeframe": request.timeframe,
                            "timezone": BACKTEST_MARKET_TIMEZONE,
                        },
                    )
                )
            except Exception:
                return None
            if run.status != "completed":
                return None
            signal = self._select_signal_for_bar(_engine_extract_signal_rows(run.output), bar)
            if signal is not None:
                matched += 1
            signals.append(signal)
        return signals if matched > 0 else None

    def _build_per_bar_workflow_inputs(
        self,
        bars: list[dict[str, Any]],
        index: int,
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
    ) -> dict[str, Any]:
        current_bar = bars[index]
        current_time = current_bar.get("timestamp") or current_bar.get("time")
        scoped_bars = bars[: index + 1]
        inputs: dict[str, Any] = {
            "bars": scoped_bars,
            "bar": current_bar,
            "symbol": request.symbols[0],
            "timeframe": request.timeframe,
            **request.parameters.strategy_inputs,
        }
        if market_data is None:
            return inputs
        inputs["barsBySubscription"] = {}
        for subscription in market_data.subscriptions:
            node_bars = market_data.bars_by_subscription.get(subscription.node_id or "")
            if node_bars is None:
                node_bars = (
                    market_data.primary_bars
                    if subscription.symbol == market_data.primary_symbol and subscription.timeframe == market_data.primary_timeframe
                    else []
                )
            scoped_node_bars = self._bars_at_or_before(node_bars, current_time)
            inputs["barsBySubscription"][f"{subscription.symbol}|{subscription.timeframe}"] = scoped_node_bars
            if subscription.node_id:
                inputs[subscription.node_id] = {
                    "symbol": subscription.symbol,
                    "timeframe": subscription.timeframe,
                    "bars": scoped_node_bars,
                }
        return inputs

    @classmethod
    def _select_signal_for_bar(
        cls,
        rows: list[dict[str, Any]],
        bar: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        if not rows:
            return None
        bar_timestamp = cls._normalize_signal_timestamp(bar.get("timestamp") or bar.get("time"))
        if bar_timestamp:
            for row in reversed(rows):
                row_timestamp = cls._normalize_signal_timestamp(cls._signal_timestamp_value(row))
                if row_timestamp == bar_timestamp:
                    return cls._signal_with_bar_timestamp(row, bar)
        return cls._signal_with_bar_timestamp(rows[-1], bar)

    @staticmethod
    def _signal_timestamp_value(row: Mapping[str, Any]) -> Any:
        return row.get("barTime") or row.get("bar_time") or row.get("time") or row.get("timestamp")

    @staticmethod
    def _signal_with_bar_timestamp(
        row: Mapping[str, Any],
        bar: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        timestamp = bar.get("timestamp") or bar.get("time")
        if timestamp is None:
            return row
        patched = dict(row)
        patched["timestamp"] = timestamp
        return patched

    @classmethod
    def _bars_at_or_before(cls, bars: list[dict[str, Any]], value: Any) -> list[dict[str, Any]]:
        timestamp = cls._coerce_bar_timestamp(value)
        if timestamp is None:
            return list(bars)
        return [bar for bar in bars if (cls._coerce_bar_timestamp(bar.get("timestamp") or bar.get("time")) or timestamp) <= timestamp]

    def _build_vector_workflow_inputs(
        self,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
    ) -> dict[str, Any]:
        inputs: dict[str, Any] = {
            "bars": bars,
            "bar": bars[-1] if bars else None,
            "symbol": request.symbols[0],
            "timeframe": request.timeframe,
            **request.parameters.strategy_inputs,
        }
        if market_data is None:
            return inputs
        inputs["barsBySubscription"] = {
            f"{item.symbol}|{item.timeframe}": market_data.bars_by_subscription.get(item.node_id or "")
            or (
                market_data.primary_bars
                if item.symbol == market_data.primary_symbol and item.timeframe == market_data.primary_timeframe
                else []
            )
            for item in market_data.subscriptions
        }
        for subscription in market_data.subscriptions:
            if not subscription.node_id:
                continue
            node_bars = market_data.bars_by_subscription.get(subscription.node_id, [])
            inputs[subscription.node_id] = {
                "symbol": subscription.symbol,
                "timeframe": subscription.timeframe,
                "bars": node_bars,
            }
        return inputs

    @staticmethod
    def _normalize_signal_timestamp(value: Any) -> str | None:
        if isinstance(value, datetime):
            timestamp = value if value.tzinfo else value.replace(tzinfo=UTC)
            return timestamp.astimezone(UTC).isoformat()
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        with contextlib.suppress(ValueError):
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC).isoformat()
        return text.replace("Z", "+00:00")

    def _compute_signal_rule_engine_signals(
        self,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        strategy_config: Mapping[str, Any],
        indicator_config: Mapping[str, Any],
        *,
        workflow: Any | None = None,
        market_data: _BacktestMarketData | None = None,
    ) -> list[Mapping[str, Any] | None]:
        del strategy_config, indicator_config
        if workflow is None:
            raise ValueError(
                "Backtest signal computation requires a workflow-backed decision.signal_rule_engine DSL path."
            )
        return self._require_full_workflow_signal_rows(workflow, bars, request, market_data)

    def _apply_trend_guardrails_to_signals(
        self,
        signals: list[Mapping[str, Any] | None],
        *,
        workflow: Any | None,
        market_data: _BacktestMarketData | None,
    ) -> list[Mapping[str, Any] | None]:
        guardrail_node = self._find_node(workflow, "risk.trend_guardrails")
        if guardrail_node is None or market_data is None:
            return signals
        config = dict(getattr(guardrail_node, "config", {}) or {})
        mtf_config = dict(config.get("mtfAlignment") or {})
        require_mtf_alignment = bool(config.get("requireMtfAlignment", True))
        required_timeframes: list[str] = []
        if require_mtf_alignment:
            required_timeframes = [
                str(item).strip()
                for item in mtf_config.get("requiredTimeframes", [])
                if str(item).strip()
            ]
            if not required_timeframes:
                required_timeframes = [
                    item.timeframe
                    for item in market_data.subscriptions
                    if item.timeframe != market_data.primary_timeframe
                ]
            required_timeframes = list(dict.fromkeys(required_timeframes))

        node_timeframes = {
            item.node_id: item.timeframe
            for item in market_data.subscriptions
            if item.node_id
        }
        feature_configs_by_timeframe: dict[str, Mapping[str, Any]] = {}
        for ref in mtf_config.get("trendFeatureRefs", []):
            if not isinstance(ref, Mapping):
                continue
            timeframe = str(ref.get("timeframe") or "").strip()
            node_id = str(ref.get("nodeId") or "").strip()
            node = self._find_node_by_id(workflow, node_id)
            if timeframe and node is not None:
                feature_configs_by_timeframe[timeframe] = dict(getattr(node, "config", {}) or {})
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") != "feature.indicator_pack":
                continue
            config_map = dict(getattr(node, "config", {}) or {})
            timeframe = str(config_map.get("timeframe") or node_timeframes.get(str(getattr(node, "node_id", "") or "")) or "").strip()
            if timeframe:
                feature_configs_by_timeframe.setdefault(timeframe, config_map)

        trend_series_by_timeframe = {
            timeframe: self._compute_trend_bias_series(
                self._bars_for_timeframe(market_data, timeframe),
                feature_configs_by_timeframe.get(timeframe, {}),
            )
            for timeframe in required_timeframes
        }
        filtered: list[Mapping[str, Any] | None] = []
        for signal in signals:
            if signal is None:
                filtered.append(None)
                continue
            action = str(signal.get("action") or signal.get("side") or "").upper()
            expected = "long" if action in {"BUY", "LONG"} else "short" if action in {"SELL", "SHORT"} else None
            signal_time = self._coerce_timestamp(signal.get("timestamp"))
            if expected is None or signal_time is None:
                filtered.append(signal)
                continue
            trend_features: list[dict[str, Any]] = []
            for timeframe in required_timeframes:
                trend = self._latest_trend_at_or_before(trend_series_by_timeframe.get(timeframe, []), signal_time)
                trend_features.append(
                    {
                        "type": "analysis_result",
                        "data": {
                            "latest": {
                                "trendBias": trend,
                                "timeframe": timeframe,
                                "timestamp": signal_time.isoformat(),
                            }
                        },
                    }
                )
            primary_latest = {
                "trendBias": expected,
                "close": signal.get("price") or signal.get("entryPrice"),
                "price": signal.get("price") or signal.get("entryPrice"),
                "hma": signal.get("hma"),
                "rsi": signal.get("rsi"),
                "adx": signal.get("adx"),
                "atr": signal.get("atr"),
                "timestamp": signal_time.isoformat(),
            }
            result = evaluate_pre_entry_trend_risk(
                decision={"data": {"action": action, "price": signal.get("price") or signal.get("entryPrice")}},
                signal={
                    "symbol": signal.get("symbol"),
                    "side": action,
                    "intendedQty": signal.get("quantity") or signal.get("targetQuantity") or 1.0,
                    "timestamp": signal_time.isoformat(),
                },
                features={"type": "analysis_result", "data": {"latest": primary_latest}},
                trend_features=trend_features,
                market={"price": signal.get("price") or signal.get("entryPrice")},
                context={"timestamp": signal_time.isoformat()},
                config=config,
            )
            risk_payload = result.to_payload()
            if risk_payload["decision"] != "block":
                allowed_signal = dict(signal)
                allowed_signal["preEntryRisk"] = risk_payload
                filtered.append(allowed_signal)
            else:
                blocked = dict(signal)
                blocked["action"] = "HOLD"
                blocked["side"] = "HOLD"
                blocked["reason"] = "trend_guardrails blocked entry"
                blocked["preEntryRisk"] = risk_payload
                filtered.append(blocked)
        return filtered

    def _apply_volatility_range_gate_to_signals(
        self,
        signals: list[Mapping[str, Any] | None],
        *,
        bars: list[dict[str, Any]],
        workflow: Any | None,
    ) -> list[Mapping[str, Any] | None]:
        gate_node = self._find_node(workflow, "risk.volatility_range_gate")
        if gate_node is None:
            return signals
        config = dict(getattr(gate_node, "config", {}) or {})
        if not bool(config.get("enabled", True)):
            return signals
        atr_len = max(self._coerce_positive_int(config.get("atrLen"), 14), 1)
        range_lookback = max(self._coerce_positive_int(config.get("rangeLookback"), 12), 2)
        highs = [self._coerce_optional_numeric_value(bar.get("high")) for bar in bars]
        lows = [self._coerce_optional_numeric_value(bar.get("low")) for bar in bars]
        opens = [self._coerce_optional_numeric_value(bar.get("open")) for bar in bars]
        closes = [self._coerce_optional_numeric_value(bar.get("close")) for bar in bars]
        timestamps = [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in bars]
        atr_values = _shared_atr_series(highs, lows, closes, atr_len, timestamps=timestamps)
        filtered: list[Mapping[str, Any] | None] = []
        for index, signal in enumerate(signals):
            if signal is None:
                filtered.append(None)
                continue
            action = str(signal.get("action") or signal.get("side") or "HOLD").upper()
            if action not in {"BUY", "SELL", "LONG", "SHORT"}:
                filtered.append(signal)
                continue
            gate_result = self._evaluate_volatility_range_gate_at_index(
                index,
                config,
                atr_len=atr_len,
                range_lookback=range_lookback,
                highs=highs,
                lows=lows,
                opens=opens,
                closes=closes,
                atr_values=atr_values,
            )
            reasons = list(gate_result["reasons"])
            diagnostics = dict(gate_result["diagnostics"])
            if not reasons:
                filtered.append(signal)
                continue
            blocked = dict(signal)
            blocked["action"] = "HOLD"
            blocked["side"] = "HOLD"
            blocked["reason"] = "volatility_range_gate blocked entry"
            blocked["volatilityRangeGate"] = {"decision": "block", "reasons": reasons, "diagnostics": diagnostics}
            blocked["preEntryRisk"] = {
                "decision": "block",
                "source": "risk.volatility_range_gate",
                "reason": "low_volatility_compression",
                "reasons": reasons,
                "diagnostics": diagnostics,
            }
            filtered.append(blocked)
        return filtered

    @staticmethod
    def _evaluate_volatility_range_gate_at_index(
        index: int,
        config: Mapping[str, Any],
        *,
        atr_len: int,
        range_lookback: int,
        highs: list[float | None],
        lows: list[float | None],
        opens: list[float | None],
        closes: list[float | None],
        atr_values: list[float | None],
    ) -> dict[str, Any]:
        min_atr_points = StudioBacktestRunner._coerce_optional_numeric_value(config.get("minAtrPoints"))
        min_range_points = StudioBacktestRunner._coerce_optional_numeric_value(config.get("minRangePoints"))
        min_range_atr = StudioBacktestRunner._coerce_optional_numeric_value(config.get("minRangeAtr"))
        min_body_atr_ratio = StudioBacktestRunner._coerce_optional_numeric_value(config.get("minBodyAtrRatio"))
        min_directional_efficiency = StudioBacktestRunner._coerce_optional_numeric_value(config.get("minDirectionalEfficiency"))
        diagnostics: dict[str, Any] = {
            "atrLen": atr_len,
            "rangeLookback": range_lookback,
            "thresholds": {
                "minAtrPoints": min_atr_points,
                "minRangePoints": min_range_points,
                "minRangeAtr": min_range_atr,
                "minBodyAtrRatio": min_body_atr_ratio,
                "minDirectionalEfficiency": min_directional_efficiency,
            },
        }
        reasons: list[str] = []
        if index < 0 or index + 1 < max(atr_len, range_lookback):
            reasons.append("insufficient_bars")
        else:
            atr = atr_values[index] if index < len(atr_values) else None
            start = max(0, index - range_lookback + 1)
            window_highs = [value for value in highs[start : index + 1] if value is not None]
            window_lows = [value for value in lows[start : index + 1] if value is not None]
            window_opens = opens[start : index + 1]
            window_closes = closes[start : index + 1]
            valid_bodies = [
                abs(float(close) - float(open_))
                for open_, close in zip(window_opens, window_closes, strict=False)
                if open_ is not None and close is not None
            ]
            range_points = (max(window_highs) - min(window_lows)) if window_highs and window_lows else None
            avg_body = (sum(valid_bodies) / len(valid_bodies)) if valid_bodies else None
            first_close = next((value for value in window_closes if value is not None), None)
            last_close = next((value for value in reversed(window_closes) if value is not None), None)
            body_atr_ratio = (avg_body / float(atr)) if avg_body is not None and atr not in (None, 0) else None
            range_atr = (range_points / float(atr)) if range_points is not None and atr not in (None, 0) else None
            directional_efficiency = (
                abs(float(last_close) - float(first_close)) / float(range_points)
                if first_close is not None and last_close is not None and range_points not in (None, 0)
                else None
            )
            diagnostics.update(
                {
                    "barIndex": index,
                    "atr": atr,
                    "rangePoints": range_points,
                    "rangeAtr": range_atr,
                    "avgBody": avg_body,
                    "bodyAtrRatio": body_atr_ratio,
                    "directionalEfficiency": directional_efficiency,
                }
            )
            if atr is None:
                reasons.append("atr_unavailable")
            if min_atr_points is not None and (atr is None or atr < min_atr_points):
                reasons.append("atr_below_min")
            if min_range_points is not None and (range_points is None or range_points < min_range_points):
                reasons.append("range_below_min")
            if min_range_atr is not None and (range_atr is None or range_atr < min_range_atr):
                reasons.append("range_atr_below_min")
            if min_body_atr_ratio is not None and (body_atr_ratio is None or body_atr_ratio < min_body_atr_ratio):
                reasons.append("body_atr_ratio_below_min")
            if (
                min_directional_efficiency is not None
                and (directional_efficiency is None or directional_efficiency < min_directional_efficiency)
            ):
                reasons.append("directional_efficiency_below_min")
        return {
            "decision": "block" if reasons else "allow",
            "reason": "low_volatility_compression" if reasons else "volatility_range_gate_passed",
            "reasons": reasons,
            "diagnostics": diagnostics,
        }

    @staticmethod
    def _coerce_numeric_value(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _coerce_optional_numeric_value(value: Any) -> float | None:
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    def _bars_for_timeframe(self, market_data: _BacktestMarketData, timeframe: str) -> list[dict[str, Any]]:
        if timeframe == market_data.primary_timeframe:
            return market_data.primary_bars
        for subscription in market_data.subscriptions:
            if subscription.timeframe == timeframe and subscription.node_id:
                return market_data.bars_by_subscription.get(subscription.node_id, [])
        return []

    def _compute_trend_bias_series(
        self,
        bars: list[dict[str, Any]],
        config: Mapping[str, Any],
    ) -> list[tuple[datetime, str | None]]:
        return [(point.timestamp, point.bias) for point in _shared_compute_trend_bias_series(bars, config)]

    @staticmethod
    def _latest_trend_at_or_before(
        series: list[tuple[datetime, str | None]],
        timestamp: datetime,
    ) -> str | None:
        return _shared_latest_trend_at_or_before(series, timestamp)

    @staticmethod
    def _coerce_timestamp(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=UTC)
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    @staticmethod
    def _find_node(workflow: Any | None, node_type: str) -> Any | None:
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "type", "") or "") == node_type:
                return node
        return None

    @staticmethod
    def _find_node_by_id(workflow: Any | None, node_id: str) -> Any | None:
        if not node_id:
            return None
        for node in getattr(workflow, "nodes", []) or []:
            if str(getattr(node, "node_id", "") or getattr(node, "nodeId", "") or "") == node_id:
                return node
        return None

    @staticmethod
    def _rsi_series(values: list[float], period: int) -> list[float | None]:
        result: list[float | None] = [None] * len(values)
        if period <= 0 or len(values) <= period:
            return result
        gains: list[float] = []
        losses: list[float] = []
        for index in range(1, period + 1):
            change = values[index] - values[index - 1]
            gains.append(max(change, 0.0))
            losses.append(max(-change, 0.0))
        avg_gain = sum(gains) / period
        avg_loss = sum(losses) / period
        result[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
        for index in range(period + 1, len(values)):
            change = values[index] - values[index - 1]
            gain = max(change, 0.0)
            loss = max(-change, 0.0)
            avg_gain = ((avg_gain * (period - 1)) + gain) / period
            avg_loss = ((avg_loss * (period - 1)) + loss) / period
            result[index] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
        return result

    def _load_uploaded_bars(
        self,
        source: StudioBacktestDataSource,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        if source.type != "uploaded_dataset":
            return []
        rows = []
        for bar in source.bars:
            if start <= bar.timestamp <= end:
                rows.append(bar.model_dump(mode="python", by_alias=True))
        rows.sort(key=lambda item: item["timestamp"])
        return rows

    def _resolve_ee_spec(self, workflow: Any, request: StudioBacktestRunCreateRequest) -> ExitEngineSpec | None:
        if request.exit_engine.source == "inline" and request.exit_engine.override_spec:
            return ExitEngineSpec.model_validate(request.exit_engine.override_spec)
        runtime_specs = getattr(workflow, "runtime_specs", None)
        raw = getattr(runtime_specs, "ee_spec", None) if runtime_specs is not None else None
        if isinstance(raw, Mapping) and raw.get("schemaVersion") == "ee.v2":
            return ExitEngineSpec.model_validate(raw)
        return None

    @staticmethod
    def _resolve_order_spec(workflow: Any) -> dict[str, Any]:
        runtime_specs = getattr(workflow, "runtime_specs", None)
        raw = getattr(runtime_specs, "order_spec", None) if runtime_specs is not None else None
        return dict(raw) if isinstance(raw, Mapping) else {}

    def _extract_latest_signal(self, output: Any) -> Mapping[str, Any] | None:
        if not isinstance(output, Mapping):
            return None
        candidates = [
            output.get("latestSignal"),
            output.get("latest_signal"),
            output.get("signal"),
        ]
        for candidate in candidates:
            if isinstance(candidate, Mapping):
                return candidate
        for key in ("runtimeSignals", "signals"):
            values = output.get(key)
            if isinstance(values, list) and values:
                last = values[-1]
                if isinstance(last, Mapping):
                    return last
        data = output.get("data")
        if isinstance(data, Mapping):
            return self._extract_latest_signal(data)
        return None

    def _fill_price(self, bar: Mapping[str, Any], execution: StudioBacktestExecutionConfig) -> float:
        if execution.fill_model.type == "bar_close":
            base = float(bar["close"])
        else:
            base = float(bar["open"])
        offset = execution.slippage_model.ticks * execution.slippage_model.tick_size
        return base + offset

    def _order_runner_exit_plan(
        self,
        *,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        quantity: float,
        price: float,
        attempt: int = 1,
        market_fallback_approved: bool = False,
    ) -> dict[str, Any] | None:
        exit_protection = order_spec.get("exitProtection")
        if not isinstance(exit_protection, Mapping) or not bool(exit_protection.get("enabled")):
            return None
        target_stop_price = self._coerce_optional_numeric_value(
            signal.get("targetStopPrice")
            or signal.get("target_stop_price")
            or signal.get("stopPrice")
            or signal.get("stop_price")
        )
        if target_stop_price is None:
            return None
        raw_side = str(signal.get("action") or signal.get("side") or "").strip().upper()
        if raw_side not in {"BUY", "SELL"}:
            return None
        position_side = str(signal.get("positionSide") or signal.get("position_side") or "").strip().upper()
        if position_side not in {"LONG", "SHORT"}:
            position_side = "LONG" if raw_side == "SELL" else "SHORT"
        intent = ExitExecutionIntent.model_validate(
            {
                "intentId": str(signal.get("signalId") or signal.get("id") or f"bt-exit-{uuid4().hex[:16]}"),
                "symbol": str(signal.get("symbol") or ""),
                "side": raw_side,
                "quantity": quantity,
                "positionSide": position_side,
                "targetStopPrice": target_stop_price,
                "triggerPrice": self._coerce_numeric_value(signal.get("triggerPrice") or signal.get("trigger_price"), price),
                "reason": str(signal.get("reason") or "backtest_exit_protection"),
                "decisionTraceId": str(signal.get("decisionTraceId") or signal.get("decision_trace_id") or ""),
                "orderSpecId": str(order_spec.get("orderSpecId") or order_spec.get("id") or ""),
            }
        )
        quote = ExecutionQuote.model_validate(
            {
                "symbol": intent.symbol,
                "last": price,
                "bid": self._coerce_optional_numeric_value(signal.get("bid") or signal.get("bestBid") or signal.get("best_bid")),
                "ask": self._coerce_optional_numeric_value(signal.get("ask") or signal.get("bestAsk") or signal.get("best_ask")),
            }
        )
        plan = build_exit_execution_plan(
            order_spec=order_spec,
            intent=intent,
            quote=quote,
            runtime_adapter="backtest",
            attempt=attempt,
            market_fallback_approved=market_fallback_approved,
        )
        action = plan.actions[0] if plan.actions else None
        return {
            "schemaVersion": plan.schema_version,
            "planId": plan.plan_id,
            "intentId": plan.intent_id,
            "orderSpecId": plan.order_spec_id,
            "runtimeAdapter": plan.runtime_adapter,
            "status": plan.status,
            "reason": plan.reason,
            "orderType": action.order_type if action is not None else None,
            "limitPrice": action.limit_price if action is not None else None,
            "targetStopPrice": plan.target_stop_price,
            "preExitPrice": plan.pre_exit_price,
            "triggerPrice": plan.trigger_price,
            "tickSize": plan.tick_size,
            "attempt": plan.attempt,
            "trace": plan.trace,
            "actions": [item.model_dump(by_alias=True) for item in plan.actions],
        }

    def _resolve_order_runner_backtest_fill(
        self,
        *,
        order_spec: Mapping[str, Any],
        signal: Mapping[str, Any],
        quantity: float,
        price: float,
        bar: Mapping[str, Any],
    ) -> tuple[float | None, dict[str, Any] | None]:
        first_plan = self._order_runner_exit_plan(
            order_spec=order_spec,
            signal=signal,
            quantity=quantity,
            price=price,
            attempt=1,
        )
        if first_plan is None:
            return None, None
        max_attempts = self._order_runner_max_attempts(order_spec)
        last_plan = first_plan
        for attempt in range(1, max_attempts + 1):
            plan = first_plan if attempt == 1 else self._order_runner_exit_plan(
                order_spec=order_spec,
                signal=signal,
                quantity=quantity,
                price=price,
                attempt=attempt,
            )
            if plan is None:
                return None, None
            last_plan = plan
            if plan.get("status") != "planned":
                return None, self._enrich_order_runner_backtest_plan(plan, filled=False, attempts=attempt)
            order_type = str(plan.get("orderType") or "").upper()
            if order_type == "MKT":
                return price, self._enrich_order_runner_backtest_plan(
                    plan,
                    filled=True,
                    attempts=attempt,
                    filled_price=price,
                    fallback_used=bool(plan.get("reason") == "market_fallback_exit"),
                )
            limit_price = self._coerce_optional_numeric_value(plan.get("limitPrice"))
            if order_type == "LMT" and limit_price is not None and self._order_runner_limit_fills(plan, bar, limit_price):
                return limit_price, self._enrich_order_runner_backtest_plan(
                    plan,
                    filled=True,
                    attempts=attempt,
                    filled_price=limit_price,
                )
        fallback_plan = self._order_runner_exit_plan(
            order_spec=order_spec,
            signal=signal,
            quantity=quantity,
            price=price,
            attempt=max_attempts + 1,
            market_fallback_approved=False,
        )
        if fallback_plan is None:
            return None, self._enrich_order_runner_backtest_plan(last_plan, filled=False, attempts=max_attempts)
        if fallback_plan.get("status") == "planned" and str(fallback_plan.get("orderType") or "").upper() == "MKT":
            return price, self._enrich_order_runner_backtest_plan(
                fallback_plan,
                filled=True,
                attempts=max_attempts + 1,
                filled_price=price,
                fallback_used=True,
            )
        return None, self._enrich_order_runner_backtest_plan(fallback_plan, filled=False, attempts=max_attempts)

    @staticmethod
    def _order_runner_max_attempts(order_spec: Mapping[str, Any]) -> int:
        exit_protection = order_spec.get("exitProtection")
        execution = exit_protection.get("execution") if isinstance(exit_protection, Mapping) else None
        retry = execution.get("retry") if isinstance(execution, Mapping) else None
        try:
            retry_config = retry if isinstance(retry, Mapping) else {}
            parsed = int(retry_config.get("maxAttempts") or retry_config.get("max_attempts") or 1)
        except (TypeError, ValueError):
            parsed = 1
        return max(parsed, 1)

    @staticmethod
    def _order_runner_limit_fills(plan: Mapping[str, Any], bar: Mapping[str, Any], limit_price: float) -> bool:
        high = StudioBacktestRunner._coerce_optional_numeric_value(bar.get("high")) or limit_price
        low = StudioBacktestRunner._coerce_optional_numeric_value(bar.get("low")) or limit_price
        if high < low:
            high, low = low, high
        actions = plan.get("actions")
        action = actions[0] if isinstance(actions, list) and actions and isinstance(actions[0], Mapping) else {}
        side = str(action.get("side") or "").strip().upper()
        if side == "SELL":
            return high >= limit_price
        if side == "BUY":
            return low <= limit_price
        return low <= limit_price <= high

    @staticmethod
    def _enrich_order_runner_backtest_plan(
        plan: Mapping[str, Any],
        *,
        filled: bool,
        attempts: int,
        filled_price: float | None = None,
        fallback_used: bool = False,
    ) -> dict[str, Any]:
        enriched = dict(plan)
        target = StudioBacktestRunner._coerce_optional_numeric_value(enriched.get("targetStopPrice"))
        tick_size = StudioBacktestRunner._coerce_optional_numeric_value(enriched.get("tickSize"))
        limit_price = StudioBacktestRunner._coerce_optional_numeric_value(enriched.get("limitPrice"))
        enriched.update(
            {
                "filled": filled,
                "attempts": attempts,
                "plannedLimitPrice": limit_price,
                "filledPrice": filled_price,
                "fallbackUsed": fallback_used,
            }
        )
        if target is not None and filled_price is not None and tick_size and tick_size > 0:
            enriched["realizedSlippageTicks"] = round(abs(filled_price - target) / tick_size, 6)
        return enriched

    def _update_excursion(self, position: _OpenPosition, price: float) -> None:
        favorable = price - position.entry_price if position.side == "LONG" else position.entry_price - price
        adverse = -favorable
        position.mfe = max(position.mfe, favorable)
        position.mae = max(position.mae, adverse)

    async def _set_status(self, run_id: str, status: str, progress: float, message: str) -> None:
        state = self._state(run_id)
        state.summary.status = status  # type: ignore[assignment]
        state.summary.progress = progress
        state.summary.status_message = message
        now = datetime.now(UTC)
        state.summary.updated_at = now
        if state.summary.started_at is None:
            state.summary.started_at = now
        await self._persist_run_now(run_id)
        await self._append_log(run_id, "info", message, {})
        await self._notify(run_id)

    async def _append_log(self, run_id: str, level: str, message: str, context: dict[str, Any]) -> None:
        state = self._state(run_id)
        log = StudioBacktestLogEntry(
            timestamp=datetime.now(UTC),
            level=level,
            message=message,
            context=context,
        )
        log_index = state.next_log_index
        state.next_log_index += 1
        state.logs.append(log)
        if len(state.logs) > 500:
            state.logs = state.logs[-500:]
        if self._repository is not None:
            await self._repository.save_log(run_id, log_index, log)
        await self._notify(run_id)

    async def _heartbeat_status(
        self,
        run_id: str,
        done: asyncio.Event,
        label: str,
        *,
        start_progress: float,
        end_progress: float,
        estimate_progress: bool = True,
        include_bars: bool = True,
    ) -> None:
        started = datetime.now(UTC)
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), timeout=5.0)
                break
            except asyncio.TimeoutError:
                state = self._state(run_id)
                elapsed = max((datetime.now(UTC) - started).total_seconds(), 0.0)
                if estimate_progress:
                    progress = min(end_progress, start_progress + (elapsed / 120.0) * (end_progress - start_progress))
                    state.summary.progress = max(state.summary.progress, progress)
                suffix = ""
                if include_bars and state.summary.total_bars:
                    suffix = f" {state.summary.processed_bars}/{state.summary.total_bars} bars."
                state.summary.status_message = (
                    f"{self._virtual_chunk_status_prefix(state)}{label} ({int(elapsed)}s elapsed).{suffix}"
                )
                state.summary.updated_at = datetime.now(UTC)
                await self._persist_run_now(run_id)
                await self._append_log(run_id, "info", state.summary.status_message, {})

    @staticmethod
    def _virtual_chunk_status_prefix(state: _RunState) -> str:
        if state.virtual_chunk_total > 0:
            return f"Internal batch {state.virtual_chunk_index}/{state.virtual_chunk_total} · "
        return ""

    async def _notify(self, run_id: str) -> None:
        state = self._state(run_id)
        state.stream_version += 1
        async with state.condition:
            state.condition.notify_all()

    async def _push_result_notification(self, run_id: str, *, error: str | None = None) -> None:
        manager = self._notification_manager
        if manager is None:
            return
        state = self._state(run_id)
        summary = state.summary
        request = state.request
        status = str(summary.status)
        level = "error" if status == "failed" else ("warning" if status == "cancelled" else "info")
        title = {
            "failed": "Backtest failed",
            "cancelled": "Backtest cancelled",
            "passed": "Backtest passed",
            "completed": "Backtest completed",
        }.get(status, "Backtest finished")
        message = f"{title}: {run_id}"
        detail = error or getattr(summary, "error", None)
        if detail:
            message = f"{message} - {detail}"
        notification = await manager.push(
            message,
            level=level,
            category="strategy_studio.backtest",
            title=title,
            metadata={
                "event": "backtest.run.finished",
                "tenantId": _worker_context_value(request.worker_context, "__cloudTenantId__", "cloudTenantId", default="public-cloud"),
                "userId": _worker_context_value(request.worker_context, "__cloudUserId__", "cloudUserId", default="guest"),
                "runId": run_id,
                "workflowId": request.workflow_id,
                "batchId": getattr(request, "batch_id", None),
                "symbols": list(request.symbols or []),
                "timeframe": request.timeframe,
                "status": status,
                "statusMessage": summary.status_message,
                "error": detail,
                "totalPnl": summary.total_pnl,
                "winRate": summary.win_rate,
                "tradeCount": summary.live_trade_count,
            },
        )
        if self._publisher is not None:
            with contextlib.suppress(Exception):
                await self._publisher.publish(STUDIO_NOTIFICATIONS_REDIS_CHANNEL, notification.to_dict())

    async def _load_persisted_runs(self) -> None:
        if self._repository is None:
            return
        pending_run_ids: list[str] = []
        for request, summary in await self._repository.load_states():
            try:
                logs: list[StudioBacktestLogEntry] = []
                should_requeue = summary.status == "queued"
                should_persist = False
                if summary.status == "queued":
                    summary.status = "queued"
                    summary.progress = (
                        min(0.99, summary.processed_bars / summary.total_bars)
                        if summary.total_bars > 0
                        else summary.progress
                    )
                    summary.status_message = "Backtest requeued after Strategy Studio service restart."
                    summary.started_at = None
                    summary.finished_at = None
                    summary.updated_at = datetime.now(UTC)
                    logs.append(
                        StudioBacktestLogEntry(
                            timestamp=datetime.now(UTC),
                            level="warn",
                            message="Backtest requeued after Strategy Studio service restart.",
                            context={},
                        )
                    )
                    should_persist = True
                elif summary.status == "running":
                    active = await self._studio_service.is_worker_pool_job_active("backtests", summary.run_id)
                    if not active:
                        now = datetime.now(UTC)
                        summary.status = "failed"
                        summary.progress = 1.0
                        summary.status_message = "Backtest worker was interrupted before completion."
                        summary.error = "No active worker owns the persisted running backtest after service restart."
                        summary.finished_at = now
                        summary.updated_at = now
                        logs.append(
                            StudioBacktestLogEntry(
                                timestamp=now,
                                level="error",
                                message=summary.status_message,
                                context={"reason": "worker_ownership_lost"},
                            )
                        )
                        should_persist = True
                summary.start_time = summary.start_time or request.start_time
                summary.end_time = summary.end_time or request.end_time
                if not summary.timeframes:
                    summary.timeframes = request.timeframes or [request.timeframe]
                self._runs[summary.run_id] = _RunState(
                    request=request,
                    summary=summary,
                    logs=logs,
                    trades=[],
                    report=None,
                    next_log_index=len(logs),
                    persisted_trade_count=0,
                )
                if should_persist:
                    await self._persist_run_now(summary.run_id)
                if should_requeue:
                    pending_run_ids.append(summary.run_id)
            except Exception:
                continue
        for run_id in pending_run_ids:
            state = self._runs.get(run_id)
            if state is not None and (state.task is None or state.task.done()):
                state.task = self._create_run_task(run_id)

    def _persist_state(self, run_id: str, *, include_request: bool = False, include_report: bool = False) -> None:
        state = self._runs.get(run_id)
        if state is None:
            return
        if self._repository is None:
            return
        try:
            task = asyncio.create_task(
                self._repository.save_state(
                    request=state.request,
                    summary=state.summary,
                    logs=list(state.logs),
                    trades=list(state.trades),
                    report=state.report if include_report else None,
                )
            )
        except RuntimeError:
            return
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def _persist_run_now(self, run_id: str) -> None:
        state = self._runs.get(run_id)
        repository = getattr(self, "_repository", None)
        if state is None or repository is None:
            return
        await repository.save_run(request=state.request, summary=state.summary)

    async def _persist_pending_trades(self, run_id: str) -> None:
        state = self._runs.get(run_id)
        repository = getattr(self, "_repository", None)
        if state is None or repository is None:
            return
        pending = state.trades[state.persisted_trade_count :]
        if not pending:
            return
        await repository.save_trades(run_id, pending)
        state.persisted_trade_count = len(state.trades)

    def _legacy_run_file(self, run_id: str, filename: str) -> Path | None:
        run_dir = getattr(self, "_run_dir", None)
        if not callable(run_dir):
            return None
        try:
            path = run_dir(run_id)
        except Exception:
            return None
        return Path(path) / filename

    def _state(self, run_id: str) -> _RunState:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
        return state

    @staticmethod
    def _fingerprint(payload: Mapping[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str).encode("utf-8")
        ).hexdigest()
