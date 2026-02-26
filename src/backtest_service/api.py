"""HTTP routes for backtest-service compatibility endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request, status

from .schemas import (
    AccountSubscriptionStatus,
    AccountSummaryResponse,
    BacktestCompareRequest,
    BacktestCompareResponse,
    BacktestReportResponse,
    BacktestRunEventsResponse,
    BacktestRunRequest,
    BacktestRunResponse,
    BacktestRunsResponse,
    HealthResponse,
    MarketLatestBarResponse,
    MarketLatestDOMResponse,
    MarketLatestTickerResponse,
    MarketSubscriptionConfig,
    MarketSubscriptionResponse,
    MarketSubscriptionStartRequest,
    MarketSubscriptionStopRequest,
    MarketSubscriptionStopResponse,
    OrderSubmissionRequest,
    OrderSubmitResponse,
    OrdersListResponse,
    OrdersSyncResponse,
    PositionsResponse,
)

router = APIRouter(tags=["backtest-service"])



def _repo(request: Request):
    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Repository unavailable")
    return repository


@router.get("/healthz", response_model=HealthResponse)
async def healthz(request: Request) -> HealthResponse:
    settings = getattr(request.app.state, "settings", None)
    return HealthResponse(
        status="ok",
        mode="backtest",
        redis_db=getattr(settings, "redis_db", 0),
        mariadb_database=getattr(settings, "mariadb_database", ""),
        timestamp=datetime.now(timezone.utc),
    )


@router.post("/market/subscription/start", response_model=MarketSubscriptionResponse)
async def start_market_subscription(
    payload: MarketSubscriptionStartRequest,
    request: Request,
) -> MarketSubscriptionResponse:
    repository = _repo(request)
    return repository.start_subscription(payload)


@router.get("/market/subscription", response_model=list[MarketSubscriptionConfig])
async def list_market_subscription(request: Request) -> list[MarketSubscriptionConfig]:
    repository = _repo(request)
    return repository.list_subscriptions()


@router.post("/market/subscription/resubscribe")
async def resubscribe_market_subscription(request: Request) -> dict[str, object]:
    repository = _repo(request)
    return repository.resubscribe()


@router.post("/market/subscription/stop", response_model=MarketSubscriptionStopResponse)
async def stop_market_subscription(
    payload: MarketSubscriptionStopRequest,
    request: Request,
) -> MarketSubscriptionStopResponse:
    repository = _repo(request)
    try:
        return repository.stop_subscription(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found") from exc


@router.get("/market/bar/latest", response_model=MarketLatestBarResponse)
async def latest_bar(
    request: Request,
    subscription_id: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
) -> MarketLatestBarResponse:
    repository = _repo(request)
    try:
        return repository.latest_bar(subscription_id=subscription_id, symbol=symbol)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found") from exc


@router.get("/market/dom/latest", response_model=MarketLatestDOMResponse)
async def latest_dom(
    request: Request,
    subscription_id: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
) -> MarketLatestDOMResponse:
    repository = _repo(request)
    try:
        return repository.latest_dom(subscription_id=subscription_id, symbol=symbol)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found") from exc


@router.get("/market/ticker/latest", response_model=MarketLatestTickerResponse)
async def latest_ticker(
    request: Request,
    subscription_id: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
) -> MarketLatestTickerResponse:
    repository = _repo(request)
    try:
        return repository.latest_ticker(subscription_id=subscription_id, symbol=symbol)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found") from exc


@router.post("/orders", response_model=OrderSubmitResponse, status_code=status.HTTP_201_CREATED)
async def submit_order(payload: OrderSubmissionRequest, request: Request) -> OrderSubmitResponse:
    repository = _repo(request)
    return OrderSubmitResponse(order=repository.submit_order(payload))


@router.get("/orders", response_model=OrdersListResponse)
async def list_orders(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    symbol: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> OrdersListResponse:
    repository = _repo(request)
    return repository.list_orders(page=page, page_size=page_size, symbol=symbol, status=status)


@router.post("/orders/sync", response_model=OrdersSyncResponse)
async def sync_orders(request: Request) -> OrdersSyncResponse:
    repository = _repo(request)
    return repository.sync_orders()


@router.get("/positions", response_model=PositionsResponse)
async def positions(request: Request) -> PositionsResponse:
    repository = _repo(request)
    return repository.positions()


@router.get("/account/positions", response_model=PositionsResponse)
async def account_positions(request: Request) -> PositionsResponse:
    repository = _repo(request)
    return repository.positions()


@router.get("/account/summary", response_model=AccountSummaryResponse)
async def account_summary(request: Request) -> AccountSummaryResponse:
    repository = _repo(request)
    return repository.account_summary()


@router.post("/account/subscribe", response_model=AccountSubscriptionStatus)
async def account_subscribe(request: Request) -> AccountSubscriptionStatus:
    repository = _repo(request)
    return repository.subscribe_account()


@router.post("/account/unsubscribe", response_model=AccountSubscriptionStatus)
async def account_unsubscribe(request: Request) -> AccountSubscriptionStatus:
    repository = _repo(request)
    return repository.unsubscribe_account()


@router.post("/backtest/runs", response_model=BacktestRunResponse, status_code=status.HTTP_201_CREATED)
async def create_backtest_run(payload: BacktestRunRequest, request: Request) -> BacktestRunResponse:
    repository = _repo(request)
    run = repository.start_backtest_run(payload)
    return BacktestRunResponse(run=run)


@router.get("/backtest/runs", response_model=BacktestRunsResponse)
async def list_backtest_runs(request: Request) -> BacktestRunsResponse:
    repository = _repo(request)
    items = repository.list_runs()
    return BacktestRunsResponse(items=items, total=len(items))


@router.get("/backtest/runs/{run_id}", response_model=BacktestRunResponse)
async def get_backtest_run(run_id: str, request: Request) -> BacktestRunResponse:
    repository = _repo(request)
    try:
        run = repository.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return BacktestRunResponse(run=run)


@router.get("/backtest/runs/{run_id}/events", response_model=BacktestRunEventsResponse)
async def get_backtest_run_events(run_id: str, request: Request) -> BacktestRunEventsResponse:
    repository = _repo(request)
    try:
        items = repository.get_run_events(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return BacktestRunEventsResponse(run_id=run_id, items=items, total=len(items))


@router.get("/backtest/runs/{run_id}/report", response_model=BacktestReportResponse)
async def get_backtest_report(run_id: str, request: Request) -> BacktestReportResponse:
    repository = _repo(request)
    try:
        return repository.get_report(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.post("/backtest/compare", response_model=BacktestCompareResponse)
async def compare_backtest_reports(payload: BacktestCompareRequest, request: Request) -> BacktestCompareResponse:
    repository = _repo(request)
    return repository.compare_reports(payload.run_ids)


__all__ = ["router"]
