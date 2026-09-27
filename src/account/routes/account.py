"""Account and position API routes."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from src.account.service import AccountDataUnavailable, AccountDataService
from src.strategy.watchlist_repository import WatchlistGroupRecord, WatchlistRepository

router = APIRouter(tags=["account"])


class AccountSubscriptionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    client_id: str = Field(..., min_length=1)


class WatchlistNameRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=191)


class WatchlistSymbolRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=64)


class WatchlistReorderRequest(BaseModel):
    group_ids: list[int] = Field(default_factory=list)


class WatchlistMoveRequest(BaseModel):
    item_id: int = Field(..., ge=1)
    target_group_id: int = Field(..., ge=1)
    target_index: int = Field(0, ge=0)


def _watchlist_repository(request: Request) -> WatchlistRepository:
    repository = getattr(request.app.state, "watchlist_repository", None)
    if repository is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Watchlist repository unavailable")
    return repository


def _watchlist_group_payload(group: WatchlistGroupRecord) -> dict[str, object]:
    return {
        "id": group.id,
        "name": group.name,
        "group_type": group.group_type,
        "strategy_ref_id": group.strategy_ref_id,
        "sort_order": group.sort_order,
        "created_at": group.created_at.isoformat() if group.created_at else None,
        "updated_at": group.updated_at.isoformat() if group.updated_at else None,
        "items": [
            {
                "id": item.id,
                "group_ref_id": item.group_ref_id,
                "symbol": item.symbol,
                "sort_order": item.sort_order,
                "created_at": item.created_at.isoformat() if item.created_at else None,
                "updated_at": item.updated_at.isoformat() if item.updated_at else None,
            }
            for item in group.items
        ],
    }


async def _watchlist_payload(repository: WatchlistRepository) -> dict[str, object]:
    return {"groups": [_watchlist_group_payload(group) for group in await repository.list_groups()]}


@router.get("/account/watchlist", summary="List account watchlist groups and symbols")
async def list_account_watchlist(request: Request) -> dict[str, object]:
    return await _watchlist_payload(_watchlist_repository(request))


@router.post("/account/watchlist/groups", status_code=status.HTTP_201_CREATED)
async def create_account_watchlist_group(payload: WatchlistNameRequest, request: Request) -> dict[str, object]:
    repository = _watchlist_repository(request)
    try:
        await repository.create_group(name=payload.name, group_type="manual")
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await _watchlist_payload(repository)


@router.patch("/account/watchlist/groups/{group_id:int}")
async def update_account_watchlist_group(group_id: int, payload: WatchlistNameRequest, request: Request) -> dict[str, object]:
    repository = _watchlist_repository(request)
    try:
        updated = await repository.update_group_name(group_id, name=payload.name)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist group not found")
    return await _watchlist_payload(repository)


@router.delete("/account/watchlist/groups/{group_id:int}")
async def delete_account_watchlist_group(group_id: int, request: Request) -> dict[str, object]:
    repository = _watchlist_repository(request)
    try:
        deleted = await repository.delete_group(group_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist group not found")
    return await _watchlist_payload(repository)


@router.post("/account/watchlist/groups/reorder")
async def reorder_account_watchlist_groups(payload: WatchlistReorderRequest, request: Request) -> dict[str, object]:
    groups = await _watchlist_repository(request).reorder_groups(list(payload.group_ids))
    return {"groups": [_watchlist_group_payload(group) for group in groups]}


@router.post("/account/watchlist/groups/{group_id:int}/items", status_code=status.HTTP_201_CREATED)
async def create_account_watchlist_item(group_id: int, payload: WatchlistSymbolRequest, request: Request) -> dict[str, object]:
    repository = _watchlist_repository(request)
    try:
        await repository.create_item(group_id, symbol=payload.symbol)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await _watchlist_payload(repository)


@router.patch("/account/watchlist/items/{item_id:int}")
async def update_account_watchlist_item(item_id: int, payload: WatchlistSymbolRequest, request: Request) -> dict[str, object]:
    repository = _watchlist_repository(request)
    try:
        updated = await repository.update_item_symbol(item_id, symbol=payload.symbol)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist item not found")
    return await _watchlist_payload(repository)


@router.delete("/account/watchlist/items/{item_id:int}")
async def delete_account_watchlist_item(item_id: int, request: Request) -> dict[str, object]:
    repository = _watchlist_repository(request)
    try:
        deleted = await repository.delete_item(item_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist item not found")
    return await _watchlist_payload(repository)


@router.post("/account/watchlist/items/move")
async def move_account_watchlist_item(payload: WatchlistMoveRequest, request: Request) -> dict[str, object]:
    repository = _watchlist_repository(request)
    try:
        groups = await repository.move_item(item_id=payload.item_id, target_group_id=payload.target_group_id, target_index=payload.target_index)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return {"groups": [_watchlist_group_payload(group) for group in groups]}


def _get_service(request: Request) -> AccountDataService:
    service = getattr(request.app.state, "account_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Account service unavailable",
        )
    return service


async def _fetch_account_summary(
    service: AccountDataService,
    response: Response,
    *,
    refresh: bool,
) -> dict[str, object]:
    try:
        snapshot = await service.get_account_snapshot(refresh=refresh)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    warning = service.pop_refresh_warning()
    if warning:
        response.headers["X-Account-Refresh-Warning"] = warning
    return snapshot.to_dict()


@router.get("/account", summary="Retrieve the latest account snapshot")
async def get_account(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_account_summary(service, response, refresh=refresh)


@router.get("/account/summary", summary="Retrieve the latest account snapshot")
async def get_account_summary(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_account_summary(service, response, refresh=refresh)


async def _fetch_positions(
    service: AccountDataService,
    response: Response,
    *,
    refresh: bool,
) -> dict[str, object]:
    try:
        account, positions = await service.get_positions_snapshot(refresh=refresh)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    warning = service.pop_refresh_warning()
    if warning:
        response.headers["X-Account-Refresh-Warning"] = warning
    return {
        "account": account.account,
        "currency": account.currency,
        "updated_at": account.updated_at.isoformat(),
        "positions": [position.to_dict() for position in positions],
        "count": len(positions),
    }


@router.get("/positions", summary="Return the latest positions snapshot")
async def get_positions(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_positions(service, response, refresh=refresh)


@router.get("/account/positions", summary="Return the latest positions snapshot")
async def get_account_positions(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from IB gateway"),
) -> dict[str, object]:
    service = _get_service(request)
    return await _fetch_positions(service, response, refresh=refresh)


@router.post("/account/subscribe", summary="Start account update publishing")
async def subscribe(
    request: Request,
    response: Response,
    payload: AccountSubscriptionRequest,
) -> dict[str, object]:
    service = _get_service(request)
    try:
        result = await service.subscribe(client_id=payload.client_id)
    except AccountDataUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    warning = service.pop_refresh_warning()
    if warning:
        response.headers["X-Account-Refresh-Warning"] = warning
    return result


@router.post("/account/unsubscribe", summary="Stop account update publishing")
async def unsubscribe(
    request: Request,
    payload: AccountSubscriptionRequest,
) -> dict[str, object]:
    service = _get_service(request)
    return await service.unsubscribe(client_id=payload.client_id)


@router.get(
    "/market/subscriptions",
    summary="List active market data subscriptions ensured by the account service",
)
async def list_market_data_subscriptions(request: Request) -> dict[str, object]:
    service = _get_service(request)
    return service.get_market_data_subscriptions()
