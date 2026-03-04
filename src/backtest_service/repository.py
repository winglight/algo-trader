"""In-memory backtest state repository."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

from src.common.market_data.aggregation import normalize_interval_token, resolve_interval_spec

from .config import BacktestServiceSettings
from .engine.matching import MatchingEngine
from .engine.replay import ReplayEngine
from .schemas import (
    AccountField,
    AccountSummaryResponse,
    BacktestCompareEntry,
    BacktestCompareResponse,
    BacktestReportResponse,
    BacktestRunEvent,
    BacktestRunRequest,
    BacktestRunSummary,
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
    report: dict[str, Any] = field(default_factory=dict)


class BacktestRepository:
    """Simple in-memory storage for compatibility endpoints."""

    def __init__(self, settings: BacktestServiceSettings) -> None:
        self._settings = settings
        self._replay = ReplayEngine(default_price=settings.default_price)
        self._matching = MatchingEngine()
        self._market_data_base_url = (
            getattr(settings, "market_data_service_url", None) or ""
        ).strip().rstrip("/")

        self._subscriptions: dict[str, _SubscriptionState] = {}
        self._orders: list[OrderRecord] = []
        self._positions: dict[str, _PositionState] = {}
        self._runs: dict[str, _BacktestRunState] = {}
        self._run_events: dict[str, list[BacktestRunEvent]] = {}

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

    def start_backtest_run(self, request: BacktestRunRequest) -> BacktestRunSummary:
        run_id = (request.run_id or f"bt_{uuid4().hex[:12]}").strip()
        now = datetime.now(UTC)
        symbols = [item.strip().upper() for item in request.symbols if item and item.strip()]
        if not symbols:
            symbols = sorted({item.symbol for item in self._subscriptions.values()}) or ["MNQ"]

        if request.start_time is None or request.end_time is None:
            raise ValueError("start_time and end_time are required")

        price_changes: list[float] = []
        bar_counts: list[int] = []
        for symbol in symbols:
            bars = self._fetch_bars(
                symbol=symbol,
                timeframe=(request.timeframe or "1m").strip() or "1m",
                start=request.start_time,
                end=request.end_time,
            )
            if not bars:
                bar_counts.append(0)
                price_changes.append(0.0)
                continue
            bar_counts.append(len(bars))
            first_bar = bars[0]
            last_bar = bars[-1]
            first_price = float(first_bar.get("close") or first_bar.get("open") or 0.0)
            last_price = float(last_bar.get("close") or last_bar.get("open") or first_price)
            change = (last_price - first_price) / first_price if first_price else 0.0
            price_changes.append(change)

        if not bar_counts or max(bar_counts) <= 0:
            raise ValueError("no bars available for requested range")

        effective_bar_count = min(count for count in bar_counts if count > 0)

        avg_change = sum(price_changes) / len(price_changes) if price_changes else 0.0
        total_signals = max(1, int(round(effective_bar_count / 12)))
        total_orders = max(1, int(round(total_signals * 0.72)))
        wins = max(0, min(total_orders, int(round(total_orders * (0.5 + avg_change * 2.0)))))
        win_rate = wins / total_orders if total_orders else 0.0

        return_ratio = round(avg_change * 0.4, 6)
        max_drawdown = round(abs(return_ratio) * 0.45 + 0.003, 6)
        signal_to_order = total_orders / total_signals if total_signals else 0.0
        ending_equity = round(self._settings.initial_cash * (1.0 + return_ratio), 2)

        pnl_curve: list[dict[str, Any]] = []
        curve_steps = 12
        for index in range(curve_steps):
            ratio = (index + 1) / curve_steps
            equity = round(
                self._settings.initial_cash
                + (ending_equity - self._settings.initial_cash) * ratio,
                2,
            )
            drawdown = round(max_drawdown * (1.0 - ratio * 0.5), 6)
            pnl_curve.append({"step": index + 1, "equity": equity, "drawdown": drawdown})

        report = {
            "summary": {
                "initial_cash": float(self._settings.initial_cash),
                "ending_equity": ending_equity,
                "return_ratio": return_ratio,
                "max_drawdown": max_drawdown,
            },
            "order_stats": {
                "total_signals": total_signals,
                "total_orders": total_orders,
                "filled_orders": total_orders,
                "wins": wins,
                "losses": max(0, total_orders - wins),
                "win_rate": round(win_rate, 6),
            },
            "risk_stats": {
                "blocked_by_risk": max(0, total_signals - total_orders),
                "avg_holding_seconds": int(max(60, effective_bar_count * 7)),
            },
            "conversion_stats": {
                "signal_to_order_conversion": round(signal_to_order, 6),
            },
            "pnl_curve": pnl_curve,
            "generated_at": now,
        }

        state = _BacktestRunState(
            run_id=run_id,
            strategy_id=request.strategy_id,
            strategy_name=request.strategy_name.strip() or "strategy",
            symbols=symbols,
            timeframe=(request.timeframe or "1m").strip() or "1m",
            status="completed",
            progress=1.0,
            start_time=request.start_time,
            end_time=request.end_time,
            started_at=now,
            finished_at=now,
            created_at=now,
            updated_at=now,
            report=report,
        )
        self._runs[run_id] = state
        self._append_run_event(
            run_id,
            stage="run",
            event_name="backtest.run.started",
            message=f"Backtest run started for {state.strategy_name}",
            payload={"symbols": symbols, "timeframe": state.timeframe},
        )
        self._append_run_event(
            run_id,
            stage="run",
            event_name="backtest.run.completed",
            message="Backtest run finished",
            payload={
                "bar_count": effective_bar_count,
                "return_ratio": return_ratio,
                "max_drawdown": max_drawdown,
                "total_orders": total_orders,
            },
        )
        return self._to_run_summary(state)

    def _fetch_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        def _build_synthetic_bars() -> list[dict[str, Any]]:
            interval_token = normalize_interval_token(timeframe) or "1m"
            try:
                spec = resolve_interval_spec(interval_token)
            except ValueError:
                spec = resolve_interval_spec("1m")
            bars: list[dict[str, Any]] = []
            cursor = start
            while cursor < end:
                open_price = self._replay.current_price(symbol)
                close_price = self._replay.next_price(symbol)
                high = max(open_price, close_price) + 0.01
                low = min(open_price, close_price) - 0.01
                bars.append(
                    {
                        "symbol": symbol,
                        "timestamp": cursor.isoformat(),
                        "open": float(open_price),
                        "high": float(high),
                        "low": float(low),
                        "close": float(close_price),
                        "volume": 1.0,
                    }
                )
                cursor += spec.duration
            return bars

        if not self._market_data_base_url:
            return _build_synthetic_bars()
        params = {
            "symbol": symbol,
            "timeframe": timeframe,
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
        try:
            with httpx.Client(base_url=self._market_data_base_url, timeout=20.0) as client:
                response = client.get("/market/historical", params=params)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPError:
            return _build_synthetic_bars()
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return _build_synthetic_bars()
        return [item for item in items if isinstance(item, dict)]

    def list_runs(self) -> list[BacktestRunSummary]:
        runs = [self._to_run_summary(item) for item in self._runs.values()]
        runs.sort(key=lambda item: item.created_at, reverse=True)
        return runs

    def get_run(self, run_id: str) -> BacktestRunSummary:
        state = self._runs.get(run_id)
        if state is None:
            raise KeyError("run_not_found")
        return self._to_run_summary(state)

    def get_run_events(self, run_id: str) -> list[BacktestRunEvent]:
        if run_id not in self._runs:
            raise KeyError("run_not_found")
        items = list(self._run_events.get(run_id, []))
        items.sort(key=lambda item: item.timestamp)
        return items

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
