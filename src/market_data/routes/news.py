"""FinancialJuice settings and symbol-scoped news APIs."""

from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Query, Request, status

from src.market_data.news import MarketNewsService


router = APIRouter(prefix="/market/news", tags=["market-news"])


def _service(request: Request) -> MarketNewsService:
    service = getattr(request.app.state, "market_news_service", None)
    if not isinstance(service, MarketNewsService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market news service unavailable",
        )
    return service


@router.get("")
async def list_news(
    request: Request,
    symbol: str = Query(..., min_length=1),
    limit: int = Query(10, ge=1, le=10),
    refresh: bool = Query(False, description="Refresh the provider before returning news"),
) -> dict:
    service = _service(request)
    # Make the first read useful even when the background poller has not yet
    # completed its initial cycle. An explicit ``refresh=true`` is used by the
    # UI refresh button and intentionally retries the upstream provider.
    if refresh or (service.last_success_at is None and service.last_error is None):
        try:
            await service.refresh()
        except Exception:
            pass
    return service.list_for_symbol(symbol, limit=limit)


@router.get("/settings")
async def get_settings(request: Request) -> dict:
    return _service(request).public_settings()


@router.put("/settings")
async def put_settings(
    request: Request,
    payload: dict = Body(...),
) -> dict:
    try:
        return _service(request).update_settings(payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/settings/credential")
async def delete_credential(request: Request) -> dict:
    return _service(request).delete_credential()


@router.post("/settings/test")
async def test_connection(request: Request) -> dict:
    service = _service(request)
    try:
        count = await service.refresh()
    except Exception as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail=f"FinancialJuice connection failed: {exc}",
        ) from exc
    return {"ok": True, "itemCount": count, **service.public_settings()}


@router.get("/{news_id:path}")
async def news_detail(request: Request, news_id: str) -> dict:
    item = _service(request).repository.get(news_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="News item not found")
    return item.payload()


__all__ = ["router"]
