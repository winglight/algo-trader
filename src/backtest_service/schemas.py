"""Pydantic schemas for the Backtest service compatibility API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field


class HealthResponse(BaseModel):
    status: str
    mode: str = "backtest"
    redis_db: int
    mariadb_database: str
    timestamp: datetime


class MarketSubscriptionStartRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    subscription_id: str | None = None
    owner_id: str | None = None
    source: str = "strategy"
    symbol: str
    sec_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    enable_dom: bool = True
    enable_ticker: bool = True
    enable_bars: bool = True
    depth_rows: int | None = Field(default=5, ge=1)
    metadata: dict[str, Any] | None = None


class MarketSubscriptionSubscriber(BaseModel):
    model_config = ConfigDict(extra="allow")

    owner_id: str
    source: str | None = None
    stream: str | None = None
    subscribed_at: datetime | None = None


class MarketSubscriptionResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    subscription_id: str
    status: str
    symbol: str
    symbol_state: Mapping[str, Any] | None = None
    enable_dom: bool
    enable_ticker: bool
    enable_bars: bool
    streams: Mapping[str, Any] | None = None
    metadata: Mapping[str, Any] = Field(default_factory=dict)
    subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    dom_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    ticker_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    bar_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    stop_allowed: bool = True


class MarketSubscriptionConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    subscription_id: str
    symbol: str
    sec_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    enable_dom: bool = False
    enable_ticker: bool = False
    enable_bars: bool = False
    symbol_metadata: Mapping[str, Any] | None = None
    stop_allowed: bool = True
    dom_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    ticker_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    bar_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    streams: Mapping[str, Any] | None = None
    metadata: Mapping[str, Any] | None = None


class MarketSubscriptionStopRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    subscription_id: str | None = None
    symbol: str
    owner_id: str | None = None
    source: str | None = None
    enable_dom: bool | None = None
    enable_ticker: bool | None = None
    enable_bars: bool | None = None


class MarketSubscriptionStopResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    subscription_id: str
    symbol: str
    status: str
    enable_dom: bool
    enable_ticker: bool
    enable_bars: bool
    subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    dom_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    ticker_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)
    bar_subscribers: list[MarketSubscriptionSubscriber] = Field(default_factory=list)


class MarketLatestBarResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str = "ok"
    reason: str | None = None
    timestamp: datetime | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: float | None = None
    subscription_id: str
    symbol: str
    metadata: Mapping[str, Any] | None = None


class MarketLatestDOMResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str = "ok"
    reason: str | None = None
    subscription_id: str
    symbol: str
    timestamp: datetime | None = None
    bids: list[dict[str, Any]] = Field(default_factory=list)
    asks: list[dict[str, Any]] = Field(default_factory=list)
    depth: int = 5
    metadata: Mapping[str, Any] | None = None


class MarketLatestTickerResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str = "ok"
    reason: str | None = None
    subscription_id: str
    symbol: str
    timestamp: datetime | None = None
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    close: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    last_size: float | None = None
    mid_price: float | None = None
    spread: float | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None
    metadata: Mapping[str, Any] | None = None


class OrderSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    symbol: str
    side: str
    quantity: float
    order_type: str = "MKT"
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str | None = None
    exchange: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str = "STK"
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None
    metrics_owner_id: str | None = None


class OrderRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    symbol: str
    side: str
    quantity: float
    order_type: str
    status: str
    filled_quantity: float
    avg_fill_price: float | None = None
    account: str | None = None
    sec_type: str | None = None
    created_at: datetime
    updated_at: datetime
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None


class OrderSubmitResponse(BaseModel):
    order: OrderRecord


class OrdersListResponse(BaseModel):
    items: list[OrderRecord] = Field(default_factory=list)
    total: int
    page: int
    page_size: int
    has_next: bool


class OrdersSyncResponse(BaseModel):
    accepted: bool = True
    job_id: str
    started: bool = True
    status: str
    received_at: datetime


class AccountField(BaseModel):
    value: str | None = None
    currency: str | None = None


class AccountSummaryResponse(BaseModel):
    account: str
    currency: str | None = None
    updated_at: datetime
    fields: dict[str, AccountField] = Field(default_factory=dict)
    metrics: dict[str, float] = Field(default_factory=dict)


class AccountSubscriptionStatus(BaseModel):
    status: str
    subscriptions: int


class PositionRecord(BaseModel):
    account: str
    contract_id: int | None = None
    symbol: str | None = None
    sec_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    position: float
    avg_cost: float
    price_scale: float = 1.0
    price_scale_source: str | None = None
    market_price: float | None = None
    mark_price: float | None = None
    unrealized_pnl: float | None = None
    loss_started_at: datetime | None = None
    loss_duration: float | None = None


class PositionsResponse(BaseModel):
    account: str
    currency: str | None = None
    updated_at: datetime
    positions: list[PositionRecord] = Field(default_factory=list)
    count: int


class BacktestRunRequest(BaseModel):
    run_id: str | None = None
    strategy_id: int | None = None
    strategy_name: str = "strategy"
    symbols: list[str] = Field(default_factory=list)
    timeframe: str = "1m"
    start_time: datetime | None = None
    end_time: datetime | None = None
    exit_profile: str | None = None
    parameters: Mapping[str, Any] = Field(default_factory=dict)
    use_precomputed: bool = False
    bar_count: int | None = Field(default=None, ge=10, le=5000)


class BacktestRunSummary(BaseModel):
    run_id: str
    strategy_id: int | None = None
    strategy_name: str
    symbols: list[str] = Field(default_factory=list)
    timeframe: str
    exit_profile: str | None = None
    parameters: Mapping[str, Any] = Field(default_factory=dict)
    status: str
    progress: float = Field(default=1.0, ge=0.0, le=1.0)
    start_time: datetime | None = None
    end_time: datetime | None = None
    started_at: datetime
    finished_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    status_message: str | None = None
    processed_bars: int = Field(default=0, ge=0)
    total_bars: int = Field(default=0, ge=0)
    current_bar_time: datetime | None = None
    live_trade_count: int = Field(default=0, ge=0)
    total_pnl: float | None = None
    win_rate: float | None = None


class BacktestRunEvent(BaseModel):
    run_id: str
    timestamp: datetime
    stage: str
    event_name: str
    level: str = "info"
    message: str | None = None
    payload: Mapping[str, Any] = Field(default_factory=dict)


class BacktestRunResponse(BaseModel):
    run: BacktestRunSummary


class BacktestRunsResponse(BaseModel):
    items: list[BacktestRunSummary] = Field(default_factory=list)
    total: int = 0


class BacktestRunEventsResponse(BaseModel):
    run_id: str
    items: list[BacktestRunEvent] = Field(default_factory=list)
    total: int = 0


class BacktestTradeRecord(BaseModel):
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    side: str
    position: float | None = None
    quantity: float
    pnl: float
    exit_reason: str
    holding_seconds: float
    mae: float | None = None
    mfe: float | None = None


class BacktestRunTradesResponse(BaseModel):
    run_id: str
    items: list[BacktestTradeRecord] = Field(default_factory=list)
    total: int = 0


class BacktestLogEntry(BaseModel):
    timestamp: datetime
    level: str = "info"
    message: str
    context: Mapping[str, Any] = Field(default_factory=dict)


class BacktestRunLogsResponse(BaseModel):
    run_id: str
    items: list[BacktestLogEntry] = Field(default_factory=list)
    total: int = 0


class BacktestBackfillRequest(BaseModel):
    symbol: str
    timeframe: str
    start: datetime
    end: datetime


class BacktestBackfillResponse(BaseModel):
    started: bool = True
    pid: int | None = None
    command: str
    source_timeframe: str
    output_dir: str


class BacktestReportResponse(BaseModel):
    run_id: str
    strategy_name: str
    symbols: list[str] = Field(default_factory=list)
    timeframe: str
    status: str
    generated_at: datetime
    summary: Mapping[str, Any] = Field(default_factory=dict)
    pnl_curve: list[Mapping[str, Any]] = Field(default_factory=list)
    order_stats: Mapping[str, Any] = Field(default_factory=dict)
    risk_stats: Mapping[str, Any] = Field(default_factory=dict)
    conversion_stats: Mapping[str, Any] = Field(default_factory=dict)
    trades: list[BacktestTradeRecord] = Field(default_factory=list)


class BacktestCompareRequest(BaseModel):
    run_ids: list[str] = Field(default_factory=list, min_length=1, max_length=20)


class BacktestCompareEntry(BaseModel):
    run_id: str
    strategy_name: str
    return_ratio: float
    max_drawdown: float
    win_rate: float
    total_orders: int
    total_signals: int
    signal_to_order_conversion: float


class BacktestCompareResponse(BaseModel):
    items: list[BacktestCompareEntry] = Field(default_factory=list)
    best_run_id: str | None = None


class BacktestStrategyOption(BaseModel):
    id: int | None = None
    name: str
    strategy_type: str | None = None
    parameters: Mapping[str, Any] = Field(default_factory=dict)
    primary_symbol: str | None = None
    secondary_symbol: str | None = None


class BacktestStrategyDetailResponse(BaseModel):
    strategy: BacktestStrategyOption
    parameter_definitions: list[Mapping[str, Any]] = Field(default_factory=list)


class BacktestStrategiesResponse(BaseModel):
    items: list[BacktestStrategyOption] = Field(default_factory=list)
    total: int = 0


class BacktestExitProfileParameter(BaseModel):
    name: str
    label: str
    type: str
    default_value: float | int | str | bool | None = None
    min: float | int | None = None
    max: float | int | None = None
    step: float | int | None = None


class BacktestExitProfile(BaseModel):
    id: str
    name: str
    description: str | None = None
    parameters: list[BacktestExitProfileParameter] = Field(default_factory=list)


class BacktestExitProfilesResponse(BaseModel):
    items: list[BacktestExitProfile] = Field(default_factory=list)


__all__ = [
    "HealthResponse",
    "MarketSubscriptionStartRequest",
    "MarketSubscriptionResponse",
    "MarketSubscriptionConfig",
    "MarketSubscriptionStopRequest",
    "MarketSubscriptionStopResponse",
    "MarketLatestBarResponse",
    "MarketLatestDOMResponse",
    "MarketLatestTickerResponse",
    "OrderSubmissionRequest",
    "OrderRecord",
    "OrderSubmitResponse",
    "OrdersListResponse",
    "OrdersSyncResponse",
    "AccountSummaryResponse",
    "AccountSubscriptionStatus",
    "PositionsResponse",
    "BacktestRunRequest",
    "BacktestRunSummary",
    "BacktestRunEvent",
    "BacktestRunResponse",
    "BacktestRunsResponse",
    "BacktestRunEventsResponse",
    "BacktestTradeRecord",
    "BacktestRunTradesResponse",
    "BacktestLogEntry",
    "BacktestRunLogsResponse",
    "BacktestBackfillRequest",
    "BacktestBackfillResponse",
    "BacktestReportResponse",
    "BacktestCompareRequest",
    "BacktestCompareEntry",
    "BacktestCompareResponse",
    "BacktestStrategyOption",
    "BacktestStrategyDetailResponse",
    "BacktestStrategiesResponse",
    "BacktestExitProfileParameter",
    "BacktestExitProfile",
    "BacktestExitProfilesResponse",
]
