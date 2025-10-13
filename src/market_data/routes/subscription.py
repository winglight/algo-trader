"""Subscription management routes for the Market Data service."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from ..service import MarketDataService, SubscriptionNotFoundError
from ..config import MarketDataSubscription

__all__ = ["router"]

router = APIRouter(prefix="/market", tags=["market-data-subscriptions"])


def _get_service(request: Request) -> MarketDataService:
    service = getattr(request.app.state, "market_data_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data streaming service unavailable",
        )
    return service


class SubscriptionRequest(BaseModel):
    symbol: str = Field(..., min_length=1)
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    enable_dom: bool = True
    enable_ticker: bool = True
    enable_bars: bool = True
    depth_rows: int | None = Field(None, ge=1)
    dom_channel: str | None = None
    ticker_channel: str | None = None
    bar_channel: str | None = None
    dom_throttle_seconds: float | None = Field(None, ge=0)
    ticker_throttle_seconds: float | None = Field(None, ge=0)
    bar_throttle_seconds: float | None = Field(None, ge=0)
    ticker_snapshot: bool = False
    bar_size: str | None = None
    bar_duration: str | None = None
    bar_what_to_show: str | None = None
    bar_use_rth: bool | None = None
    keep_up_to_date: bool = True
    auto_restart: bool | None = None
    restart_delay_seconds: float | None = Field(None, ge=0)
    metadata: dict[str, Any] | None = None


class SubscriptionResponse(BaseModel):
    subscription_id: str
    historical_bars: list[dict[str, Any]]
    latest_bar: dict[str, Any] | None
    latest_dom: dict[str, Any] | None
    latest_ticker: dict[str, Any] | None


class SubscriptionIdRequest(BaseModel):
    subscription_id: str = Field(..., min_length=1)


@router.post("/subscription/start", response_model=SubscriptionResponse)
async def start_subscription(
    payload: SubscriptionRequest,
    service: MarketDataService = Depends(_get_service),
) -> SubscriptionResponse:
    config = MarketDataSubscription(
        symbol=payload.symbol,
        sec_type=payload.sec_type or "STK",
        exchange=payload.exchange,
        currency=payload.currency,
        local_symbol=payload.local_symbol,
        enable_dom=payload.enable_dom,
        enable_ticker=payload.enable_ticker,
        enable_bars=payload.enable_bars,
        depth_rows=payload.depth_rows,
        dom_channel=payload.dom_channel,
        ticker_channel=payload.ticker_channel,
        bar_channel=payload.bar_channel,
        dom_throttle_seconds=payload.dom_throttle_seconds,
        ticker_throttle_seconds=payload.ticker_throttle_seconds,
        bar_throttle_seconds=payload.bar_throttle_seconds,
        ticker_snapshot=payload.ticker_snapshot,
        bar_size=payload.bar_size,
        bar_duration=payload.bar_duration,
        bar_what_to_show=payload.bar_what_to_show,
        bar_use_rth=payload.bar_use_rth,
        keep_up_to_date=payload.keep_up_to_date,
        auto_restart=payload.auto_restart,
        restart_delay_seconds=payload.restart_delay_seconds,
        metadata=payload.metadata,
    )

    subscription_id = await service.upsert_subscription(config)
    historical = await service.get_historical_bars(subscription_id) or []
    latest_bar = await service.get_latest_bar(subscription_id)
    latest_dom = await service.get_latest_dom(subscription_id)
    latest_ticker = await service.get_latest_price(subscription_id)

    return SubscriptionResponse(
        subscription_id=subscription_id,
        historical_bars=historical,
        latest_bar=latest_bar,
        latest_dom=latest_dom,
        latest_ticker=latest_ticker,
    )


@router.post("/subscription/stop", status_code=status.HTTP_202_ACCEPTED)
async def stop_subscription(
    payload: SubscriptionIdRequest,
    service: MarketDataService = Depends(_get_service),
) -> dict[str, str]:
    try:
        await service.remove_subscription(payload.subscription_id)
    except SubscriptionNotFoundError as exc:  # pragma: no cover - defensive
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    return {"subscription_id": payload.subscription_id}


@router.get("/subscription", response_model=list[dict[str, Any]])
async def list_subscriptions(
    service: MarketDataService = Depends(_get_service),
) -> list[dict[str, Any]]:
    subscriptions = await service.list_active()
    result: list[dict[str, Any]] = []
    for subscription in subscriptions:
        data = asdict(subscription)
        data.pop("contract", None)
        result.append(data)
    return result


@router.get("/bar/latest")
async def get_latest_bar(
    subscription_id: str,
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    latest = await service.get_latest_bar(subscription_id)
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No bar data available for subscription",
        )
    return latest


@router.get("/ticker/latest")
async def get_latest_ticker(
    subscription_id: str,
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    latest = await service.get_latest_price(subscription_id)
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No ticker data available for subscription",
        )
    return latest


@router.get("/dom/latest")
async def get_latest_dom(
    subscription_id: str,
    service: MarketDataService = Depends(_get_service),
) -> dict[str, Any]:
    latest = await service.get_latest_dom(subscription_id)
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No DOM data available for subscription",
        )
    return latest
