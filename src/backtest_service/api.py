"""HTTP routes for backtest-service compatibility endpoints."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
import hashlib
import json
import logging
from typing import Any
import os

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
import httpx

from src.common.market_data.aggregation import normalize_interval_token, resolve_interval_spec
from src.market_data.storage import DataUnavailableError
from .schemas import (
    AccountSubscriptionStatus,
    AccountSummaryResponse,
    BacktestBackfillRequest,
    BacktestBackfillResponse,
    BacktestCompareRequest,
    BacktestCompareResponse,
    BacktestExitProfile,
    BacktestExitProfileParameter,
    BacktestExitProfilesResponse,
    BacktestReportResponse,
    BacktestRunEventsResponse,
    BacktestRunLogsResponse,
    BacktestRunRequest,
    BacktestRunResponse,
    BacktestRunsResponse,
    BacktestRunTradesResponse,
    BacktestStrategiesResponse,
    BacktestStrategyDetailResponse,
    BacktestStrategyOption,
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
LOGGER = logging.getLogger(__name__)



def _repo(request: Request):
    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Repository unavailable")
    return repository


def _strategy_service_url(request: Request) -> str | None:
    raw = os.environ.get("STRATEGY_SERVICE_URL")
    if isinstance(raw, str) and raw.strip():
        return raw.rstrip("/")
    return None


async def _fetch_strategy_list(base_url: str) -> list[BacktestStrategyOption]:
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
        response = await client.get("/strategies")
        response.raise_for_status()
        payload = response.json()
    items = payload.get("strategies") if isinstance(payload, dict) else None
    strategies: list[BacktestStrategyOption] = []
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name") or entry.get("title") or entry.get("strategy_type")
            if not isinstance(name, str) or not name.strip():
                continue
            strategies.append(
                BacktestStrategyOption(
                    id=entry.get("id"),
                    name=name.strip(),
                    strategy_type=entry.get("strategy_type"),
                    parameters=entry.get("parameters") or {},
                    primary_symbol=entry.get("primary_symbol"),
                    secondary_symbol=entry.get("secondary_symbol"),
                )
            )
    return strategies


async def _fetch_strategy_detail(
    base_url: str, strategy_id: int
) -> BacktestStrategyDetailResponse | None:
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
        response = await client.get(f"/strategies/{strategy_id}")
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        return None
    config = payload.get("config") if isinstance(payload.get("config"), dict) else None
    if config is None:
        return None
    name = config.get("name") or config.get("title") or config.get("strategy_type")
    if not isinstance(name, str) or not name.strip():
        return None
    return BacktestStrategyDetailResponse(
        strategy=BacktestStrategyOption(
            id=config.get("id"),
            name=name.strip(),
            strategy_type=config.get("strategy_type"),
            parameters=config.get("parameters") or {},
            primary_symbol=config.get("primary_symbol"),
            secondary_symbol=config.get("secondary_symbol"),
        ),
        parameter_definitions=config.get("parameter_definitions") or [],
    )


def _fallback_strategies() -> list[BacktestStrategyOption]:
    return [
        BacktestStrategyOption(
            name="Mean Reversion",
            strategy_type="mean_reversion",
            parameters={"symbol": "MNQ", "interval": "5m"},
        ),
        BacktestStrategyOption(
            name="ORB FVG",
            strategy_type="orb_fvg",
            parameters={"symbol": "MNQ", "interval": "1m"},
        ),
        BacktestStrategyOption(
            name="BRR",
            strategy_type="brr",
            parameters={"symbol": "MNQ", "entry_timeframe": "5m"},
        ),
        BacktestStrategyOption(
            name="Momentum",
            strategy_type="momentum",
            parameters={"symbol": "MNQ", "interval": "5m"},
        ),
        BacktestStrategyOption(
            name="Dynamic ORB",
            strategy_type="dynamic_orb_breakout",
            parameters={"symbol": "MNQ", "interval": "5m"},
        ),
        BacktestStrategyOption(
            name="Buy The Dip",
            strategy_type="buy_the_dip",
            parameters={"symbol": "MNQ", "timeframe": "1h"},
        ),
    ]


def _exit_profiles() -> list[BacktestExitProfile]:
    max_position_param = BacktestExitProfileParameter(
        name="max_position",
        label="Max Position",
        type="number",
        default_value=None,
        min=0.0,
        max=100000.0,
        step=1.0,
    )
    allow_add_ons_param = BacktestExitProfileParameter(
        name="allow_add_ons",
        label="Allow Add-ons",
        type="boolean",
        default_value=True,
    )
    trade_quantity_param = BacktestExitProfileParameter(
        name="trade_quantity",
        label="Trade Quantity",
        type="number",
        default_value=1,
        min=1.0,
        max=100000.0,
        step=1.0,
    )
    return [
        BacktestExitProfile(
            id="fixed",
            name="固定 RR",
            description="使用固定 RR 计算止损/止盈。",
            parameters=[
                BacktestExitProfileParameter(
                    name="rr_ratio",
                    label="RR Ratio",
                    type="number",
                    default_value=2.0,
                    min=0.1,
                    max=10.0,
                    step=0.1,
                ),
                BacktestExitProfileParameter(
                    name="risk_amount",
                    label="Risk Amount",
                    type="number",
                    default_value=100.0,
                    min=0.0,
                    max=100000.0,
                    step=1.0,
                ),
                max_position_param.model_copy(deep=True),
                allow_add_ons_param.model_copy(deep=True),
                trade_quantity_param.model_copy(deep=True),
            ],
        ),
        BacktestExitProfile(
            id="atr",
            name="ATR",
            description="使用 ATR 计算止损/止盈。",
            parameters=[
                BacktestExitProfileParameter(
                    name="atr_period",
                    label="ATR Period",
                    type="number",
                    default_value=14,
                    min=1,
                    max=200,
                    step=1,
                ),
                BacktestExitProfileParameter(
                    name="atr_mult",
                    label="ATR Multiplier",
                    type="number",
                    default_value=2.0,
                    min=0.1,
                    max=10.0,
                    step=0.1,
                ),
                max_position_param.model_copy(deep=True),
                allow_add_ons_param.model_copy(deep=True),
                trade_quantity_param.model_copy(deep=True),
            ],
        ),
        BacktestExitProfile(
            id="trail_atr",
            name="追踪 ATR",
            description="使用 ATR 追踪止损/止盈。",
            parameters=[
                BacktestExitProfileParameter(
                    name="atr_period",
                    label="ATR Period",
                    type="number",
                    default_value=14,
                    min=1,
                    max=200,
                    step=1,
                ),
                BacktestExitProfileParameter(
                    name="atr_mult",
                    label="ATR Multiplier",
                    type="number",
                    default_value=2.0,
                    min=0.1,
                    max=10.0,
                    step=0.1,
                ),
                max_position_param.model_copy(deep=True),
                allow_add_ons_param.model_copy(deep=True),
                trade_quantity_param.model_copy(deep=True),
            ],
        ),
    ]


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


@router.get("/backtest/strategies", response_model=BacktestStrategiesResponse)
async def list_backtest_strategies(request: Request) -> BacktestStrategiesResponse:
    base_url = _strategy_service_url(request)
    if base_url:
        try:
            items = await _fetch_strategy_list(base_url)
            if items:
                return BacktestStrategiesResponse(items=items, total=len(items))
        except Exception:
            pass
    fallback = _fallback_strategies()
    return BacktestStrategiesResponse(items=fallback, total=len(fallback))


@router.get(
    "/backtest/strategies/{strategy_id}",
    response_model=BacktestStrategyDetailResponse,
)
async def get_backtest_strategy_detail(
    strategy_id: int, request: Request
) -> BacktestStrategyDetailResponse:
    base_url = _strategy_service_url(request)
    if base_url:
        try:
            detail = await _fetch_strategy_detail(base_url, strategy_id)
            if detail is not None:
                return detail
        except Exception:
            pass
    fallback = _fallback_strategies()
    for entry in fallback:
        if entry.id == strategy_id:
            return BacktestStrategyDetailResponse(
                strategy=entry,
                parameter_definitions=[],
            )
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Strategy not found")


@router.get("/backtest/exit-profiles", response_model=BacktestExitProfilesResponse)
async def list_exit_profiles() -> BacktestExitProfilesResponse:
    profiles = _exit_profiles()
    return BacktestExitProfilesResponse(items=profiles)


@router.post("/backtest/runs", response_model=BacktestRunResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_backtest_run(payload: BacktestRunRequest, request: Request) -> BacktestRunResponse:
    if payload.start_time is None or payload.end_time is None:
        bar_count = payload.bar_count
        if bar_count is None or bar_count <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="start_time and end_time are required",
            )
        interval_token = normalize_interval_token(payload.timeframe) or "1m"
        try:
            spec = resolve_interval_spec(interval_token)
        except ValueError:
            spec = resolve_interval_spec("1m")
        end_time = datetime.now(timezone.utc)
        start_time = end_time - timedelta(seconds=spec.seconds * max(int(bar_count), 1))
        payload = payload.model_copy(update={"start_time": start_time, "end_time": end_time})
    if payload.start_time and payload.end_time and payload.end_time <= payload.start_time:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="end_time must be greater than start_time")
    repository = _repo(request)
    fingerprint_payload = {
        "strategy_id": payload.strategy_id,
        "strategy_name": payload.strategy_name,
        "symbols": payload.symbols,
        "timeframe": payload.timeframe,
        "start_time": payload.start_time.isoformat() if payload.start_time else None,
        "end_time": payload.end_time.isoformat() if payload.end_time else None,
        "exit_profile": payload.exit_profile,
        "use_precomputed": payload.use_precomputed,
        "parameters": payload.parameters,
    }
    fingerprint = hashlib.sha1(
        json.dumps(fingerprint_payload, sort_keys=True, ensure_ascii=True, default=str).encode("utf-8")
    ).hexdigest()[:12]
    LOGGER.info(
        "Received backtest run create request fingerprint=%s ua=%s origin=%s referer=%s sec_fetch_site=%s",
        fingerprint,
        request.headers.get("user-agent"),
        request.headers.get("origin"),
        request.headers.get("referer"),
        request.headers.get("sec-fetch-site"),
    )
    try:
        run = await repository.start_backtest_run(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except DataUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "local_data_missing",
                "message": str(exc),
                "reason": exc.reason,
                "hint": exc.hint,
                "symbols": payload.symbols,
                "timeframe": payload.timeframe,
                "source_timeframe": repository.resolve_source_timeframe(payload.timeframe),
                "start": payload.start_time.isoformat() if payload.start_time else None,
                "end": payload.end_time.isoformat() if payload.end_time else None,
            },
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Market data service error") from exc
    return BacktestRunResponse(run=run)


@router.post("/backtest/backfill", response_model=BacktestBackfillResponse, status_code=status.HTTP_202_ACCEPTED)
async def trigger_backfill(payload: BacktestBackfillRequest, request: Request) -> BacktestBackfillResponse:
    repository = _repo(request)
    result = repository.launch_backfill(
        symbol=payload.symbol,
        timeframe=payload.timeframe,
        start=payload.start,
        end=payload.end,
    )
    return BacktestBackfillResponse(**result)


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


@router.get("/backtest/runs/{run_id}/stream")
async def stream_backtest_run(run_id: str, request: Request) -> StreamingResponse:
    repository = _repo(request)
    try:
        initial = repository.get_run_progress_payload(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc

    async def event_stream():
        version = 0
        payload = dict(initial)
        payload["stream_version"] = version
        yield f"event: progress\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        while True:
            if await request.is_disconnected():
                break
            try:
                payload = await repository.wait_for_run_stream_update(
                    run_id,
                    last_version=version,
                    timeout=15.0,
                )
            except KeyError:
                break
            version = int(payload.get("stream_version") or version)
            yield f"event: progress\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            run = payload.get("run") or {}
            if str(run.get("status") or "").lower() in {"completed", "failed"}:
                yield f"event: done\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.delete("/backtest/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def delete_backtest_run(run_id: str, request: Request) -> Response:
    repository = _repo(request)
    repository.delete_run(run_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/backtest/runs/{run_id}/delete", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def delete_backtest_run_compat(run_id: str, request: Request) -> Response:
    return await delete_backtest_run(run_id, request)


@router.get("/backtest/runs/{run_id}/events", response_model=BacktestRunEventsResponse)
async def get_backtest_run_events(run_id: str, request: Request) -> BacktestRunEventsResponse:
    repository = _repo(request)
    try:
        items = await repository.get_run_events(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return BacktestRunEventsResponse(run_id=run_id, items=items, total=len(items))


@router.get("/backtest/runs/{run_id}/trades", response_model=BacktestRunTradesResponse)
async def get_backtest_run_trades(run_id: str, request: Request) -> BacktestRunTradesResponse:
    repository = _repo(request)
    try:
        return await repository.get_run_trades(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.get("/backtest/runs/{run_id}/logs", response_model=BacktestRunLogsResponse)
async def get_backtest_run_logs(run_id: str, request: Request) -> BacktestRunLogsResponse:
    repository = _repo(request)
    try:
        return repository.get_run_logs(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.get("/backtest/runs/{run_id}/report", response_model=BacktestReportResponse)
async def get_backtest_report(run_id: str, request: Request) -> BacktestReportResponse:
    repository = _repo(request)
    try:
        return await repository.get_report(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.post("/backtest/compare", response_model=BacktestCompareResponse)
async def compare_backtest_reports(payload: BacktestCompareRequest, request: Request) -> BacktestCompareResponse:
    repository = _repo(request)
    return repository.compare_reports(payload.run_ids)


__all__ = ["router"]
