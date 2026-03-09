"""In-memory backtest state repository."""

from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import contextlib
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import Any
from uuid import uuid4

import httpx

from src.common.market_data.aggregation import aggregate_records, normalize_interval_token, resolve_interval_spec
from src.market_data.storage import DataUnavailableError, HistoricalDataProvider, LocalDataIndexer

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
    report: dict[str, Any] = field(default_factory=dict)
    trades: list[BacktestTradeRecord] = field(default_factory=list)
    log_path: str | None = None


@dataclass(slots=True)
class _SyntheticTrade:
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    side: str
    quantity: float
    pnl: float
    exit_reason: str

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
            quantity=self.quantity,
            pnl=self.pnl,
            exit_reason=self.exit_reason,
            holding_seconds=self.holding_seconds,
        )


class BacktestRepository:
    """Simple in-memory storage for compatibility endpoints."""

    def __init__(self, settings: BacktestServiceSettings) -> None:
        self._settings = settings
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

        self._subscriptions: dict[str, _SubscriptionState] = {}
        self._orders: list[OrderRecord] = []
        self._positions: dict[str, _PositionState] = {}
        self._runs: dict[str, _BacktestRunState] = {}
        self._run_events: dict[str, list[BacktestRunEvent]] = {}
        self._run_tasks: dict[str, threading.Thread] = {}
        self._log_dir = Path(settings.log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._purge_expired_logs()

        self._next_order_id = 1
        self._account_subscription_count = 0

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

        price = self._replay.next_price(state.symbol)
        timestamp = datetime.now(UTC)
        return MarketLatestBarResponse(
            status="ok",
            timestamp=timestamp,
            open=round(price - 0.25, 4),
            high=round(price + 0.4, 4),
            low=round(max(0.01, price - 0.45), 4),
            close=price,
            volume=1200.0,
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

        mid = self._replay.current_price(state.symbol)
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

        last = self._replay.next_price(state.symbol)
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
        market_price = self._replay.current_price(symbol)
        match = self._matching.match(
            side=request.side,
            quantity=request.quantity,
            order_type=request.order_type,
            market_price=market_price,
            limit_price=request.limit_price,
        )

        now = datetime.now(UTC)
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
            market_price = self._replay.current_price(symbol)
            unrealized = (market_price - state.avg_cost) * state.quantity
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
        net_liquidation = self._settings.initial_cash + unrealized

        fields = {
            "NetLiquidation": AccountField(value=f"{net_liquidation:.2f}", currency=self._settings.currency),
            "UnrealizedPnL": AccountField(value=f"{unrealized:.2f}", currency=self._settings.currency),
            "GrossPositionValue": AccountField(value=f"{gross_position:.2f}", currency=self._settings.currency),
        }
        metrics = {
            "net_liquidation": round(net_liquidation, 6),
            "unrealized_pnl": round(unrealized, 6),
            "gross_position_value": round(gross_position, 6),
            "cash": round(self._settings.initial_cash, 6),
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

        log_path = self._log_dir / f"{run_id}.jsonl"
        state = _BacktestRunState(
            run_id=run_id,
            strategy_id=request.strategy_id,
            strategy_name=request.strategy_name.strip() or "strategy",
            symbols=symbols,
            timeframe=timeframe,
            status="running",
            progress=0.02,
            start_time=request.start_time,
            end_time=request.end_time,
            started_at=now,
            finished_at=None,
            created_at=now,
            updated_at=now,
            report={},
            trades=[],
            log_path=str(log_path),
        )
        self._runs[run_id] = state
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
        self._run_tasks[run_id] = worker
        worker.start()
        return self._to_run_summary(state)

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
        bar_counts: list[int] = []
        trades: list[_SyntheticTrade] = []
        total_signals = 0
        blocked_by_risk = 0
        try:
            for index, symbol in enumerate(symbols, start=1):
                phase_base = 0.08 + ((index - 1) / max(len(symbols), 1)) * 0.7
                phase_end = 0.08 + (index / max(len(symbols), 1)) * 0.7
                self._update_run_state(
                    run_id,
                    progress=min(0.9, phase_base),
                    status_message=f"校验本地数据 {symbol} ({index}/{len(symbols)})",
                )
                await self._ensure_local_availability(
                    symbol=symbol,
                    timeframe=timeframe,
                    start=request.start_time,
                    end=request.end_time,
                )
                bar_counts.append(1)
                self._update_run_state(
                    run_id,
                    progress=min(0.92, phase_base + (phase_end - phase_base) * 0.2),
                    status_message=f"运行策略回放 {symbol} ({index}/{len(symbols)})",
                )
                symbol_trades, symbol_signals, symbol_blocked = await self._run_strategy_replay(
                    run_id=run_id,
                    symbol=symbol,
                    strategy_name=request.strategy_name,
                    timeframe=timeframe,
                    start=request.start_time,
                    end=request.end_time,
                    exit_profile=request.exit_profile,
                    parameters=dict(request.parameters or {}),
                    log_path=log_path,
                )
                trades.extend(symbol_trades)
                total_signals += symbol_signals
                blocked_by_risk += symbol_blocked
                self._append_log(
                    log_path,
                    level="info",
                    message="Symbol replay finished",
                    context={
                    "symbol": symbol,
                    "bars": "validated_via_local_index",
                    "signals": symbol_signals,
                    "trades": len(symbol_trades),
                    "blocked_by_risk": symbol_blocked,
                },
            )
                self._update_run_state(
                    run_id,
                    progress=min(0.95, phase_end),
                    status_message=f"{symbol} 回放完成，正在处理下一个 symbol。",
                )

            if not bar_counts or max(bar_counts) <= 0:
                raise ValueError("no bars available for requested range")

            self._update_run_state(run_id, progress=0.96, status_message="正在生成回测报告。")
            trades.sort(key=lambda item: item.exit_time)
            report = self._build_report(
                run_id=run_id,
                strategy_name=request.strategy_name,
                symbols=symbols,
                timeframe=timeframe,
                trades=trades,
                total_signals=total_signals,
                blocked_by_risk=blocked_by_risk,
                generated_at=created_at,
            )
            trade_records = [trade.to_record() for trade in trades]
            effective_bar_count = min(count for count in bar_counts if count > 0)

            state.report = report
            state.trades = trade_records
            state.status = "completed"
            state.progress = 1.0
            state.finished_at = datetime.now(UTC)
            state.updated_at = state.finished_at
            state.status_message = "回测已完成。"
            self._append_run_event(
                run_id,
                stage="run",
                event_name="backtest.run.completed",
                message="Backtest run finished",
                payload={
                    "bar_count": effective_bar_count,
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
        except Exception as exc:
            failure_time = datetime.now(UTC)
            state.status = "failed"
            state.progress = 1.0
            state.finished_at = failure_time
            state.updated_at = failure_time
            state.status_message = str(exc)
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
        finally:
            self._run_tasks.pop(run_id, None)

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

    async def _fetch_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        normalized = normalize_interval_token(timeframe) or "1m"
        source_interval = normalized if normalized in {"1m", "1h", "1d", "1w", "1mo", "1y"} else "1m"
        source_timeframe = f"bar_{source_interval}"
        try:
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

    def list_runs(self) -> list[BacktestRunSummary]:
        runs = [self._to_run_summary(item) for item in self._runs.values()]
        runs.sort(key=lambda item: item.created_at, reverse=True)
        return runs

    def get_run(self, run_id: str) -> BacktestRunSummary:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
        return self._to_run_summary(state)

    def delete_run(self, run_id: str) -> None:
        state = self._runs.pop(run_id, None)
        if state is None:
            raise KeyError("run_not_found")
        self._run_tasks.pop(run_id, None)
        self._run_events.pop(run_id, None)
        if state.log_path:
            with contextlib.suppress(OSError):
                Path(state.log_path).unlink()

    def get_run_events(self, run_id: str) -> list[BacktestRunEvent]:
        if run_id not in self._runs:
            raise KeyError("run_not_found")
        items = list(self._run_events.get(run_id, []))
        items.sort(key=lambda item: item.timestamp)
        return items

    def get_run_trades(self, run_id: str) -> BacktestRunTradesResponse:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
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

    def get_report(self, run_id: str) -> BacktestReportResponse:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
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

    @staticmethod
    def _format_cli_timestamp(value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")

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
                    quantity=self._safe_float(item.get("quantity"), 1.0),
                    pnl=round(self._safe_float(item.get("pnl")), 2),
                    exit_reason=str(item.get("exit_reason") or "unknown"),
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
        wins = [trade for trade in trades if trade.pnl > 0]
        losses = [trade for trade in trades if trade.pnl < 0]
        total_pnl = round(sum(trade.pnl for trade in trades), 2)
        ending_equity = round(initial_cash + total_pnl, 2)
        win_rate = (len(wins) / len(trades)) if trades else 0.0
        curve, max_drawdown = self._build_equity_curve(trades, initial_cash=initial_cash)
        avg_holding_seconds = (
            sum(trade.holding_seconds for trade in trades) / len(trades) if trades else 0.0
        )
        gross_profit = sum(trade.pnl for trade in wins)
        gross_loss = abs(sum(trade.pnl for trade in losses))
        profit_factor = round(gross_profit / gross_loss, 4) if gross_loss > 0 else (999.0 if gross_profit > 0 else 0.0)
        report = {
            "summary": {
                "initial_cash": initial_cash,
                "ending_equity": ending_equity,
                "return_ratio": round(total_pnl / initial_cash, 6) if initial_cash else 0.0,
                "max_drawdown": round(max_drawdown / initial_cash, 6) if initial_cash else 0.0,
                "gross_profit": round(gross_profit, 2),
                "gross_loss": round(gross_loss, 2),
                "profit_factor": profit_factor,
                "trade_count": len(trades),
            },
            "order_stats": {
                "total_signals": total_signals,
                "total_orders": len(trades),
                "filled_orders": len(trades),
                "wins": len(wins),
                "losses": len(losses),
                "win_rate": round(win_rate, 6),
            },
            "risk_stats": {
                "blocked_by_risk": blocked_by_risk,
                "avg_holding_seconds": int(avg_holding_seconds),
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
            handle.write(json.dumps(payload, ensure_ascii=True) + "\n")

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
        state.updated_at = datetime.now(UTC)

    @staticmethod
    def _to_run_summary(state: _BacktestRunState) -> BacktestRunSummary:
        return BacktestRunSummary(
            run_id=state.run_id,
            strategy_id=state.strategy_id,
            strategy_name=state.strategy_name,
            symbols=list(state.symbols),
            timeframe=state.timeframe,
            status=state.status,
            progress=state.progress,
            start_time=state.start_time,
            end_time=state.end_time,
            started_at=state.started_at,
            finished_at=state.finished_at,
            created_at=state.created_at,
            updated_at=state.updated_at,
            status_message=state.status_message,
        )

    def _apply_fill(self, *, symbol: str, side: str, quantity: float, price: float) -> None:
        signed_qty = quantity if side.strip().upper() in {"BUY", "BOT", "LONG"} else -quantity
        state = self._positions.setdefault(symbol, _PositionState())

        old_qty = state.quantity
        new_qty = old_qty + signed_qty

        if abs(new_qty) < 1e-12:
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
        if abs(signed_qty) < abs(old_qty):
            state.quantity = new_qty
            return

        state.quantity = new_qty
        state.avg_cost = price


__all__ = ["BacktestRepository"]
